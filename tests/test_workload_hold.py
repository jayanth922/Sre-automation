"""Two open incidents may not change one workload on top of each other.

Real Postgres: the claim is about row locks, an advisory lock and rows
committed by another session, none of which a fake session has.
"""

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy.orm import Session

from backend import database, models
from sre_agent.mutation_gateway import (
    ESCALATING_REJECTIONS,
    MutationRejected,
    _incident_mutation_guard,
    _written_workload,
)
from tests.test_acceptance_harness import scratch  # noqa: F401

ROLLBACK = SimpleNamespace(
    action_type="rollback", target="deployment/checkout-service", parameters={"namespace": "shop"}
)


@pytest.fixture
def two(scratch, monkeypatch):  # noqa: F811
    """One cluster with two open incidents."""
    monkeypatch.setattr(database, "AsyncSessionLocal", scratch.sessions)
    with Session(scratch.engine) as db:
        org = models.Organization(name="Hold", api_key="k")
        db.add(org)
        db.flush()
        cluster = models.Cluster(org_id=org.id, name="c", token="t", token_hash="t")
        db.add(cluster)
        db.flush()
        incidents = [
            models.Incident(cluster_id=cluster.id, title=t, status="investigating")
            for t in ("Checkout errors", "Payment slow")
        ]
        db.add_all(incidents)
        db.commit()
        return SimpleNamespace(
            engine=scratch.engine,
            sessions=scratch.sessions,
            org=org.id,
            cluster=cluster.id,
            context=SimpleNamespace(cluster_id=str(cluster.id)),
            first=incidents[0].id,
            second=incidents[1].id,
        )


def _wrote(two, incident, *, minutes_ago=1.0, action=ROLLBACK, outcome="EXECUTED", detail="patched", mode="live"):
    return models.AuditEvent(
        cluster_id=two.cluster,
        organization_id=two.org,
        actor_type="AGENT",
        actor_id="sre-agent",
        action_type=action.action_type.upper(),
        resource_target=action.target,
        outcome=outcome,
        timestamp=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
        details=json.dumps(
            {
                "incident_id": str(incident),
                "action_type": action.action_type,
                "target": action.target,
                "parameters": action.parameters,
                "mode": mode,
                "execution_detail": detail,
            }
        ),
    )


def _save(two, *rows):
    with Session(two.engine) as db:
        db.add_all(rows)
        db.commit()


async def _try(two, incident, action=ROLLBACK):
    async with _incident_mutation_guard(str(incident), two.context, _written_workload(action)):
        return "written"


def _action(target, *, kind="restart", namespace="shop"):
    return SimpleNamespace(action_type=kind, target=target, parameters={"namespace": namespace})


def test_a_second_incident_waits_for_the_first_ones_fix(two):
    _save(two, _wrote(two, two.first))
    for spelling in ("deployment/checkout-service", "checkout-service", "shop/checkout-service"):
        with pytest.raises(MutationRejected) as refused:
            asyncio.run(_try(two, two.second, _action(spelling)))
        assert refused.value.code == "target_in_use"
        assert "Checkout errors" in refused.value.detail
    assert "target_in_use" in ESCALATING_REJECTIONS  # so the plan stops for a person


@pytest.mark.parametrize(
    "who, row, action",
    [
        ("first", {}, ROLLBACK),  # its own next step
        ("second", {}, _action("payment-service")),
        ("second", {}, _action("checkout-service", namespace="staging")),
        ("second", {"minutes_ago": 16}, ROLLBACK),
        ("second", {"outcome": "ERROR"}, ROLLBACK),
        ("second", {"mode": "dry_run"}, ROLLBACK),
        ("second", {"detail": "no write: already on the approved target; {}"}, ROLLBACK),
    ],
)
def test_nothing_else_is_held_up(two, who, row, action):
    _save(two, _wrote(two, two.first, **row))
    assert asyncio.run(_try(two, getattr(two, who), action)) == "written"


def test_a_resolved_incidents_write_no_longer_holds_the_workload(two):
    _save(two, _wrote(two, two.first))
    with Session(two.engine) as db:
        db.get(models.Incident, two.first).status = models.IncidentStatus.RESOLVED
        db.commit()
    assert asyncio.run(_try(two, two.second)) == "written"


def test_an_admins_change_in_plain_words_is_not_a_write(two):
    row = _wrote(two, two.first)
    row.details = "Autonomy changed to suggest only"
    _save(two, row)
    assert asyncio.run(_try(two, two.second)) == "written"


def test_two_writes_starting_together_have_one_winner(two):
    """Neither has written yet, so only the lock can keep them apart."""

    async def attempt(incident):
        async with _incident_mutation_guard(
            str(incident), two.context, _written_workload(ROLLBACK)
        ):
            await asyncio.sleep(0.3)  # the external write
            async with two.sessions() as db:
                db.add(_wrote(two, incident, minutes_ago=0))
                await db.commit()
            return "written"

    async def both():
        return await asyncio.gather(
            attempt(two.first), attempt(two.second), return_exceptions=True
        )

    results = asyncio.run(both())
    assert results.count("written") == 1
    assert [r.code for r in results if r != "written"] == ["target_in_use"]


def test_a_pull_request_holds_no_workload():
    assert _written_workload(_action("acme/shop", kind="code_fix")) is None
