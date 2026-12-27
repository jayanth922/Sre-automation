"""Runbooks are the solution book: no runbook, no automated fix.

The planner may diagnose freely, but every action that changes the cluster has
to be one a reviewed runbook prescribes for the firing alert, all from the same
branch. Anything else is replaced by an escalation that tells the operator
automated remediation is not possible.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.tools import ToolException

from sre_agent import graph_builder, model_router
from sre_agent.agent_state import AlertContext, ReflectorAnalysis, RemediationPlan
from sre_agent.approval_flow import format_approval_request
from sre_agent.mcp_tool_wrapper import ToolError, ToolExecutionError
from sre_agent.runbook_authority import (
    RunbookSourceUnavailable,
    authorize_plan,
    parse_runbook,
    retrieve_runbooks,
    runbook_only_remediation,
)

_RUNBOOKS = Path(__file__).resolve().parents[1] / "examples" / "meridian" / "runbooks"


def _example(name):
    return parse_runbook(name, (_RUNBOOKS / f"{name}.md").read_text())


def _act(action_type, target, **parameters):
    return SimpleNamespace(action_type=action_type, target=target, parameters=parameters)


@pytest.fixture(scope="module")
def library():
    return [
        _example(n)
        for n in (
            "payment-provider-down", "checkout-failing-orders", "checkout-slow",
            "inventory-lookups-failing", "checkout-leaking-memory",
        )
    ]


def test_the_shipped_runbooks_parse_into_branches_with_their_alerts(library):
    oom = next(rb for rb in library if rb.title == "checkout-leaking-memory")

    assert oom.addresses("CheckoutMemoryApproachingLimit")
    assert not oom.addresses("PaymentProviderDown")
    assert [b.heading for b in oom.branches] == [
        "Branch A — Action: none, close the incident",
        "Branch B — Action: escalate only (no measurements)",
        "Branch C — Action: undo the release that leaks",
        "Branch D — Action: restart checkout",
    ]
    assert oom.branches[3].covers("restart_deployment", "checkout-service")
    assert not oom.draft


def test_a_prescribed_fix_is_authorized_and_names_its_branch(library):
    verdict = authorize_plan(
        [_act("restart", "deployment/checkout-service")],
        library,
        "CheckoutMemoryApproachingLimit",
        said=["Branch D step 1: restart.", "Branch C is excluded: no release lines up."],
    )

    assert verdict.authorized
    assert verdict.reference == "checkout-leaking-memory → Branch D — Action: restart checkout"


@pytest.mark.parametrize(
    "said", [[], ["Not Branch C: no release. Branch D applies."], ["Branch DX", "Branch B"]]
)
def test_a_branch_the_plan_does_not_settle_is_not_cited(library, said):
    """2026-12-27, incident d23c6034: branches C and D both prescribe the
    restart, the plan followed D, and the page cited C as if it were known."""
    verdict = authorize_plan(
        [_act("restart", "checkout-service")],
        library,
        "CheckoutMemoryApproachingLimit",
        said=said,
    )

    assert verdict.authorized
    assert verdict.reference == "checkout-leaking-memory"
    assert "in 2 of its branches" in verdict.reason


def test_the_only_branch_that_prescribes_the_fix_is_cited_without_the_plans_words(library):
    verdict = authorize_plan(
        [_act("rollback", "checkout-service")], library, "CheckoutMemoryApproachingLimit"
    )

    assert "Branch C" in verdict.reference


def test_an_action_no_runbook_prescribes_is_refused(library):
    verdict = authorize_plan(
        [_act("scale", "checkout-service", replicas=4)], library, "CheckoutMemoryApproachingLimit"
    )

    assert not verdict.authorized
    assert verdict.unprescribed == ("scale checkout-service",)


def test_a_runbook_for_another_alert_authorizes_nothing(library):
    """Search ranks on any shared token; retrieval is not applicability."""
    verdict = authorize_plan(
        [_act("restart", "checkout-service")], library, "PaymentProviderDown"
    )

    assert not verdict.authorized


def test_an_alert_no_runbook_lists_is_not_remediable(library):
    verdict = authorize_plan([_act("restart", "cart-service")], library, "CartQueueBacklog")

    assert not verdict.authorized
    assert verdict.reason.startswith("No runbook addresses CartQueueBacklog.")


def test_actions_from_different_branches_are_not_a_prescription(library):
    """Branch C restarts payment, Branch E restarts checkout; nobody wrote both."""
    verdict = authorize_plan(
        [_act("restart", "checkout-service"), _act("restart", "payment-service")],
        library,
        "CheckoutHighLatency",
    )

    assert not verdict.authorized
    assert verdict.unprescribed == ()
    assert "no single runbook branch" in verdict.reason


def test_an_env_prescription_does_not_license_a_memory_patch():
    latency = [_example("inventory-slow-queries")]

    env = authorize_plan(
        [_act("config_change", "inventory-service", env={"SLOW_QUERY_RATE": "0"})],
        latency,
        "InventorySlowQueries",
    )
    memory = authorize_plan(
        [_act("config_change", "inventory-service", memory="1Gi")],
        latency,
        "InventorySlowQueries",
    )

    assert env.authorized
    assert not memory.authorized


def test_a_named_target_is_authorized_for_its_own_alert(library):
    verdict = authorize_plan(
        [_act("rollback", "inventory-service")], library, "InventoryHighErrorRate"
    )

    assert verdict.authorized
    assert "Branch D" in verdict.branch


def test_a_negated_call_prescribes_nothing():
    rb = parse_runbook(
        "rb",
        "Alert Name: X\n\n## Action\n\nDo not run scale_deployment(name=\"api\").\n"
        "restart_deployment(name=\"api\")\n",
    )

    assert authorize_plan([_act("restart", "api")], [rb], "X").authorized
    assert not authorize_plan([_act("scale", "api")], [rb], "X").authorized


def test_a_placeholder_step_covers_the_alerted_service_and_no_other():
    """Writes run on the deployment the plan names, so `<service>` has to mean
    the alerted service: otherwise it would authorize restarting anything."""
    rb = parse_runbook(
        "rb", "Alert Name: X\n\n## Action\n\nrestart_deployment(name=\"<service>\")\n"
    )

    def verdict(target):
        return authorize_plan([_act("restart", target)], [rb], "X", "checkout-service")

    assert verdict("checkout-service").authorized
    assert verdict("the checkout deployment").authorized
    assert not verdict("payment-service").authorized
    assert not verdict("the payment deployment").authorized


def test_a_named_dependency_step_covers_that_dependency(library):
    def verdict(target):
        return authorize_plan(
            [_act("restart", target)], library, "CheckoutHighLatency", "checkout-service"
        )

    assert verdict("payment-service").authorized
    assert not verdict("load-generator").authorized


def test_calls_outside_an_action_section_prescribe_nothing():
    rb = parse_runbook(
        "rb", "Alert Name: X\n\n## Diagnosis\n\nrestart_deployment(name=\"api\")\n"
    )

    assert not authorize_plan([_act("restart", "api")], [rb], "X").authorized


@pytest.mark.parametrize(
    "title, banner",
    [
        ("RB-AUTO-oom-api | api | Oom", ""),
        ("OOM fix", "> Auto-generated from incident 1234. Review and promote.\n\n"),
    ],
)
def test_an_auto_generated_runbook_is_a_draft_until_a_human_promotes_it(title, banner):
    rb = parse_runbook(
        title, f"{banner}Alert Name: X\n\n## Action\n\nrestart_deployment(name=\"api\")\n"
    )

    verdict = authorize_plan([_act("restart", "api")], [rb], "X")

    assert rb.draft
    assert not verdict.authorized
    assert "unreviewed auto-generated drafts" in verdict.reason


def test_escalating_or_inspecting_needs_no_prescription(library):
    plan = [_act("inspect", "checkout-service"), _act("escalate", "checkout-service")]

    assert authorize_plan(plan, library, "CheckoutHighErrorRate").authorized


def test_runbook_only_is_the_default(monkeypatch):
    monkeypatch.delenv("RUNBOOK_ONLY_REMEDIATION", raising=False)
    assert runbook_only_remediation()
    monkeypatch.setenv("RUNBOOK_ONLY_REMEDIATION", "false")
    assert not runbook_only_remediation()


# ---------------------------------------------------------------------------
# The planner node, end to end with stub tools and a stub model.
# ---------------------------------------------------------------------------


class _Tool:
    def __init__(self, name, fn):
        self.name = name
        self.calls = []
        self._fn = fn

    async def ainvoke(self, args):
        self.calls.append(args)
        return self._fn(args)


def _notion(pages):
    """search_runbooks / get_runbook_content over {page_id: (title, markdown)}."""

    def search(args):
        results = [
            {"runbook_id": pid, "title": title, "path": f"https://notion.so/{pid}"}
            for pid, (title, _) in pages.items()
        ]
        return json.dumps({"query": args.get("query"), "count": len(results), "results": results})

    def content(args):
        title, markdown = pages[args["page_id"]]
        return [{"type": "text", "text": json.dumps({"title": title, "content": markdown})}]

    return [_Tool("search_runbooks", search), _Tool("get_runbook_content", content)]


def _state(alert="CheckoutMemoryApproachingLimit", service="checkout-service"):
    return {
        "metadata": {},
        "alert_context": AlertContext(
            alert_name=alert, severity="critical", labels={"service": service}
        ),
        "reflector_analysis": ReflectorAnalysis(
            hypothesis="checkout-service leaks memory until OOMKilled",
            confidence=0.9,
            reasoning="working set climbs to the limit on every pod",
        ),
    }


def _model(monkeypatch, actions, hypothesis="checkout-service leaks memory until OOMKilled"):
    seen = {"prompts": []}

    class Structured:
        async def ainvoke(self, messages):
            seen["prompts"].append(messages[-1].content)
            return RemediationPlan(
                plan_id="x",
                hypothesis=hypothesis,
                actions=actions,
                estimated_duration="5 minutes",
                risk_level="medium",
                runbook_reference="model's own claim",
            )

    class LLM:
        def with_structured_output(self, schema, method=None, **kwargs):
            return Structured()

    monkeypatch.setattr(model_router, "route_llm", lambda *a, **k: LLM())
    return seen


@pytest.fixture
def oom_notion():
    return _notion({
        "p-oom": ("Checkout is leaking memory", (_RUNBOOKS / "checkout-leaking-memory.md").read_text())
    })


def test_the_planner_cites_the_branch_the_restart_says_it_follows(monkeypatch, oom_notion):
    """The hypothesis names a branch it ruled out as well; the action settles it."""
    monkeypatch.delenv("RUNBOOK_ONLY_REMEDIATION", raising=False)
    _model(
        monkeypatch,
        [{"action_type": "restart", "target": "checkout-service", "safety_check": "Branch D step 1"}],
        hypothesis="checkout-service leaks memory; no release, so not Branch C but Branch D",
    )

    result = asyncio.run(graph_builder._planner_node(_state(), oom_notion))

    assert result["remediation_plan"].runbook_reference == (
        "Checkout is leaking memory → Branch D — Action: restart checkout"
    )


def test_the_planner_keeps_a_prescribed_plan_and_cites_the_branch(monkeypatch, oom_notion):
    monkeypatch.delenv("RUNBOOK_ONLY_REMEDIATION", raising=False)
    seen = _model(monkeypatch, [
        {"action_type": "restart", "target": "checkout-service", "safety_check": "rollout"},
    ])

    result = asyncio.run(graph_builder._planner_node(_state(), oom_notion))
    plan = result["remediation_plan"]

    assert [a.action_type for a in plan.actions] == ["restart"]
    assert plan.runbook_gap is None
    assert plan.runbook_reference == "Checkout is leaking memory"
    assert plan.source_runbook_url == "https://notion.so/p-oom"
    # The model was shown the full runbook, not a search excerpt.
    assert "Branch D — Action: restart checkout" in seen["prompts"][0]
    assert "THE RUNBOOKS ABOVE ARE THE ONLY PERMITTED FIXES" in seen["prompts"][0]
    search, content = oom_notion
    assert search.calls == [{
        "query": "CheckoutMemoryApproachingLimit",
        "alert_name": "CheckoutMemoryApproachingLimit",
        "service": "checkout-service",
    }]
    assert content.calls == [{"page_id": "p-oom"}]


def test_the_planner_reads_the_last_branch_and_the_whole_analysis(monkeypatch):
    """2026-12-19: a 6,000-character cap ended checkout's 8,700-character
    runbook just after the heading of the rollback branch, and kept under half
    of the analysis. The planner may only propose what a branch prescribes."""
    monkeypatch.delenv("RUNBOOK_ONLY_REMEDIATION", raising=False)
    runbook = (_RUNBOOKS / "checkout-failing-orders.md").read_text()
    seen = _model(monkeypatch, [])
    state = _state("CheckoutHighErrorRate", "checkout-service")
    state["reflector_analysis"] = state["reflector_analysis"].model_copy(
        update={"reasoning": "r" * 9000 + " the reading that decides the branch"}
    )

    asyncio.run(
        graph_builder._planner_node(
            state, _notion({"p-err": ("Checkout is failing orders", runbook)})
        )
    )

    # The evidence block is JSON, so line breaks in it are written out.
    prompt = seen["prompts"][0].replace("\\n", "\n").replace('\\"', '"')
    last_branch = runbook[runbook.index("## Branch F"):].strip()
    assert "`rollback_deployment(" in last_branch
    assert last_branch in prompt
    assert "the reading that decides the branch" in prompt


def test_the_planner_discards_a_fix_the_runbook_does_not_prescribe(monkeypatch, oom_notion):
    monkeypatch.delenv("RUNBOOK_ONLY_REMEDIATION", raising=False)
    _model(monkeypatch, [
        {"action_type": "restart", "target": "checkout-service", "safety_check": "rollout"},
        {"action_type": "scale", "target": "checkout-service", "safety_check": "more pods"},
    ])

    plan = asyncio.run(graph_builder._planner_node(_state(), oom_notion))["remediation_plan"]

    assert [(a.action_type, a.target) for a in plan.actions] == [("escalate", "checkout-service")]
    assert "No runbook for CheckoutMemoryApproachingLimit prescribes scale checkout-service" in plan.runbook_gap
    assert "Automated remediation is not possible" in plan.runbook_gap
    assert plan.actions[0].parameters["reason"] == plan.runbook_gap
    # The diagnosis survives; only the invented remedy is dropped.
    assert plan.hypothesis == "checkout-service leaks memory until OOMKilled"


def test_with_no_runbook_for_the_alert_the_model_is_never_asked(monkeypatch, oom_notion):
    monkeypatch.delenv("RUNBOOK_ONLY_REMEDIATION", raising=False)
    seen = _model(monkeypatch, [])

    result = asyncio.run(
        graph_builder._planner_node(_state("CartQueueBacklog", "cart-service"), oom_notion)
    )
    plan = result["remediation_plan"]

    assert seen["prompts"] == []
    assert [(a.action_type, a.target) for a in plan.actions] == [("escalate", "cart-service")]
    assert plan.runbook_gap.startswith("No runbook addresses CartQueueBacklog.")
    assert result["approval_status"] == "APPROVED"


def test_an_unreadable_runbook_source_is_not_reported_as_a_missing_runbook(monkeypatch):
    """2026-12-19: the cluster had no Notion credentials, search came back
    empty, and the operator was told no runbook addressed the alert and to go
    and write one, though the runbook existed. A failed read must say so."""
    monkeypatch.delenv("RUNBOOK_ONLY_REMEDIATION", raising=False)
    seen = _model(monkeypatch, [])

    def search(args):
        return json.dumps({
            "query": args.get("query"), "count": 0, "results": [],
            "error": "Runbook source unavailable: no Notion credentials are configured "
                     "for this cluster (relayed or static)",
            "source_unavailable": True,
        })

    tools = [_Tool("search_runbooks", search), _Tool("get_runbook_content", lambda a: "{}")]
    result = asyncio.run(
        graph_builder._planner_node(_state("CheckoutHighErrorRate", "checkout-service"), tools)
    )
    plan = result["remediation_plan"]

    assert seen["prompts"] == []
    assert [(a.action_type, a.target) for a in plan.actions] == [("escalate", "checkout-service")]
    assert plan.runbook_gap.startswith(
        "The runbooks for CheckoutHighErrorRate could not be checked: no Notion credentials"
    )
    assert "No runbook addresses" not in plan.runbook_gap
    assert "write or update a runbook" not in plan.runbook_gap
    assert "restore the cluster's runbook source" in plan.runbook_gap


def test_a_planner_without_runbook_tools_says_it_could_not_check(monkeypatch):
    monkeypatch.delenv("RUNBOOK_ONLY_REMEDIATION", raising=False)
    _model(monkeypatch, [])
    result = asyncio.run(graph_builder._planner_node(_state(), []))
    gap = result["remediation_plan"].runbook_gap
    assert gap.startswith("The runbooks for CheckoutMemoryApproachingLimit could not be checked")


def test_the_approval_message_leads_with_the_gap():
    text = format_approval_request(
        {
            "severity": "SEV2",
            "aggregate_decision": "requires_approval",
            "action_reports": [],
            "runbook_gap": "No runbook addresses CartQueueBacklog. Automated remediation is not possible.",
        },
        datetime.now(timezone.utc),
    )

    assert "Automated remediation is not possible.* No runbook addresses CartQueueBacklog." in text


# ---------------------------------------------------------------------------
# Notion refusing a read (429 on 2026-12-22, with the console reading too).
# ---------------------------------------------------------------------------

_LIMITED = json.dumps({"error": "Failed to fetch runbook oom: Client error '429 Too Many Requests'"})
_GONE = json.dumps({"error": "Failed to fetch runbook oom: Client error '404 Not Found'"})
_OOM = 'Alert Name: CheckoutOOM\n\n## Action\n\nrestart_deployment(name="checkout-service")\n'


@pytest.fixture
def waits(monkeypatch):
    slept = []

    async def sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("sre_agent.runbook_authority.asyncio.sleep", sleep)
    return slept


def _returned(text):
    return text


def _raised(text):
    """What the MCP adapter does with a reply marked ``isError``."""
    raise ToolException(text)


def _raised_by_wrapper(text):
    """What the agent's wrapped tools do once their quick retries are spent."""
    raise ToolExecutionError(ToolError(tool_name="runbooks", error_message=text, retry_count=3))


@pytest.fixture(params=[_returned, _raised, _raised_by_wrapper], ids=lambda f: f.__name__.strip("_"))
def flaky(request):
    """A tool that gives these failures, in each form they arrive, before its own answers."""

    def make(tool, answers):
        pending, real = list(answers), tool._fn
        tool._fn = lambda args: request.param(pending.pop(0)) if pending else real(args)
        return tool

    return make


def test_a_rate_limited_runbook_page_is_read_again(waits, flaky):
    search, content = _notion({"oom": ("OOM", _OOM)})
    found = asyncio.run(
        retrieve_runbooks(search, flaky(content, [_LIMITED, _LIMITED]), "CheckoutOOM")
    )
    assert [rb.title for rb, _ in found] == ["OOM"]
    assert waits == [2.0, 5.0]


def test_a_rate_limited_search_is_run_again(waits, flaky):
    search, content = _notion({"oom": ("OOM", _OOM)})
    refused = json.dumps({"source_unavailable": True, "error": "query failed: 429 Too Many Requests"})
    found = asyncio.run(retrieve_runbooks(flaky(search, [refused]), content, "CheckoutOOM"))
    assert len(found) == 1 and waits == [2.0]


@pytest.mark.parametrize("answer, retries", [(_LIMITED, 3), (_GONE, 0)], ids=["429", "404"])
def test_an_unreadable_runbook_is_not_a_missing_one(waits, flaky, answer, retries):
    """It used to be skipped, and the operator told no runbook exists."""
    search, content = _notion({"oom": ("OOM", _OOM)})
    with pytest.raises(RunbookSourceUnavailable, match="could not read OOM"):
        asyncio.run(retrieve_runbooks(search, flaky(content, [answer] * 9), "CheckoutOOM"))
    assert len(waits) == retries


def test_one_unreadable_page_does_not_hide_a_runbook_that_was_read(waits, flaky):
    search, content = _notion({"other": ("Other", "Alert Name: Y\n"), "oom": ("OOM", _OOM)})
    found = asyncio.run(retrieve_runbooks(search, flaky(content, [_GONE]), "CheckoutOOM"))
    assert [rb.title for rb, _ in found] == ["OOM"]
