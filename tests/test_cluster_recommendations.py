"""Looking at the analytics page is free; only asking for advice calls a model."""

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from sre_agent import spend_guard
from sre_agent.api.v1 import recommendations

ORG = uuid.uuid4()


class _Db:
    """Answers the endpoint's two statements in the order it makes them."""

    def __init__(self, total=3, org_id=ORG):
        self.cluster = SimpleNamespace(name="checkout-prod", org_id=org_id, advice=None, advice_at=None)
        self.commits = 0
        self.rows = [
            [SimpleNamespace(total=total, resolved=2, avg_secs=Decimal("600.0000"))],
            [SimpleNamespace(severity="critical", count=3)],
        ]

    async def get(self, _model, _key):
        return self.cluster

    async def commit(self):
        self.commits += 1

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


def _incident(days_ago, summary=None, title="[checkout] HighErrorRate"):
    return SimpleNamespace(
        id=uuid.uuid4(), title=title, summary=summary,
        created_at=datetime.now(timezone.utc) - timedelta(days=days_ago),
    )


def _outcome(verdict, *actions):
    return {
        "live_results": [{"action_type": a, "target": "checkout", "status": "EXECUTED"} for a in actions],
        "verification": {"status": verdict},
    }


@pytest.fixture(autouse=True)
def history(monkeypatch):
    rows = [_incident(1), _incident(2, "## TL;DR\nA bad release."), _incident(3), _incident(45)]
    outcomes = {
        rows[0].id: _outcome("RESOLVED", "inspect", "rollback"),
        rows[1].id: _outcome("FAILED", "rollback"),
        rows[2].id: _outcome(None, "escalate"),
    }

    async def incidents(_db, _cluster_id):
        return rows

    async def ended(_db, _cluster_id):
        return outcomes

    monkeypatch.setattr(recommendations.crud, "get_incidents_for_cluster", incidents)
    monkeypatch.setattr(recommendations.crud, "get_incident_outcomes", ended)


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
    assert model[0]["top_alerts"] == [
        {
            "title": "[checkout] HighErrorRate",
            "count": 3,
            "agent_fixes": {"rollback": {"times": 2, "recovered": 1}},
            "latest_report": "## TL;DR\nA bad release.",
        }
    ]
    assert out["recommendations"].startswith("**[Alerting]**")
    assert out["generated_at"]


def test_advice_is_kept_and_read_back_for_free(model):
    db = _Db()
    written = _call(recommendations.generate_cluster_recommendations, db)
    assert db.commits == 1
    db.rows = _Db().rows
    read = _call(recommendations.get_cluster_recommendations, db)
    assert len(model) == 1
    assert (read["recommendations"], read["generated_at"]) == (written["recommendations"], written["generated_at"])


def test_a_refusal_keeps_the_last_advice(monkeypatch):
    async def refused(_summary, _cluster):
        raise _refusal(spend_guard.HALTED)

    monkeypatch.setattr(recommendations, "_generate_recommendations", refused)
    db = _Db()
    db.cluster.advice, db.cluster.advice_at = "Older advice.", datetime(2026, 12, 1, tzinfo=timezone.utc)
    out = _call(recommendations.generate_cluster_recommendations, db)
    assert out["recommendations"] == "Older advice."
    assert "paused" in out["unavailable"]
    assert db.commits == 0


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
