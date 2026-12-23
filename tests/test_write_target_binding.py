"""An approved write goes to the system the plan was made for, or nowhere."""

import asyncio
from types import SimpleNamespace

from sre_agent import act_phase
from sre_agent.approval_flow import compute_action_hash
from sre_agent.write_target import bind_write_targets, changed_write_target


def _context(server="https://k8s.one", repo="org/one"):
    return SimpleNamespace(
        credentials={
            "k8s_api_server": server,
            "k8s_token": "t",
            "github_repo": repo,
            "github_token": "g",
        }
    )


def _report():
    return SimpleNamespace(
        action_reports=[
            {"action_type": "restart"},
            {"action_type": "code_fix"},
            {"action_type": "notify"},
        ]
    )


def test_each_action_records_where_it_would_write():
    report = _report()
    bind_write_targets(report, _context())
    assert [a.get("write_target") for a in report.action_reports] == [
        "https://k8s.one",
        "org/one",
        None,
    ]


def test_the_approval_hash_covers_the_target():
    hashes = set()
    for server in ("https://k8s.one", "https://k8s.two"):
        report = _report()
        bind_write_targets(report, _context(server))
        hashes.add(compute_action_hash({"action_reports": report.action_reports}))
    assert len(hashes) == 2


def test_a_changed_or_cleared_target_is_named_and_an_equal_one_passes():
    changed = changed_write_target("https://k8s.one", "restart", _context("https://k8s.two"))
    assert "https://k8s.one" in changed and "https://k8s.two" in changed
    assert "nothing saved" in changed_write_target("https://k8s.one", "restart", _context(""))
    assert changed_write_target("https://k8s.one/", "restart", _context()) is None


def test_the_executor_refuses_before_reaching_the_gateway(monkeypatch):
    async def reached(*_args, **_kwargs):
        raise AssertionError("reached the gateway")

    monkeypatch.setattr(act_phase, "authorize_and_execute", reached)
    result = asyncio.run(
        act_phase.execute_live_action_request(
            {
                "action": {"action_type": "restart", "target": "web"},
                "action_payload": {"action_type": "restart", "target": "web"},
                "gate_context": {"decision": "autonomous", "severity": "SEV4"},
                "write_target": "https://k8s.one",
            },
            None,
            context=_context("https://k8s.two"),
        )
    )
    assert result["status"] == "REFUSED"
    assert result["rejection_code"] == "target_changed"
