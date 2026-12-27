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


def _checkout(hours=1, **who):
    return services.get_service_trends(uuid.uuid4(), "checkout", hours=hours, **who)


def _trends(monkeypatch, answer, call=None, config=None):
    """The endpoint against a stub Prometheus; `answer(query)` -> httpx.Response."""
    config = json.dumps(config or mp.EXAMPLES)
    cluster = SimpleNamespace(
        org_id=ORG, metrics_config=config, namespace="shop", prometheus_url="http://prom.test"
    )
    asked = []

    def handle(request):
        asked.append(request.url)
        return answer(request.url.params.get("query", request.url.path))

    async def load(*_args):
        return cluster

    monkeypatch.setattr(services, "_load_cluster", load)
    monkeypatch.setattr(services.time, "time", lambda: _NOW)
    monkeypatch.setattr(
        services, "tenant_client", lambda _timeout: httpx.AsyncClient(transport=httpx.MockTransport(handle))
    )
    body = asyncio.run((call or _checkout)(user=None, db=None))
    return body, asked


def _matrix(label, **series):
    return httpx.Response(
        200,
        json={
            "status": "success",
            "data": {"result": [{"metric": {label: name}, "values": v} for name, v in series.items()]},
        },
    )


def _vector(label, **values):
    return httpx.Response(
        200,
        json={
            "status": "success",
            "data": {"result": [{"metric": {label: n}, "value": [_END, v]} for n, v in values.items()]},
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
        mp.q_service_requests(cfg, "1h"): _vector(label, checkout="180.4", cart="9"),
        mp.q_service_requests(cfg, "1h", errors_only=True): _vector(label, checkout="2.02"),
    }
    body, asked = _trends(monkeypatch, lambda query: answers[query])

    assert (body["start"], body["end"], body["step_seconds"]) == (_END - 3600, _END, 60)
    assert all(len(body[k]) == 61 for k in ("rps", "error_pct", "p95_ms"))
    assert body["rps"][-3:] == [None, 2.0, 4.0]
    # Traffic with no error series is a real 0%; no traffic is no reading.
    assert body["error_pct"][-3:] == [None, 0.0, 25.0]
    assert body["p95_ms"][-3:] == [None, None, 120.0]
    assert (body["requests"], body["failed"]) == (180, 2)
    assert {url.path for url in asked} == {"/api/v1/query_range", "/api/v1/query"}


@pytest.mark.parametrize(("hours", "points"), [(6, 181), (24, 289), (72, 865)])
def test_a_longer_range_never_steps_over_a_reading(monkeypatch, hours, points):
    empty = httpx.Response(200, json={"status": "success", "data": {"result": []}})
    body, _ = _trends(monkeypatch, lambda _q: empty, lambda **who: _checkout(hours, **who))
    assert len(body["rps"]) == points
    assert body["step_seconds"] <= 300  # every query averages five minutes
    # Nothing served is not the same as nothing failed.
    assert body["requests"] is None and body["failed"] is None


def test_an_unknown_range_is_refused(monkeypatch):
    with pytest.raises(HTTPException) as refused:
        _trends(monkeypatch, lambda _q: None, lambda **who: _checkout(5, **who))
    assert refused.value.status_code == 400


def test_one_unreadable_cluster_signal_leaves_the_others(monkeypatch):
    cfg = mp.resolve(json.dumps(mp.EXAMPLES), "shop")
    good = httpx.Response(200, json={"status": "success", "data": {"result": [{"metric": {}, "values": [[_END, "7"]]}]}})

    def answer(query):
        return httpx.Response(500, text="no") if query == mp.q_cpu(cfg) else good

    body, _ = _trends(monkeypatch, answer, lambda **who: services.get_cluster_trends(uuid.uuid4(), **who))
    assert (body["errors"][-1], body["latency"][-1], body["cpu"][-1]) == (7.0, 7.0, None)


def test_a_cluster_without_a_cpu_query_has_no_cpu_and_keeps_the_rest(monkeypatch):
    saved = {k: mp.EXAMPLES[k] for k in mp.REQUIRED_KEYS}
    good = httpx.Response(200, json={"status": "success", "data": {"result": [
        {"metric": {}, "value": [_END, "7"], "values": [[_END, "7"]]}]}})
    for call in (services.get_cluster_trends, services.get_cluster_metrics):
        body, _ = _trends(monkeypatch, lambda _q: good, lambda **who: call(uuid.uuid4(), **who), config=saved)
        assert body["errors"] and "cpu" not in body and "mem" not in body


def test_a_rule_names_its_service_only_when_it_is_fixed(monkeypatch):
    def rule(name, **labels):
        return {"type": "alerting", "name": name, "state": "inactive", "duration": 60, "query": "up == 0", "labels": labels}

    groups = [{"rules": [rule("Down", service="cart", severity="critical"), rule("Crash", service="{{ $labels.container }}"), rule("Disk")]}]
    answer = httpx.Response(200, json={"status": "success", "data": {"groups": groups}})
    rows, _ = _trends(monkeypatch, lambda _p: answer, lambda **who: services.get_alert_rules(uuid.uuid4(), **who))
    assert [(r["name"], r["service"]) for r in rows] == [("Down", "cart"), ("Crash", None), ("Disk", None)]
    assert rows[0] | {"severity": "critical", "for_seconds": 60, "state": "inactive"} == rows[0]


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


def test_failed_requests_read_zero_when_nothing_has_failed_and_nothing_when_idle():
    """An error counter has no series until its first error."""
    query = mp.q_error_rate(dict(mp.EXAMPLES))
    failed, served = query.split(" / ", 1)
    assert failed.endswith("or vector(0))")
    assert "> 0)" in served and served.endswith("* 100")
