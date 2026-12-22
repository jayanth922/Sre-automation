"""A run that learned nothing says why.

The skill, the incident memory and the runbook each decide not to be written
for several reasons, and each used to say so only in the log. The act report
now carries one outcome per artifact, and the incident page draws it.
"""

import asyncio
from types import SimpleNamespace

import pytest

from sre_agent import act_phase, graph_builder, runbook_generator, skill_store
from sre_agent.act_phase import ActReport, apply_skill_learning
from sre_agent.agent_state import AlertContext
from sre_agent.verified_learning import assess_learning_eligibility

LIVE = [{"action_type": "restart", "target": "inventory-service", "status": "EXECUTED"}]
RESOLVED = {"status": "RESOLVED", "detail": "recovered"}
FAILED = {"status": "FAILED", "detail": "still firing"}


def _alert():
    return AlertContext(
        alert_name="HighErrorRate",
        severity="critical",
        description="errors",
        labels={"service": "inventory-service"},
    )


def _learn(store=None, incident_id="inc-1", verification=None, live=None):
    return apply_skill_learning(
        {"alert_context": _alert(), "incident_id": incident_id, "metadata": {}},
        ActReport(
            severity="SEV3",
            severity_rationale="test",
            plan_present=True,
            aggregate_decision="requires_approval",
        ),
        store=store or skill_store.InMemorySkillStore(),
        verification_outcome=verification or RESOLVED,
        live_results=LIVE if live is None else live,
        human_approved=True,
    )


@pytest.fixture(autouse=True)
def _learning_on(monkeypatch):
    monkeypatch.delenv("SENTINEL_ABLATION_ARM", raising=False)


def test_a_verified_fix_says_which_skill_it_stored():
    result = _learn()
    assert result["skill_outcome"]["outcome"] == "stored"
    assert result["skill_outcome"]["reference"] == result["recorded_skill"]["skill_id"]


def test_a_failed_fix_is_stored_as_a_negative_with_its_reason():
    outcome = _learn(verification=FAILED)["skill_outcome"]
    assert outcome["outcome"] == "stored_negative"
    assert "verification reported FAILED" in outcome["reason"]
    assert outcome["reference"]


def test_frozen_learning_names_the_switch(monkeypatch):
    monkeypatch.setenv("SENTINEL_ABLATION_ARM", "full")
    result = _learn()
    assert result["recorded_skill"] is None
    assert result["skill_outcome"]["outcome"] == "not_stored"
    assert "SENTINEL_ABLATION_ARM=full" in result["skill_outcome"]["reason"]


def test_a_run_without_an_incident_id_says_so():
    outcome = _learn(incident_id=None, verification=FAILED)["skill_outcome"]
    assert outcome == {
        "outcome": "not_stored",
        "reason": "the run carries no incident id",
        "reference": None,
    }


def test_a_handoff_says_it_was_a_handoff():
    outcome = _learn(
        live=[{"action_type": "escalate", "target": "oncall", "status": "EXECUTED"}]
    )["skill_outcome"]
    assert outcome["outcome"] == "not_stored"
    assert "handed the incident to a person" in outcome["reason"]


def test_a_negative_that_cannot_be_stored_is_a_failure_without_the_error_text():
    class Broken(skill_store.InMemorySkillStore):
        def add_negative(self, exemplar):
            raise RuntimeError("postgres://user:hunter2@db")

    outcome = _learn(store=Broken(), verification=FAILED)["skill_outcome"]
    assert outcome["outcome"] == "failed"
    assert "RuntimeError" in outcome["reason"] and "hunter2" not in outcome["reason"]


def test_a_skill_file_that_cannot_be_written_is_not_called_stored(tmp_path):
    store = skill_store.JsonSkillStore(str(tmp_path / "skills.json"))
    assert _learn(store=store)["skill_outcome"]["outcome"] == "stored"
    store.path = str(tmp_path / "missing" / "skills.json")
    outcome = _learn(store=store)["skill_outcome"]
    assert outcome["outcome"] == "failed"
    assert "lost when it restarts" in outcome["reason"]


# ------------------------------------------------------------------ memory


def _promote(memory=None, *, verification=RESOLVED, incident_id="inc-1", org="org-1"):
    payload = {"live_results": LIVE}
    eligibility = assess_learning_eligibility(
        act_report={"plan_present": True},
        verification_outcome=verification,
        live_results=LIVE,
        human_approved=True,
    ).to_dict()
    graph_builder._promote_incident_memory(
        {"alert_context": _alert()},
        payload,
        eligibility=eligibility,
        incident_id=incident_id,
        metadata={"organization_id": org},
        memory=memory,
    )
    return payload["learning_outcomes"]["memory"]


def _memory(available=True, stores=True):
    return SimpleNamespace(
        is_available=lambda: available, store_incident=lambda *a, **k: stores
    )


@pytest.mark.parametrize(
    ("memory", "kwargs", "outcome", "words"),
    [
        (_memory(), {}, "stored", "recovery was verified"),
        (_memory(), {"org": None}, "stored", "later incidents will not find it"),
        (_memory(), {"verification": FAILED}, "not_stored", "not a verified success"),
        (_memory(), {"incident_id": None}, "not_stored", "no incident id"),
        (_memory(available=False), {}, "failed", "unavailable"),
        (_memory(stores=False), {}, "failed", "refused the write"),
    ],
)
def test_incident_memory_says_what_became_of_it(memory, kwargs, outcome, words):
    got = _promote(memory, **kwargs)
    assert got["outcome"] == outcome
    assert words in got["reason"]


# ----------------------------------------------------------------- runbook


@pytest.mark.parametrize(
    ("credentials", "outcome", "words"),
    [
        ({}, "not_stored", "no Notion runbook database"),
        ({"notion_api_key": "k", "notion_database_id": "d"}, "failed", "no page"),
    ],
)
def test_a_runbook_that_was_not_published_says_why(
    monkeypatch, credentials, outcome, words
):
    async def nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(runbook_generator, "write_runbook", nothing)
    monkeypatch.setattr(
        runbook_generator, "input_from_act", lambda *a, **k: SimpleNamespace()
    )
    payload = {}
    asyncio.run(
        graph_builder._publish_run_runbook(
            {},
            object(),
            payload,
            eligibility={"eligible_for_success": False, "outcome_class": "failed"},
            human_approved=True,
            execution_context=SimpleNamespace(credentials=credentials),
        )
    )
    got = payload["learning_outcomes"]["runbook"]
    assert got["outcome"] == outcome
    assert words in got["reason"]


def test_the_act_report_carries_an_outcome_for_every_artifact(monkeypatch):
    """Through the real node, with the skill and runbook steps both raising."""

    def broken(*_args, **_kwargs):
        raise ValueError("secret detail")

    monkeypatch.setattr(act_phase, "apply_skill_learning", broken)
    monkeypatch.setattr(graph_builder, "_publish_run_runbook", broken)
    report = asyncio.run(
        graph_builder._act_gate_node(
            {"alert_context": _alert(), "agent_results": {}, "metadata": {}}
        )
    )["metadata"]["act_report"]
    outcomes = report["learning_outcomes"]
    assert set(outcomes) == {"skill", "memory", "runbook"}
    assert outcomes["skill"]["outcome"] == outcomes["runbook"]["outcome"] == "failed"
    assert outcomes["memory"]["outcome"] == "not_stored"
    assert "secret detail" not in str(outcomes)
