"""The part of the acceptance harness that runs inside the API container.

    docker exec -i sre-agent-api uv run python - '<json args>' < acceptance_inside.py

Three things cannot be done from outside. Slack arrives over a socket only
Slack can open, and the bot ignores bots, so its events are dispatched to the
real Bolt app here, with Slack's Web API answered on loopback. Registration is
closed, so the second tenant is created through the same CRUD the first-run
claim uses. And the ground truth (approval rows, executed writes, the spend
ledger) is read from the stores, not from the API under test.

Prints one line, `ACCEPT <json>`. Never prints a credential.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
import uuid
from collections import Counter
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest import mock

TENANT_PREFIX = "acceptance-"


# -- Slack --------------------------------------------------------------------


@contextlib.asynccontextmanager
async def _slack_api(email: str):
    """Slack's Web API on loopback: who the user is, and what the bot posted."""
    from aiohttp import web

    posts: list[str] = []

    async def answer(request):
        method = request.match_info["method"]
        if method == "auth.test":
            return web.json_response(
                {"ok": True, "user_id": "UBOT", "bot_id": "BBOT", "team_id": "TACC"}
            )
        if method == "users.info":
            return web.json_response({"ok": True, "user": {"profile": {"email": email}}})
        if method == "chat.postMessage":
            body = await request.post()
            if not body:
                body = await request.json()
            posts.append(str(body.get("text")))
            return web.json_response({"ok": True, "ts": "1.1", "channel": "CACC"})
        return web.json_response({"ok": False, "error": "unknown_method"})

    app = web.Application()
    app.router.add_route("*", "/api/{method}", answer)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        yield f"http://127.0.0.1:{port}/api/", posts
    finally:
        await runner.cleanup()


async def slack(args: dict[str, Any]) -> dict[str, Any]:
    """Say `text` in the incident's war room as `email`; return the replies.

    `at` (epoch seconds) holds the message until the other approvers are ready.
    """
    from slack_bolt.request.async_request import AsyncBoltRequest

    from sre_agent.api.v1 import mission_control
    from sre_agent.integrations.slack_bot import build_slack_app
    from sre_agent.war_room import ThreadRef, WarRoomRegistry

    ts = f"{time.time():.6f}"
    thread = ThreadRef("CACC", ts)
    registry = WarRoomRegistry()
    registry.open(str(args["incident_id"]), thread)
    async with _slack_api(args["email"]) as (base_url, posts):
        # A stand-in organization: posts to the real thread keep the real token.
        app = build_slack_app(
            registry,
            organization=SimpleNamespace(id=None, slack_bot_token="xoxb-acceptance"),
            decided_by="harness",
        )
        app.client.base_url = base_url
        # Wait for the listener: approving runs the remediation inside it.
        app._async_listener_runner.process_before_response = True
        event = {
            "type": "message",
            "channel": thread.channel,
            "user": "UACC",
            "text": args["text"],
            "ts": f"{ts}{uuid.uuid4().int % 1000}",
            "thread_ts": ts,
        }
        body = {
            "type": "event_callback",
            "team_id": "TACC",
            "event_id": f"Ev{uuid.uuid4().hex[:10]}",
            "authorizations": [{"team_id": "TACC", "user_id": "UBOT", "is_bot": True}],
            "event": event,
        }
        # A first connection to the database now, not at the starting gun.
        await _warm_up()
        await asyncio.sleep(max(0.0, float(args.get("at") or 0) - time.time()))
        # The bot hides a broken answer behind a stock one; count those.
        with mock.patch.object(
            mission_control, "_fallback_chat_reply", wraps=mission_control._fallback_chat_reply
        ) as stock:
            response = await app.async_dispatch(AsyncBoltRequest(body=body, mode="socket_mode"))
        return {"status": response.status, "replies": list(posts), "stock": stock.call_count}


async def _warm_up() -> None:
    from sqlalchemy import text

    from backend import database

    async with database.AsyncSessionLocal() as db:
        await db.execute(text("SELECT 1"))


# -- the second tenant --------------------------------------------------------


async def tenant_up(args: dict[str, Any]) -> dict[str, Any]:
    from backend import crud, database, schemas

    assert args["org"].startswith(TENANT_PREFIX)
    async with database.AsyncSessionLocal() as db:
        user = await crud.create_user(
            db,
            schemas.UserCreate(
                email=args["email"],
                password=args["password"],
                full_name="Acceptance harness",
                org_name=args["org"],
            ),
        )
        org_id = user.org_id
        cluster, _token = await crud.create_cluster(
            db, schemas.ClusterCreate(name=args["org"]), org_id
        )
        return {"org_id": str(org_id), "cluster_id": str(cluster.id)}


async def tenant_down(args: dict[str, Any]) -> dict[str, Any]:
    """Remove every tenant a harness created, a crashed earlier run's included."""
    from sqlalchemy import delete, select

    from backend import crud, database, models

    removed = []
    async with database.AsyncSessionLocal() as db:
        orgs = (
            await db.execute(
                select(models.Organization.id).where(
                    models.Organization.name.startswith(TENANT_PREFIX)
                )
            )
        ).scalars().all()
        for org_id in orgs:
            clusters = (
                await db.execute(select(models.Cluster.id).where(models.Cluster.org_id == org_id))
            ).scalars().all()
            for cluster_id in clusters:
                await crud.delete_cluster(db, cluster_id, org_id)
            users = select(models.User.id).where(models.User.org_id == org_id)
            for table, where in (
                (models.RefreshSession, models.RefreshSession.user_id.in_(users)),
                (models.AuditLog, models.AuditLog.user_id.in_(users)),
                (models.AuditEvent, models.AuditEvent.organization_id == org_id),
                (models.User, models.User.org_id == org_id),
                (models.Organization, models.Organization.id == org_id),
            ):
                await db.execute(
                    delete(table).where(where).execution_options(synchronize_session=False)
                )
            await db.commit()
            removed.append(str(org_id))
    return {"removed": removed}


# -- ground truth -------------------------------------------------------------


def _value(status: Any) -> str:
    return str(getattr(status, "value", status))


def _models_used(incident_id: str) -> list[str]:
    """The models this incident's calls asked for, from the accounting record."""
    from sre_agent.model_accounting import _artifact_path

    used = set()
    with contextlib.suppress(FileNotFoundError), _artifact_path().open() as lines:
        for line in lines:
            if incident_id not in line:
                continue
            record = json.loads(line)
            if record.get("record_type") == "model_call":
                used.add(str(record["routing"]["requested_model"]))
    return sorted(used)


async def snapshot(args: dict[str, Any]) -> dict[str, Any]:
    """What happened to one cluster's incidents since `since`, from the stores."""
    from sqlalchemy import select

    from backend import database, models
    from sre_agent import spend_guard
    from sre_agent.execution_context import ExecutionContext
    from sre_agent.write_target import missing_write_credentials

    cluster_id = uuid.UUID(args["cluster_id"])
    since = datetime.fromisoformat(args["since"])
    out: dict[str, Any] = {"incidents": {}, "writes": []}
    async with database.AsyncSessionLocal() as db:

        async def rows(model, *where):
            return (await db.execute(select(model).where(*where))).scalars().all()

        cluster = await db.get(models.Cluster, cluster_id)
        context = ExecutionContext.from_cluster(cluster)
        out["cluster"] = {
            "approval_ttl_minutes": cluster.approval_ttl_minutes,
            "llm_model": cluster.llm_model,
            "router": bool(cluster.llm_router_enabled),
            "saves": [f for f in ("k8s_api_server", "github_repo") if getattr(cluster, f)],
            "missing_write_credentials": [
                m for m in (missing_write_credentials(k, context) for k in ("rollback", "code_fix")) if m
            ],
        }
        for incident in await rows(
            models.Incident,
            models.Incident.cluster_id == cluster_id,
            models.Incident.created_at >= since,
        ):
            key = str(incident.id)
            events = await rows(
                models.IncidentTimelineEvent,
                models.IncidentTimelineEvent.incident_id == incident.id,
            )
            human = [
                json.loads(e.payload_json or "{}").get("mode")
                for e in events
                if e.event_type == "human_message"
            ]
            out["incidents"][key] = {
                "title": incident.title,
                "status": _value(incident.status),
                "events": dict(Counter(e.event_type for e in events)),
                "human_modes": dict(Counter(str(m) for m in human)),
                "jobs": [
                    {"type": _value(j.job_type), "status": _value(j.status)}
                    for j in await rows(models.Job, models.Job.incident_id == incident.id)
                ],
                "approvals": [
                    {
                        "id": str(a.id),
                        "action_hash": a.action_hash,
                        "status": _value(a.status),
                        "decided_by": a.decided_by,
                        "ttl_minutes": (a.expires_at - a.created_at).total_seconds() / 60,
                    }
                    for a in await rows(
                        models.ApprovalRequest, models.ApprovalRequest.incident_id == incident.id
                    )
                ],
                "spent_usd": spend_guard.status(incident_id=key)["incident_spent_usd"],
                "models": _models_used(key),
            }
        for event in await rows(
            models.AuditEvent,
            models.AuditEvent.cluster_id == cluster_id,
            models.AuditEvent.timestamp >= since,
            # Only the mutation gateway writes these, as JSON; an admin's
            # change is recorded in plain words.
            models.AuditEvent.outcome == "EXECUTED",
        ):
            details = json.loads(event.details or "{}")
            if details.get("mode") == "live":
                out["writes"].append(
                    {
                        "incident_id": details.get("incident_id"),
                        "action": event.action_type.lower(),
                        "target": event.resource_target,
                        "command": details.get("command"),
                        "human_approved": details.get("human_approved"),
                    }
                )
    out["spend"] = spend_guard.status()
    return out


async def spend(args: dict[str, Any]) -> dict[str, Any]:
    from sre_agent import spend_guard

    readings = {
        i: spend_guard.status(incident_id=i)["incident_spent_usd"]
        for i in args.get("incident_ids", ())
    }
    return {**spend_guard.status(), "incidents": readings}


OPERATIONS = {f.__name__: f for f in (slack, tenant_up, tenant_down, snapshot, spend)}


async def perform(args: dict[str, Any]) -> dict[str, Any]:
    return await OPERATIONS[args["op"]](args)


if __name__ == "__main__":
    import logging

    logging.disable(logging.CRITICAL)
    print("ACCEPT " + json.dumps(asyncio.run(perform(json.loads(sys.argv[1])))))
