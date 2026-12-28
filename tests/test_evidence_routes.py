"""The stored specialist evidence reaches the page, inside its own tenant.

Artifacts were written, digest-checked on load, and read by nobody. These run
against a real Postgres because the claim under test is what the queries
return for another organization's incident, not how they are spelled.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import uuid
from datetime import datetime, timezone

import httpx
import pytest
from fastapi import FastAPI
from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend import database, models
from sre_agent import evidence_artifacts
from sre_agent.api.v1 import mission_control
from sre_agent.api.v1.auth_deps import get_current_user_and_org

_DATABASE_URL = os.getenv("DATABASE_URL", "")
_SERVER = _DATABASE_URL.rsplit("/", 1)[0]


def _admin_engine():
    return create_async_engine(f"{_SERVER}/postgres", isolation_level="AUTOCOMMIT")


@contextlib.asynccontextmanager
async def _install(monkeypatch):
    """Two organizations, each with one incident, and the routes over HTTP."""
    monkeypatch.setenv(
        "CREDENTIAL_ENCRYPTION_KEY", base64.urlsafe_b64encode(b"k" * 32).decode()
    )
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY_VERSION", "1")
    monkeypatch.delenv("CREDENTIAL_ENCRYPTION_KEYS", raising=False)
    name = f"sentinel_evidence_{uuid.uuid4().hex[:12]}"
    admin = _admin_engine()
    try:
        async with admin.connect() as conn:
            await conn.execute(text(f'CREATE DATABASE "{name}"'))
    except OSError:
        await admin.dispose()
        pytest.skip(f"no Postgres at {_SERVER}")
    engine = create_async_engine(f"{_SERVER}/{name}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(models.Base.metadata.create_all)
        session = async_sessionmaker(engine, expire_on_commit=False)
        monkeypatch.setattr(database, "AsyncSessionLocal", session)
        tenants = {}
        async with session() as db:
            for label in ("ours", "theirs"):
                org = models.Organization(name=f"{label}-{name}", api_key=uuid.uuid4().hex)
                db.add(org)
                await db.flush()
                cluster = models.Cluster(name=label, org_id=org.id, token=uuid.uuid4().hex, token_hash=uuid.uuid4().hex)
                db.add(cluster)
                await db.flush()
                incident = models.Incident(title=label, cluster_id=cluster.id)
                other = models.Incident(title=f"{label} 2", cluster_id=cluster.id)
                db.add_all([incident, other])
                await db.flush()
                tenants[label] = {
                    "org": org.id, "incident": str(incident.id), "other": str(other.id),
                }
            await db.commit()

        app = FastAPI()
        app.include_router(mission_control.router)

        async def get_db():
            async with session() as db:
                yield db

        app.dependency_overrides[database.get_db] = get_db

        @contextlib.asynccontextmanager
        async def client(label):
            user = models.User(id=uuid.uuid4(), org_id=tenants[label]["org"])
            app.dependency_overrides[get_current_user_and_org] = lambda: user
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http:
                yield http

        yield tenants, client, session
    finally:
        await engine.dispose()
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


async def _store(incident_id, **overrides):
    fields = {
        "incident_id": incident_id,
        "root_trace_id": "trace-1",
        "agent_name": "metrics_agent",
        "messages": [
            AIMessage(
                content="checking errors",
                tool_calls=[{"name": "get_metric", "args": {"query": "up"}, "id": "t1"}],
            ),
            ToolMessage(content='{"value": 0.24}', name="get_metric", tool_call_id="t1"),
        ],
        "raw_response": "Measured 24% errors.",
        "tool_failures": [{"tool": "get_range", "error": "timeout"}],
    }
    return await evidence_artifacts.persist_specialist_trace(**{**fields, **overrides})


needs_postgres = pytest.mark.skipif(
    not _DATABASE_URL.startswith("postgresql"), reason="needs a live Postgres"
)


@needs_postgres
def test_an_artifact_round_trips_to_the_route(monkeypatch):
    async def scenario():
        async with _install(monkeypatch) as (tenants, client, _):
            incident = tenants["ours"]["incident"]
            reference = await _store(incident)
            async with client("ours") as http:
                listed = await http.get(f"/incidents/{incident}/evidence")
                assert listed.status_code == 200, listed.text
                [row] = listed.json()
                assert row["id"] == reference["artifact_id"]
                assert row["content_sha256"] == reference["sha256"]
                assert row["source"] == "metrics_agent"
                assert "payload" not in row and "messages" not in row

                read = await http.get(f"/incidents/{incident}/evidence/{row['id']}")
                assert read.status_code == 200, read.text
                body = read.json()
            assert body["raw_response"] == {"text": "Measured 24% errors.", "omitted_chars": 0}
            assert [m["type"] for m in body["messages"]] == ["AIMessage", "ToolMessage"]
            [call] = body["messages"][0]["tool_calls"]
            assert call["name"] == "get_metric"
            assert call["arguments"]["text"] == '{"query": "up"}'
            assert body["messages"][1]["tool_name"] == "get_metric"
            assert call["id"] == body["messages"][1]["tool_call_id"] == "t1"
            assert body["messages"][1]["content"]["text"] == '{"value": 0.24}'
            assert body["tool_failures"] == [{"tool": "get_range", "error": "timeout"}]

    asyncio.run(scenario())


@needs_postgres
def test_another_organization_sees_neither_the_list_nor_the_artifact(monkeypatch):
    async def scenario():
        async with _install(monkeypatch) as (tenants, client, _):
            ours, theirs = tenants["ours"], tenants["theirs"]
            artifact = (await _store(theirs["incident"]))["artifact_id"]
            async with client("theirs") as http:
                path = f"/incidents/{theirs['incident']}/evidence"
                assert len((await http.get(path)).json()) == 1
                # Their own other incident does not hold it either.
                path = f"/incidents/{theirs['other']}/evidence"
                assert (await http.get(path)).json() == []
                assert (await http.get(f"{path}/{artifact}")).status_code == 404
            async with client("ours") as http:
                path = f"/incidents/{theirs['incident']}/evidence"
                assert (await http.get(path)).status_code == 404
                assert (await http.get(f"{path}/{artifact}")).status_code == 404
                # Naming their artifact under our own incident.
                path = f"/incidents/{ours['incident']}/evidence"
                assert (await http.get(path)).json() == []
                crossed = await http.get(f"{path}/{artifact}")
                missing = await http.get(f"{path}/{uuid.uuid4()}")
                assert crossed.status_code == missing.status_code == 404
                # The two are indistinguishable: a 404 does not confirm it exists.
                assert crossed.json() == missing.json()

    asyncio.run(scenario())


@needs_postgres
def test_altered_evidence_is_refused_not_shown(monkeypatch):
    async def scenario():
        async with _install(monkeypatch) as (tenants, client, session):
            incident = tenants["ours"]["incident"]
            artifact = (await _store(incident))["artifact_id"]
            _, forged, _, _ = evidence_artifacts.encode_specialist_trace(
                agent_name="metrics_agent", messages=[], raw_response="all healthy",
                tool_failures=[],
            )
            async with session() as db:
                row = await db.get(models.EvidenceArtifact, uuid.UUID(artifact))
                row.payload = forged
                await db.commit()
            async with client("ours") as http:
                read = await http.get(f"/incidents/{incident}/evidence/{artifact}")
            assert read.status_code == 500
            assert "digest mismatch" in read.json()["detail"]
            assert "all healthy" not in read.text

    asyncio.run(scenario())


def _view(**overrides):
    import json

    fields = {
        "agent_name": "logs_agent", "messages": [], "raw_response": "", "tool_failures": [],
    }
    canonical, *_ = evidence_artifacts.encode_specialist_trace(**{**fields, **overrides})
    return evidence_artifacts.trace_view(json.loads(canonical))


def test_every_cut_is_counted():
    many = [AIMessage(content="x")] * (evidence_artifacts.MAX_VIEW_MESSAGES + 7)
    view = _view(
        messages=[ToolMessage(content="y" * 5000, name="q", tool_call_id="1"), *many],
        raw_response="z" * 20005,
    )
    assert view["omitted_messages"] == 8
    assert view["message_count"] == len(many) + 1
    assert view["messages"][0]["content"]["omitted_chars"] == 1000
    assert view["raw_response"]["omitted_chars"] == 5


def test_credentials_are_removed_from_every_part():
    secret = "Bearer abcdefghijklmnopqrstuvwxyz123456"
    view = _view(
        messages=[
            AIMessage(
                content=secret,
                tool_calls=[{"name": "q", "args": {"header": secret}, "id": "1"}],
            ),
            ToolMessage(content=secret, name="q", tool_call_id="1"),
        ],
        raw_response=secret,
        tool_failures=[{"tool": "q", "error": secret}],
    )
    assert "abcdefghijklmnop" not in str(view)


def test_block_content_is_read_and_unknown_blocks_are_named():
    view = _view(
        messages=[
            AIMessage(
                content=[
                    {"type": "text", "text": "looking"},
                    {"type": "tool_use", "id": "1", "name": "q", "input": {}},
                    {"type": "image", "data": "AAAA"},
                ]
            )
        ]
    )
    assert view["messages"][0]["content"]["text"] == "looking\n[image block, not shown]"


@needs_postgres
def test_the_transcript_says_when_the_newest_investigation_was_stopped(monkeypatch):
    """A cancelled job leaves the incident "investigating", so the page asks this."""

    async def scenario():
        async with _install(monkeypatch) as (tenants, client, session):
            incident = tenants["ours"]["incident"]

            async def add(status, minute, incident_id=incident):
                async with session() as db:
                    row = await db.get(models.Incident, uuid.UUID(incident_id))
                    db.add(
                        models.Job(
                            cluster_id=row.cluster_id,
                            incident_id=row.id,
                            job_type=models.JobType.INVESTIGATION,
                            status=status,
                            created_at=datetime(2026, 12, 28, 0, minute, tzinfo=timezone.utc),
                        )
                    )
                    await db.commit()

            async with client("ours") as http:

                async def stopped():
                    read = await http.get(f"/incidents/{incident}/transcript")
                    assert read.status_code == 200, read.text
                    return read.json()["investigation_stopped"]

                assert await stopped() is False
                await add(models.JobStatus.CANCELLED, 1)
                assert await stopped() is True
                # A later attempt is at work again.
                await add(models.JobStatus.RUNNING, 2)
                assert await stopped() is False
                await add(models.JobStatus.DEAD_LETTER, 3)
                assert await stopped() is True
                # Another incident's job says nothing about this one.
                await add(models.JobStatus.COMPLETED, 4)
                await add(models.JobStatus.CANCELLED, 5, tenants["ours"]["other"])
                assert await stopped() is False

    asyncio.run(scenario())
