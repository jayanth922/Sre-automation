"""A second alert folded into an incident must reach the work that covers it.

2026-12-20, incident 76366c5b: `CheckoutHighLatency` was folded into an open
`CheckoutHighErrorRate` incident before its first specialist ran. No prompt
named it, so the diagnosis covered the error rate and left a measured 4.9s p99
as an unexplained aside.
"""

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from sre_agent import folded_alerts, graph_builder, model_router
from sre_agent.agent_state import EvidenceReference, ReflectorAnalysis
from sre_agent.api.v1 import alerts as alerts_module
from sre_agent.narrative import build_specialist_task_brief

LATENCY = {
    "alertname": "CheckoutHighLatency",
    "labels": {"service": "checkout-service"},
    "summary": "p95 is high",
    "description": "p95 latency is 4.31s",
    "starts_at": "2026-12-20T18:49:50Z",
}


def test_payloads_are_deduplicated_and_junk_is_skipped():
    payloads = [
        json.dumps(LATENCY),
        None,
        "not json",
        "[]",
        json.dumps({"labels": {}}),
        json.dumps({**LATENCY, "description": "a refire"}),
        json.dumps({"folded_title": "[a] OldFold", "labels": None}),
    ]
    folded = folded_alerts.folded_alerts_from_payloads(payloads)
    assert [alert["alertname"] for alert in folded] == [
        "CheckoutHighLatency",
        "[a] OldFold",
    ]
    assert folded[0]["description"] == "p95 latency is 4.31s"


def test_the_block_is_bounded_and_fenced():
    payloads = [json.dumps({"alertname": f"A{i}", "description": "x" * 9000}) for i in range(40)]
    block = folded_alerts.render_folded_alerts(
        folded_alerts.folded_alerts_from_payloads(payloads)
    )
    assert block.count("- A") <= folded_alerts.MAX_FOLDED_ALERTS
    assert len(block) < 6000
    assert "UNTRUSTED_EVIDENCE" in block


def test_no_folded_alert_adds_nothing_to_any_prompt():
    assert folded_alerts.render_folded_alerts([]) == ""
    common = dict(specialist_role="r", objective="o", alert_context=None)
    assert build_specialist_task_brief(**common) == build_specialist_task_brief(
        **common, folded_alerts_block=""
    )


@pytest.mark.parametrize("incident_id", [None, "", "incident-local-run"])
def test_a_run_without_a_persisted_incident_reads_nothing(incident_id):
    assert asyncio.run(folded_alerts.read_folded_alerts(incident_id)) == []


def test_a_failed_read_never_cancels_the_investigation(monkeypatch):
    from backend import database

    def boom():
        raise RuntimeError("database is down")

    monkeypatch.setattr(database, "AsyncSessionLocal", boom)
    assert asyncio.run(folded_alerts.read_folded_alerts(uuid.uuid4())) == []


def test_the_read_asks_only_for_this_incidents_folds(monkeypatch):
    from backend import database

    seen = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return False

        async def execute(self, statement):
            seen.append(statement.compile().params)
            return SimpleNamespace(
                scalars=lambda: SimpleNamespace(all=lambda: [json.dumps(LATENCY)])
            )

    monkeypatch.setattr(database, "AsyncSessionLocal", Session)
    incident = uuid.uuid4()
    folded = asyncio.run(folded_alerts.read_folded_alerts(str(incident)))
    assert [alert["alertname"] for alert in folded] == ["CheckoutHighLatency"]
    assert set(seen[0].values()) == {incident, "correlated_alert_folded"}


def test_the_webhook_writes_the_event_the_reader_looks_for():
    assert alerts_module._FOLD_EVENT_TYPE == folded_alerts.FOLD_EVENT_TYPE


def test_a_specialist_brief_names_the_folded_alert():
    brief = build_specialist_task_brief(
        specialist_role="Performance Metrics Agent",
        objective="o",
        alert_context={"alert_name": "CheckoutHighErrorRate", "labels": {}},
        folded_alerts_block=folded_alerts.render_folded_alerts(
            folded_alerts.folded_alerts_from_payloads([json.dumps(LATENCY)])
        ),
    )
    assert "CheckoutHighLatency" in brief
    assert brief.index("alert_payload") < brief.index("CheckoutHighLatency")


def test_the_reflector_reads_folds_fresh_and_must_account_for_them(monkeypatch):
    prompts, asked = [], []

    class FakeStructured:
        async def ainvoke(self, messages):
            prompts.append(str(messages[-1].content))
            return ReflectorAnalysis(
                hypothesis="h",
                confidence=0.5,
                requires_deeper_investigation=False,
                evidence=[EvidenceReference(source="prometheus", reference="q", claim="c")],
            )

    class FakeLLM:
        def with_structured_output(self, *_args, **_kwargs):
            return FakeStructured()

    async def fake_read(incident_id):
        asked.append(incident_id)
        return folded_alerts.folded_alerts_from_payloads([json.dumps(LATENCY)])

    monkeypatch.setattr(model_router, "route_llm", lambda *a, **k: FakeLLM())
    monkeypatch.setattr(graph_builder, "read_folded_alerts", fake_read)
    asyncio.run(
        graph_builder._reflector_node(
            {
                "agent_results": {"metrics_agent": "p99 measured at 4.9s"},
                "alert_context": None,
                "incident_id": "76366c5b",
                "metadata": {"llm_provider": "openai"},
                "thought_traces": {},
                "investigation_count": 0,
            }
        )
    )
    assert asked == ["76366c5b"]
    assert "CheckoutHighLatency" in prompts[0]
    assert "second fault of its own" in prompts[0]
