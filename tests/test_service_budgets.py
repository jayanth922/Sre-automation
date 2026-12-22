"""Error budgets per service, from the target the agent sets severity with."""

from __future__ import annotations

import asyncio
import json
import uuid
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from sre_agent import metrics_profile as mp
from sre_agent.api.v1 import services


def _budgets(monkeypatch, answer, **profile):
    config = json.dumps({**mp.EXAMPLES, "slo_target": "0.99", **profile})
    cluster = SimpleNamespace(metrics_config=config, namespace="shop", prometheus_url="http://prom.test")

    async def load(*_args):
        return cluster

    monkeypatch.setattr(services, "_load_cluster", load)
    transport = httpx.MockTransport(lambda request: answer(request.url.params["query"]))
    monkeypatch.setattr(services, "tenant_client", lambda _timeout: httpx.AsyncClient(transport=transport))
    return asyncio.run(services.get_service_budgets(uuid.uuid4(), user=None, db=None))


def _vector(**values):
    label = mp.resolve(json.dumps(mp.EXAMPLES), "shop")["service_label"]
    rows = [{"metric": {label: name}, "value": [0, value]} for name, value in values.items()]
    return httpx.Response(200, json={"status": "success", "data": {"result": rows}})


def _answers():
    cfg = mp.resolve(json.dumps(mp.EXAMPLES), "shop")
    return {
        mp.q_service_requests(cfg, "30d"): _vector(cart="1000", checkout="1000", idle="0"),
        mp.q_service_requests(cfg, "30d", errors_only=True): _vector(checkout="65"),
        mp.q_service_requests(cfg, "1h"): _vector(cart="100", checkout="100"),
        mp.q_service_requests(cfg, "1h", errors_only=True): _vector(checkout="2"),
        f"count_over_time(({mp.q_service_total(cfg)})[30d:5m])": _vector(cart="324", checkout="324"),
    }


def test_a_budget_is_failures_against_the_target_the_agent_uses(monkeypatch):
    answers = _answers()
    body = _budgets(monkeypatch, lambda query: answers[query])
    assert (body["target_percent"], body["window_days"]) == (99.0, 30)
    cart, checkout, idle = body["services"]
    # Requests with no error series is a real zero.
    assert (cart["consumed_percent"], cart["burn_rate_1h"], cart["measured_hours"]) == (0.0, 0.0, 27.0)
    # 6.5% failed with 1% allowed: overspent, and said so rather than capped.
    assert (checkout["failed_percent"], checkout["consumed_percent"], checkout["burn_rate_1h"]) == (6.5, 650.0, 2.0)
    # No requests is no reading, not a full budget.
    assert (idle["consumed_percent"], idle["burn_rate_1h"]) == (None, None)


def test_a_failed_error_count_is_never_a_full_budget(monkeypatch):
    cfg = mp.resolve(json.dumps(mp.EXAMPLES), "shop")
    answers = _answers()
    answers[mp.q_service_requests(cfg, "30d", errors_only=True)] = httpx.Response(503, text="overloaded")
    with pytest.raises(HTTPException) as refused:
        _budgets(monkeypatch, lambda query: answers[query])
    assert refused.value.status_code == 502
    assert "503" in refused.value.detail


def test_without_a_target_there_is_no_budget_and_no_query(monkeypatch):
    def never(query):
        raise AssertionError(query)

    assert _budgets(monkeypatch, never, slo_target="")["target_percent"] is None
