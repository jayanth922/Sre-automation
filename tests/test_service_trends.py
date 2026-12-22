"""A service's last hour, and the weeks nothing happened in."""

from __future__ import annotations

import asyncio
import base64
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from test_first_run_claim import _DATABASE_URL, _postgres_reachable, _scratch_database

from backend import models
from sre_agent import metrics_profile as mp
from sre_agent.api.v1 import analytics, services

ORG = uuid.uuid4()
_NOW = 1_800_000_030
_END = 1_800_000_000


def _trends(monkeypatch, answer):
    """The endpoint against a stub Prometheus; `answer(query)` -> httpx.Response."""
    config = json.dumps(mp.EXAMPLES)
    cluster = SimpleNamespace(
        org_id=ORG, metrics_config=config, namespace="shop", prometheus_url="http://prom.test"
    )
    asked = []

    def handle(request):
        asked.append(request.url)
        return answer(request.url.params["query"])

    async def load(*_args):
        return cluster

    monkeypatch.setattr(services, "_load_cluster", load)
    monkeypatch.setattr(services.time, "time", lambda: _NOW)
    monkeypatch.setattr(
        services, "tenant_client", lambda _timeout: httpx.AsyncClient(transport=httpx.MockTransport(handle))
    )
    body = asyncio.run(services.get_service_trends(uuid.uuid4(), "checkout", user=None, db=None))
    return body, asked


def _matrix(label, **series):
    return httpx.Response(
        200,
        json={
            "status": "success",
            "data": {"result": [{"metric": {label: name}, "values": v} for name, v in series.items()]},
        },
    )


def test_a_minute_without_a_reading_is_a_gap_not_a_zero(monkeypatch):
    cfg = mp.resolve(json.dumps(mp.EXAMPLES), "shop")
    label = cfg["service_label"]
    answers = {
        mp.q_service_rps(cfg): _matrix(label, checkout=[[_END - 60, "2"], [_END, "4"]], cart=[[_END, "9"]]),
        mp.q_service_total(cfg): _matrix(label, checkout=[[_END - 60, "2"], [_END, "4"]]),
        mp.q_service_errors(cfg): _matrix(label, checkout=[[_END, "1"]]),
        mp.q_service_latency(cfg, 0.95): _matrix(label, checkout=[[_END - 60, "NaN"], [_END, "120"]]),
    }
    body, asked = _trends(monkeypatch, lambda query: answers[query])

    assert (body["start"], body["end"], body["step_seconds"]) == (_END - 3600, _END, 60)
    assert all(len(body[k]) == 61 for k in ("rps", "error_pct", "p95_ms"))
    assert body["rps"][-3:] == [None, 2.0, 4.0]
    # Traffic with no error series is a real 0%; no traffic is no reading.
    assert body["error_pct"][-3:] == [None, 0.0, 25.0]
    assert body["p95_ms"][-3:] == [None, None, 120.0]
    assert {url.path for url in asked} == {"/api/v1/query_range"}


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (httpx.Response(503, text="overloaded"), "503"),
        (httpx.Response(400, json={"status": "error", "error": "bad query"}), "bad query"),
    ],
)
def test_a_failed_read_says_why_instead_of_drawing_nothing(monkeypatch, response, reason):
    with pytest.raises(HTTPException) as refused:
        _trends(monkeypatch, lambda _query: response)
    assert refused.value.status_code == 502
    assert reason in refused.value.detail


def test_quiet_weeks_are_listed_as_zero():
    # Wednesday to Wednesday: the first bucket is that week's Monday.
    since = datetime(2026, 11, 25, tzinfo=timezone.utc)
    until = datetime(2026, 12, 23, tzinfo=timezone.utc)
    weekly = analytics._weekly_series({date(2026, 11, 30): 4, date(2026, 12, 21): 1}, since, until)
    assert weekly == [
        {"week": "Nov 23", "count": 0},
        {"week": "Nov 30", "count": 4},
        {"week": "Dec 07", "count": 0},
        {"week": "Dec 14", "count": 0},
        {"week": "Dec 21", "count": 1},
    ]


@pytest.mark.skipif(not _DATABASE_URL.startswith("postgresql"), reason="date_trunc needs Postgres")
def test_each_incident_lands_in_its_utc_week(monkeypatch):
    if not _postgres_reachable():
        pytest.skip("no Postgres")
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", base64.b64encode(b"k" * 32).decode())
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY_VERSION", "1")

    async def scenario():
        async with _scratch_database() as sessions, sessions() as db:
            org = models.Organization(id=ORG, name="o", api_key="k")
            db.add(org)
            await db.flush()
            cluster = models.Cluster(org_id=ORG, name="c", token="t", token_hash="t")
            db.add(cluster)
            await db.flush()
            now = datetime.now(timezone.utc)
            for age in (0, 0, 21):
                db.add(
                    models.Incident(
                        cluster_id=cluster.id, title="[cart] X", severity="high", status="resolved",
                        created_at=now - timedelta(days=age),
                    )
                )
            await db.commit()
            user = SimpleNamespace(org_id=ORG)
            return await analytics.get_cluster_analytics(cluster.id, weeks=12, user=user, db=db)

    weekly = [w["count"] for w in asyncio.run(scenario())["weekly_incidents"]]
    assert len(weekly) == 13
    assert (weekly[-1], weekly[-4], sum(weekly)) == (2, 1, 3)
