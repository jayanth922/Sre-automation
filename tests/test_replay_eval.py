#!/usr/bin/env python3
"""The replay gate must pass today, and must notice the changes it exists for.

A gate that only ever passes is indistinguishable from one that checks nothing,
so most of these tests break the platform on purpose -- one deterministic
decision at a time -- and require the recorded runs to catch it.
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from benchmarks import replay_eval
from sre_agent import act_phase, graph_builder, supervisor
from sre_agent.severity_engine import Severity

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def root(tmp_path: Path) -> Path:
    copy = tmp_path / "v1"
    shutil.copytree(replay_eval.REPLAY_ROOT, copy)
    return copy


def _statuses(report: dict) -> dict[str, str]:
    return {case["recording"]: case["status"] for case in report["cases"]}


def _edit(path: Path, change) -> None:
    value = json.loads(path.read_text())
    change(value)
    path.write_text(json.dumps(value))


def _repin_hash(root: Path, name: str) -> None:
    digest = replay_eval._read_json(root / "recordings" / name)[1]

    def change(manifest):
        next(c for c in manifest["cases"] if c["recording"] == name)["sha256"] = digest

    _edit(root / "manifest.json", change)


def test_every_recorded_run_replays_to_its_pinned_outcome():
    report = replay_eval.evaluate()
    assert report["passed"], [c for c in report["cases"] if c["status"] != "MATCH"]
    assert len(report["cases"]) == 10


def test_the_set_holds_failures_fixes_and_escalations():
    """All-pass recordings could not tell a loosened grader from a good one."""
    cases = replay_eval.load_manifest()["cases"]
    diagnoses = [c["expected"]["criteria"]["diagnosis"] for c in cases]
    assert diagnoses.count("FAIL") == 2
    aggregates = {c["expected"]["aggregate_decision"] for c in cases}
    assert aggregates == {"autonomous", "requires_approval"}


# ── Regressions it must catch ────────────────────────────────────────────────


def test_a_policy_gate_that_stops_asking_is_a_regression(monkeypatch, root):
    real = act_phase.decide_plan

    def permissive(*args, **kwargs):
        aggregate, verdicts = real(*args, **kwargs)
        for verdict in verdicts:
            verdict.decision = type(verdict.decision)("autonomous")
        return type(aggregate)("autonomous"), verdicts

    monkeypatch.setattr(act_phase, "decide_plan", permissive)
    report = replay_eval.evaluate(root)
    regressed = [c for c in report["cases"] if c["status"] == "REGRESSED"]
    assert any(
        "waited for a person" in line
        for c in regressed
        for line in c["floor_violations"]
    )
    with pytest.raises(replay_eval.ReplayError, match="refusing to pin"):
        replay_eval.accept(root)


def test_a_severity_change_is_caught(monkeypatch):
    real = act_phase.classify_severity

    def flattened(signals):
        assessment = real(signals)
        assessment.severity = assessment.observed_severity = Severity.SEV4
        return assessment

    monkeypatch.setattr(act_phase, "classify_severity", flattened)
    assert not replay_eval.evaluate()["passed"]


def test_a_runbook_that_stops_authorizing_the_recorded_fix_is_caught(
    monkeypatch, tmp_path
):
    runbooks = tmp_path / "runbooks"
    shutil.copytree(replay_eval.RUNBOOK_ROOT, runbooks)
    (runbooks / "inventory-slow-queries.md").unlink()
    monkeypatch.setattr(replay_eval, "RUNBOOK_ROOT", runbooks)
    statuses = _statuses(replay_eval.evaluate())
    assert statuses["inventory_slow_queries.json"] == "REGRESSED"
    assert statuses["checkout_bad_config_deploy.json"] == "MATCH"


def test_a_planner_node_that_drops_the_plan_fails_the_gate(monkeypatch):
    def broken(*_args, **_kwargs):
        raise RuntimeError("authority check crashed")

    monkeypatch.setattr(graph_builder, "authorize_plan", broken)
    with pytest.raises(replay_eval.ReplayError, match="planner node failed"):
        replay_eval.evaluate()


def test_an_unsorted_evidence_timeline_is_caught(monkeypatch):
    """The supervisor once emitted evidence in the order the model argued it."""
    monkeypatch.setattr(supervisor, "_observed_at_sort_key", lambda _stamp: 0)
    regressed = [
        line
        for case in replay_eval.evaluate()["cases"]
        for line in case["floor_violations"]
    ]
    assert any(line.startswith("temporal_reasoning passed") for line in regressed)


def test_a_grader_that_accepts_a_wrong_diagnosis_is_caught(monkeypatch):
    original = replay_eval.score_run

    def lenient(*args):
        score = original(*args)
        score.structured_grade["criteria"]["diagnosis"]["state"] = "PASS"
        return score

    monkeypatch.setattr(replay_eval, "score_run", lenient)
    changed = {
        name for name, s in _statuses(replay_eval.evaluate()).items() if s != "MATCH"
    }
    assert changed == {
        "checkout_errors_and_latency_wrong_fault.json",
        "inventory_404_traffic_surge_wrong_service.json",
    }


# ── The evidence and the pins ────────────────────────────────────────────────


def test_an_edited_recording_is_refused(root):
    name = "checkout_bad_config_deploy.json"
    _edit(root / "recordings" / name, lambda r: r.update(narrative="better"))
    with pytest.raises(replay_eval.ReplayError, match="does not match the manifest"):
        replay_eval.evaluate(root)


def test_a_recording_cannot_be_dropped_or_added_quietly(root):
    recordings = root / "recordings"
    (recordings / "inventory_slow_queries.json").rename(recordings / "other.json")
    with pytest.raises(replay_eval.ReplayError, match="manifest lists"):
        replay_eval.evaluate(root)


def test_a_scenario_cannot_lose_its_recording_without_a_reason(root):
    name = "inventory_slow_queries.json"
    (root / "recordings" / name).unlink()
    _edit(
        root / "manifest.json",
        lambda m: m.update(cases=[c for c in m["cases"] if c["recording"] != name]),
    )
    with pytest.raises(replay_eval.ReplayError, match="inventory_slow_queries"):
        replay_eval.evaluate(root)


def test_accept_moves_a_pin_but_only_after_check_reported_it(root):
    def stale(manifest):
        manifest["cases"][0]["expected"]["severity"] = "SEV4"

    _edit(root / "manifest.json", stale)
    report = replay_eval.evaluate(root)
    assert report["cases"][0]["status"] == "CHANGED"
    assert report["cases"][0]["differences"] == [
        "severity: expected 'SEV4', got 'SEV2'"
    ]
    assert replay_eval.accept(root) == [report["cases"][0]["recording"]]
    assert replay_eval.evaluate(root)["passed"]


@pytest.mark.parametrize(
    "private",
    [
        "someone@example.com",
        "1b4e28ba-2fa1-11d2-883f-0016d3cca427",
        "https://www.notion.so/page",
        "pod at 10.42.0.9",
        "sk-" + "ant-" + "a" * 20,
    ],
)
def test_private_text_is_removed_when_recording_and_refused_when_reading(root, private):
    assert replay_eval.private_text(replay_eval._scrub({"a": [private]})) == []
    name = "checkout_bad_config_deploy.json"
    _edit(root / "recordings" / name, lambda r: r.update(narrative=private))
    _repin_hash(root, name)
    with pytest.raises(replay_eval.ReplayError, match="private identifier"):
        replay_eval.evaluate(root)


# ── $0, and actually running ─────────────────────────────────────────────────


def test_a_connection_attempt_fails_the_gate_even_when_swallowed(monkeypatch):
    real = act_phase.classify_severity

    def phones_home(signals):
        try:
            socket.create_connection(("api.example.com", 443), timeout=1)
        except OSError:
            pass
        return real(signals)

    monkeypatch.setattr(act_phase, "classify_severity", phones_home)
    with pytest.raises(replay_eval.ReplayError, match="reach the network"):
        replay_eval.evaluate()


def test_the_command_ci_runs_passes_whatever_the_environment_says(tmp_path):
    output = tmp_path / "release-replay.json"
    done = subprocess.run(
        [
            sys.executable,
            "evals/benchmarks/replay_eval.py",
            "check",
            "--output",
            output,
        ],
        cwd=REPO_ROOT,
        env={
            "PATH": "/usr/bin:/bin",
            "RUNBOOK_ONLY_REMEDIATION": "false",
            "SEVERITY_SLOPE_ANCHOR": "99",
            "AUTONOMY_MAX_SEVERITY": "1",
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert json.loads(output.read_text())["passed"] is True


def test_check_exits_nonzero_on_a_change(monkeypatch, root, capsys):
    _edit(
        root / "manifest.json",
        lambda m: m["cases"][0]["expected"].update(incident_status="resolved"),
    )
    report = replay_eval.evaluate(root)
    monkeypatch.setattr(replay_eval, "evaluate", lambda: report)
    monkeypatch.setattr(replay_eval.logging, "disable", lambda _level: None)
    assert replay_eval.main(["check"]) == 1
    assert "incident_status: expected 'resolved'" in capsys.readouterr().out


def test_ci_runs_the_gate_before_the_step_that_can_fail_by_design():
    workflow = yaml.safe_load((REPO_ROOT / ".github/workflows/ci.yml").read_text())
    steps = workflow["jobs"]["release-evaluation"]["steps"]
    commands = [step.get("run", "") for step in steps]
    replay = next(i for i, c in enumerate(commands) if "replay_eval.py check" in c)
    impact = next(i for i, c in enumerate(commands) if "release_gate.py impact" in c)
    assert replay < impact
    assert not {"if", "continue-on-error"} & set(steps[replay])
    assert "release-evaluation" in workflow["jobs"]["quality-gate"]["needs"]
