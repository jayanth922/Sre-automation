#!/usr/bin/env python3
"""Unit tests for generative runbooks (project #5)."""

import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import asyncio  # noqa: E402

from sre_agent.runbook_generator import (  # noqa: E402
    RunbookInput,
    generate_runbook_llm,
    generate_runbook_markdown,
    input_from_act,
    runbook_filename,
    runbook_id,
    write_runbook,
)


def _inp(**kw):
    base = dict(
        alert_name="CheckoutHighErrorRate", service="checkout-service",
        failure_class="high_error_rate", severity="SEV2", severity_label="critical",
        hypothesis="Bad deploy raised the error rate.", confidence=0.82,
        actions=[{"action_type": "rollback", "target": "checkout-service"}],
        namespace="demo-app", incident_id="inc-1", skill_id="skill-high_error_rate-checkout-service",
    )
    base.update(kw)
    return RunbookInput(**base)


def test_runbook_id_and_filename_stable():
    inp = _inp(verification_status="RESOLVED")
    assert runbook_id(inp) == "RB-AUTO-high_error_rate-checkout-service"
    assert runbook_filename(inp) == "RB-AUTO-high_error_rate-checkout-service.md"


@pytest.mark.parametrize("status", ["pending", "unresolved", "dry_run", "blocked", None])
def test_a_negative_write_up_has_its_own_page_key(status):
    """Pages are upserted by title, so a shared key let a failed run archive
    the verified runbook for its class and service."""
    negative = _inp(verification_status=status)
    verified = _inp(verification_status="RESOLVED")

    assert runbook_id(negative) == "RB-AUTO-high_error_rate-checkout-service-negative"
    assert runbook_id(negative) != runbook_id(verified)
    # Still an unreviewed draft to the runbook authority: it authorizes nothing.
    assert runbook_id(negative).startswith("RB-AUTO-")


def test_frontmatter_is_valid_yaml_with_search_keys():
    md = generate_runbook_markdown(_inp(verification_status="RESOLVED"))
    assert md.startswith("---\n")
    fm_text = md.split("---", 2)[1]
    fm = yaml.safe_load(fm_text)
    # The runbooks server indexes these keys for search.
    assert fm["alert_name"] == "CheckoutHighErrorRate"
    assert fm["service"] == "checkout-service"
    assert fm["status"] == "Verified success"
    assert "verified-success" in fm["tags"]

    negative = yaml.safe_load(
        generate_runbook_markdown(_inp(verification_status="dry_run")).split("---", 2)[1]
    )
    assert negative["status"] == "Negative exemplar"
    assert "negative-exemplar" in negative["tags"]
    assert "high_error_rate" in fm["tags"]


def test_body_has_expected_sections_and_command():
    md = generate_runbook_markdown(_inp())
    for section in ("## Summary", "## Symptoms", "## Root cause", "## Remediation", "## Verification", "## Prevention"):
        assert section in md
    assert "sentinel rollback deployment/checkout-service -n demo-app --to-template=" in md
    assert "rollout undo" not in md
    assert "skill-high_error_rate-checkout-service" in md


def test_a_failed_run_is_written_up_as_what_really_ran_and_not_as_a_fix():
    """Seen live 2026-12-20: the page listed one escalation as "what the agent
    applied" while two writes had run, and promised a skill nobody stored."""
    state = {
        "alert_context": {"alert_name": "CheckoutHighLatency", "labels": {"service": "checkout-service"}},
        "reflector_analysis": {"hypothesis": "payment-service is slow", "confidence": 0.87},
        "metadata": {"cluster_namespace": "meridian"},
    }
    report = {"executed": [{"action_type": "escalate", "target": "payment-service"}]}
    live = [
        {"action_type": "restart", "target": "payment-service", "status": "EXECUTED",
         "command": "kubectl rollout restart deployment/payment-service -n meridian"},
        {"action_type": "scale", "target": "checkout-service", "status": "REFUSED"},
    ]

    inp = input_from_act(state, report, live_results=live)
    inp.verification_status = "failed"
    md = generate_runbook_markdown(inp)

    assert [a["action_type"] for a in inp.actions] == ["restart"]
    assert "rollout restart deployment/payment-service -n meridian" in md
    assert "in namespace `meridian`" in md
    assert "## Remediation attempted (not a verified fix" in md
    assert "what the agent applied" not in md
    assert "stored skill" not in md


def test_confidence_optional():
    md = generate_runbook_markdown(_inp(confidence=None))
    assert "## Root cause" in md  # still renders without confidence


def test_no_actions_renders_manual_step():
    md = generate_runbook_markdown(_inp(actions=[]))
    assert "investigate manually" in md.lower()


# ── input_from_act extraction ────────────────────────────────────────────────

@dataclass
class FakeAlert:
    severity: str
    labels: Dict[str, Any] = field(default_factory=dict)
    alert_name: str = "CheckoutHighErrorRate"


@dataclass
class FakeReport:
    severity: str = "SEV2"
    executed: List[Dict[str, Any]] = field(default_factory=list)
    action_reports: List[Dict[str, Any]] = field(default_factory=list)


def test_input_from_act_extracts_fields():
    state = {
        "alert_context": FakeAlert("critical", {"service": "checkout-service", "namespace": "demo-app"}),
        "reflector_analysis": {"hypothesis": "bad deploy", "confidence": 0.9},
        "incident_id": "inc-9",
    }
    report = FakeReport(severity="SEV2", executed=[{"action_type": "rollback", "target": "checkout-service"}])
    inp = input_from_act(state, report, skill_id="skill-x")
    assert inp.service == "checkout-service"
    assert inp.failure_class == "high_error_rate"
    assert inp.severity == "SEV2"
    assert inp.actions[0]["action_type"] == "rollback"
    assert inp.skill_id == "skill-x"


class _FakeLLM:
    def __init__(self, content, fail=False):
        self._content = content
        self._fail = fail

    async def ainvoke(self, messages):
        if self._fail:
            raise RuntimeError("llm down")
        class R:
            content = self._content
        return R()


def test_generate_runbook_llm_uses_model_body():
    body = "## Summary\nGenerated summary.\n## Root cause\nA bad deploy.\n## Remediation\nrollback."
    md = asyncio.run(generate_runbook_llm(_inp(), _FakeLLM(body)))
    assert "Generated summary." in md
    assert md.startswith("---\n")  # frontmatter preserved
    import yaml
    assert yaml.safe_load(md.split("---", 2)[1])["alert_name"] == "CheckoutHighErrorRate"


def test_generate_runbook_llm_falls_back_on_failure():
    md = asyncio.run(generate_runbook_llm(_inp(), _FakeLLM("", fail=True)))
    # Deterministic template fallback still produces a valid runbook.
    assert "## Summary" in md and "sentinel rollback deployment/checkout-service" in md


@dataclass
class FakeCtxWithTenant:
    organization_id: str = "org-1"
    cluster_id: str = "cluster-1"
    credentials: Dict[str, str] = field(default_factory=dict)


class _RecordingLLM:
    """Captures the HumanMessage content so tests can inspect what the model saw."""

    def __init__(self, content):
        self._content = content
        self.seen_prompt: Optional[str] = None

    async def ainvoke(self, messages):
        self.seen_prompt = messages[-1].content

        class R:
            content = self._content

        return R()


def test_generate_runbook_llm_includes_similar_incidents_when_tenant_scoped(monkeypatch):
    class FakeStore:
        def is_available(self):
            return True

        def search_similar_incidents(self, query, limit=5, organization_id=None, cluster_id=None):
            assert organization_id == "org-1" and cluster_id == "cluster-1"
            return [{"incident_id": "inc-old", "incident_text": "past incident", "metadata": {}}]

        def format_similar_incidents_for_prompt(self, similar):
            return "## Similar Past Incidents and Solutions:\n\npast incident\n"

    monkeypatch.setattr("sre_agent.memory_store.get_memory_store", lambda: FakeStore())

    llm = _RecordingLLM("## Summary\nok\n## Root cause\nx\n## Remediation\ny")
    asyncio.run(generate_runbook_llm(_inp(), llm, execution_context=FakeCtxWithTenant()))
    assert "Similar Past Incidents" in llm.seen_prompt


def test_generate_runbook_llm_excludes_current_incident_from_similar(monkeypatch):
    class FakeStore:
        def is_available(self):
            return True

        def search_similar_incidents(self, query, limit=5, organization_id=None, cluster_id=None):
            # inc-1 is the current incident (see _inp()) — must be filtered out.
            return [{"incident_id": "inc-1", "incident_text": "self-match", "metadata": {}}]

        def format_similar_incidents_for_prompt(self, similar):
            raise AssertionError("should not be called when no similar incidents remain")

    monkeypatch.setattr("sre_agent.memory_store.get_memory_store", lambda: FakeStore())

    llm = _RecordingLLM("## Summary\nok\n## Root cause\nx\n## Remediation\ny")
    asyncio.run(generate_runbook_llm(_inp(), llm, execution_context=FakeCtxWithTenant()))
    assert "Similar Past Incidents" not in llm.seen_prompt


def test_generate_runbook_llm_without_tenant_scope_skips_retrieval():
    llm = _RecordingLLM("## Summary\nok\n## Root cause\nx\n## Remediation\ny")
    asyncio.run(generate_runbook_llm(_inp(), llm, execution_context=None))
    assert "Similar Past Incidents" not in llm.seen_prompt


def test_generate_runbook_llm_retrieval_failure_does_not_break_generation(monkeypatch):
    def boom():
        raise RuntimeError("qdrant down")

    monkeypatch.setattr("sre_agent.memory_store.get_memory_store", boom)

    llm = _RecordingLLM("## Summary\nok\n## Root cause\nx\n## Remediation\ny")
    md = asyncio.run(generate_runbook_llm(_inp(), llm, execution_context=FakeCtxWithTenant()))
    assert "## Summary" in md


@dataclass
class FakeExecutionContext:
    credentials: Dict[str, str] = field(default_factory=dict)


def test_write_runbook_skips_without_notion_config():
    published = asyncio.run(write_runbook(_inp(), execution_context=None))
    assert published is None

    published = asyncio.run(write_runbook(_inp(), execution_context=FakeExecutionContext()))
    assert published is None


def test_write_runbook_publishes_to_notion(monkeypatch):
    calls = []

    async def fake_upsert(api_key, database_id, *, title, markdown_body, service, incident_type, severity):
        calls.append(
            dict(
                api_key=api_key, database_id=database_id, title=title,
                service=service, incident_type=incident_type, severity=severity,
            )
        )
        return {"id": "notion-page-id", "path": "https://notion.so/notion-page-id"}

    monkeypatch.setattr("sre_agent.notion_runbooks.upsert_notion_runbook", fake_upsert)

    ctx = FakeExecutionContext(credentials={"notion_api_key": "secret", "notion_database_id": "db-1"})
    published = asyncio.run(write_runbook(_inp(), execution_context=ctx))

    assert published == "https://notion.so/notion-page-id"
    assert len(calls) == 1
    assert calls[0]["api_key"] == "secret"
    assert calls[0]["database_id"] == "db-1"
    assert calls[0]["service"] == "checkout-service"
    assert calls[0]["incident_type"] == "high_error_rate"


def test_a_failed_run_never_replaces_the_verified_page(monkeypatch):
    """A verified recovery then a failed run of the same class and service:
    the failed run's upsert must name a different page, so the verified one
    is neither archived nor replaced, in Notion or in the semantic index."""
    titles, indexed = [], []

    async def fake_upsert(api_key, database_id, *, title, markdown_body, service, incident_type, severity):
        titles.append(title)
        return {"id": f"page-{len(titles)}", "path": f"https://notion.so/page-{len(titles)}"}

    class _Index:
        def is_available(self):
            return True

        def index_runbook(self, runbook_id, **kwargs):
            indexed.append(runbook_id)

    monkeypatch.setattr("sre_agent.notion_runbooks.upsert_notion_runbook", fake_upsert)
    monkeypatch.setattr("sre_agent.runbook_index.get_runbook_index", lambda: _Index())
    ctx = FakeExecutionContext(credentials={"notion_api_key": "secret", "notion_database_id": "db-1"})

    asyncio.run(write_runbook(_inp(verification_status="RESOLVED"), execution_context=ctx))
    asyncio.run(write_runbook(_inp(verification_status="unresolved"), execution_context=ctx))

    verified_title, negative_title = titles
    assert verified_title.startswith("RB-AUTO-high_error_rate-checkout-service | ")
    assert negative_title.startswith("RB-AUTO-high_error_rate-checkout-service-negative | ")
    assert indexed == [
        "RB-AUTO-high_error_rate-checkout-service",
        "RB-AUTO-high_error_rate-checkout-service-negative",
    ]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
