"""Looking at the analytics page is free; only asking for advice calls a model."""

import asyncio
import json
import uuid
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from sre_agent import spend_guard
from sre_agent.api.v1 import recommendations

ORG = uuid.uuid4()


class _Db:
    """Answers the endpoint's three statements in the order it makes them."""

    def __init__(self, total=3, org_id=ORG):
        self.cluster = SimpleNamespace(name="checkout-prod", org_id=org_id)
        self.rows = [
            [SimpleNamespace(total=total, resolved=2, avg_secs=Decimal("600.0000"))],
            [SimpleNamespace(title="CheckoutHighErrorRate", count=3)],
            [SimpleNamespace(severity="critical", count=3)],
        ]

    async def get(self, _model, _key):
        return self.cluster

    async def execute(self, _statement):
        rows = self.rows.pop(0)
        return SimpleNamespace(first=lambda: rows[0], fetchall=lambda: rows)


def _refusal(reason):
    return spend_guard.SpendRefused(
        reason,
        incident_id=None,
        day="2026-12-18",
        requested_micros=10_000,
        incident_micros=0,
        incident_calls=0,
        day_micros=19_990_000,
        caps=spend_guard.SpendCaps(incident_micros=3_000_000, daily_micros=20_000_000),
        halt={"reason": "after the rehearsal"},
    )


def _call(endpoint, db):
    return asyncio.run(endpoint(uuid.uuid4(), SimpleNamespace(org_id=ORG), db))


@pytest.fixture
def model(monkeypatch):
    calls = []

    async def generate(summary, _cluster):
        calls.append(summary)
        return "**[Alerting]** Page on burn rate."

    monkeypatch.setattr(recommendations, "_generate_recommendations", generate)
    return calls


def test_viewing_the_page_never_calls_a_model(model):
    out = _call(recommendations.get_cluster_recommendations, _Db())
    assert model == []
    assert out["recommendations"] is None
    assert out["unavailable"] is None
    assert out["stats"] == {"total": 3, "mttr_minutes": 10.0, "resolution_rate": 66.7}
    # Postgres averages are Decimals, and a Decimal reaches the page as text.
    json.dumps(out["stats"])


def test_asking_for_advice_calls_it_once(model):
    out = _call(recommendations.generate_cluster_recommendations, _Db())
    assert len(model) == 1
    assert model[0]["top_alerts"] == [{"title": "CheckoutHighErrorRate", "count": 3}]
    assert out["recommendations"].startswith("**[Alerting]**")
    assert out["generated_at"]


def test_a_quiet_cluster_is_answered_without_a_model(model):
    out = _call(recommendations.generate_cluster_recommendations, _Db(total=0))
    assert model == []
    assert "No incidents" in out["recommendations"]


@pytest.mark.parametrize(
    "reason, said",
    [
        (spend_guard.HALTED, "paused"),
        (spend_guard.DAILY_CAP, "limit is reached"),
        ("ledger_unavailable", "couldn't be checked"),
    ],
)
def test_a_refused_call_is_explained_rather_than_a_server_error(monkeypatch, reason, said):
    async def refused(_summary, _cluster):
        raise _refusal(reason)

    monkeypatch.setattr(recommendations, "_generate_recommendations", refused)
    out = _call(recommendations.generate_cluster_recommendations, _Db())

    assert out["recommendations"] is None
    assert said in out["unavailable"]
    # The caps and the day's total belong to the host, not to this tenant.
    assert "$" not in out["unavailable"]
    assert "rehearsal" not in out["unavailable"]


@pytest.mark.parametrize(
    "endpoint",
    [
        recommendations.get_cluster_recommendations,
        recommendations.generate_cluster_recommendations,
    ],
)
def test_another_organizations_cluster_is_not_found(model, endpoint):
    with pytest.raises(HTTPException) as refused:
        _call(endpoint, _Db(org_id=uuid.uuid4()))
    assert refused.value.status_code == 404
    assert model == []
