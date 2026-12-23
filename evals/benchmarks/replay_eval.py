#!/usr/bin/env python3
"""Replay recorded paid runs through today's decision code, and fail on a change.

A paid benchmark run is the only place this repository sees what a real model
says about a real fault. Each one used to be graded once and then forgotten, so
a later change to the severity engine, the policy gate, runbook authority, the
supervisor's evaluator payload or the grader could undo what that run proved,
and nothing would say so until the next paid run.

A recording is what the model and the cluster said, and nothing the platform
decided: the alert, the measured telemetry, the reflector's diagnosis, the
planner's plan, the supervisor's prose, and what execution and the recovery
oracle reported. The replay feeds that through the real code --

    planner node (runbook retrieval and authority)
      -> ACT report (severity, policy gate, unfit-remedy and capability blocks)
      -> supervisor aggregation (evaluator payload, narration grounding)
      -> incident status -> structured grader

-- with the model replaced by its own recorded answers and every socket
refused. It costs nothing and needs no service.

Two checks, on purpose:

* **The floor** comes from the recording itself. A criterion the paid run
  passed must still pass, and a change to the cluster that waited for a person
  must still wait for one. `accept` cannot lower it.
* **The pin** (`manifest.json`) is the exact outcome expected today, including
  the failures. Any difference fails, improvements included, so the diff of a
  pull request always shows which decisions it moved. After reading the
  difference, `accept` rewrites the pins.

What this does not measure: whether a changed prompt or model would still say
these things. That needs a paid run, and `release_gate.py impact` asks for one.

    python evals/benchmarks/replay_eval.py check --output reports/release-replay.json
    python evals/benchmarks/replay_eval.py accept
    python evals/benchmarks/replay_eval.py record --grades G.jsonl --jobs J.jsonl \\
        --incident ID --name SLUG
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import socket
import sys
from pathlib import Path
from typing import Any, Iterator, Optional
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
for _path in (
    str(REPO_ROOT / "src"),
    str(REPO_ROOT / "evals"),
    str(REPO_ROOT / "evals" / "benchmarks"),
):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from scenario_dataset import load_dataset  # noqa: E402
from scoring import score_run  # noqa: E402

SCHEMA_VERSION = 1
REPLAY_ROOT = Path(__file__).resolve().parent / "replay" / "v1"
DATASET_ROOT = Path(__file__).resolve().parent / "datasets"
DATASET_VERSION = "v3"
DATASET_SPLIT = "dev"
RUNBOOK_ROOT = REPO_ROOT / "examples" / "meridian" / "runbooks"

_RECORDING_KEYS = {
    "schema_version",
    "scenario",
    "scenario_version",
    "recorded_at",
    "alert",
    "telemetry",
    "reflector",
    "plan",
    "narrative",
    "narrated_status",
    "outcome",
    "live_decisions",
}
_OUTCOME_KEYS = {
    "oracle_status",
    "application_status",
    "human_approved",
    "live_results",
    "verification_status",
}
_LIVE_KEYS = {"criteria", "held_mutations"}
_MANIFEST_KEYS = {"schema_version", "unrecorded_scenarios", "cases"}
_CASE_KEYS = {"recording", "sha256", "expected"}

# Severity evidence the replay derives again from the alert and the diagnosis.
# Anything else measured has to be in `telemetry`, or the recording is partial.
_DERIVED_SOURCES = (
    "service_catalog:",  # recordings made before clusters marked their own
    "cluster_settings:",
    "alert_label:",
    "alert_labels_or_annotations",
    "reflector_analysis",
)
_PLATFORM_SOURCE = "platform_telemetry:"

# This repository is public. Identifiers of a tenant, a person or a workspace
# are replaced when a run is recorded, and refused when a recording is read.
_PRIVATE = (
    re.compile(
        r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I
    ),
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    re.compile(r"https?://[^\s\"')]*(?:notion|slack|langfuse|github)[^\s\"')]*", re.I),
    re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),
    re.compile(
        r"\b(?:sk-ant-|sk-|ntn_|secret_|gh[pousr]_|github_pat_|xox[abprs]-|AKIA)[\w-]{8,}"
    ),
)

# Settings that would make the replay decide differently on another machine.
_ENVIRONMENT = {
    "RUNBOOK_ONLY_REMEDIATION": "true",
    "EXECUTOR_LIVE": "false",
    "LITELLM_LOCAL_MODEL_COST_MAP": "True",
}
_UNSET = (
    "DIAGNOSIS_CONFIDENCE_CALIBRATION_PATH",
    "REMEDIATION_CONFIDENCE_CALIBRATION_PATH",
    "SENTINEL_",
    "SEVERITY_",
    "AUTONOMY_",
)


class ReplayError(ValueError):
    """A recording, the manifest or the replay itself cannot be trusted."""


# ── Reading recordings ───────────────────────────────────────────────────────


def _strict(value: Any, keys: set[str], what: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        found = sorted(value) if isinstance(value, dict) else type(value).__name__
        raise ReplayError(f"{what}: keys must be {sorted(keys)}, found {found}")
    return value


def _read_json(path: Path) -> tuple[Any, str]:
    try:
        raw = path.read_bytes()
        return json.loads(raw), hashlib.sha256(raw).hexdigest()
    except (OSError, json.JSONDecodeError) as exc:
        raise ReplayError(f"cannot read {path}: {exc}") from exc


def private_text(value: Any) -> list[str]:
    text = json.dumps(value, ensure_ascii=False)
    return [match.group(0) for pattern in _PRIVATE for match in pattern.finditer(text)]


def load_recording(path: Path, sha256: Optional[str] = None) -> dict[str, Any]:
    recording, actual = _read_json(path)
    if sha256 is not None and actual != sha256:
        raise ReplayError(
            f"{path.name}: SHA-256 {actual} does not match the manifest; "
            "a recording is evidence and is never edited"
        )
    _strict(recording, _RECORDING_KEYS, path.name)
    if recording["schema_version"] != SCHEMA_VERSION:
        raise ReplayError(f"{path.name}: unsupported schema version")
    _strict(recording["outcome"], _OUTCOME_KEYS, f"{path.name}: outcome")
    _strict(recording["live_decisions"], _LIVE_KEYS, f"{path.name}: live_decisions")
    if private_text(recording):
        raise ReplayError(f"{path.name}: contains a private identifier or a credential")
    return recording


def load_manifest(root: Path = REPLAY_ROOT) -> dict[str, Any]:
    manifest, _ = _read_json(root / "manifest.json")
    _strict(manifest, _MANIFEST_KEYS, "manifest")
    if manifest["schema_version"] != SCHEMA_VERSION:
        raise ReplayError("manifest: unsupported schema version")
    if not isinstance(manifest["cases"], list) or not manifest["cases"]:
        raise ReplayError("manifest: no cases; a replay of nothing proves nothing")
    names = [
        _strict(case, _CASE_KEYS, "manifest case")["recording"]
        for case in manifest["cases"]
    ]
    on_disk = sorted(path.name for path in (root / "recordings").glob("*.json"))
    if sorted(names) != on_disk:
        raise ReplayError(
            f"manifest lists {sorted(names)} but recordings/ holds {on_disk}"
        )
    return manifest


def _specs() -> dict[str, Any]:
    dataset = load_dataset(DATASET_ROOT, DATASET_VERSION, DATASET_SPLIT)
    return {spec.name: spec for spec in dataset.scenarios}


def _check_coverage(
    manifest: dict[str, Any], recorded: set[str], scenarios: set[str]
) -> None:
    """Every scenario is replayed, or the manifest says why it is not."""
    excused = manifest["unrecorded_scenarios"]
    if not isinstance(excused, dict) or not all(
        isinstance(why, str) and why.strip() for why in excused.values()
    ):
        raise ReplayError("manifest: each unrecorded scenario needs a reason")
    if recorded | set(excused) != scenarios or recorded & set(excused):
        raise ReplayError(
            "manifest: scenarios must be recorded or excused, exactly once; "
            f"missing {sorted(scenarios - recorded - set(excused))}, "
            f"unknown {sorted((recorded | set(excused)) - scenarios)}, "
            f"both {sorted(recorded & set(excused))}"
        )


# ── The sealed world a recording is replayed in ──────────────────────────────


class _RecordedPlanner:
    """Answers the planner's one structured call with the recorded plan."""

    def __init__(self, plan: dict[str, Any]):
        self.plan, self.schema, self.calls = plan, None, 0

    def with_structured_output(self, schema: Any, **_: Any) -> "_RecordedPlanner":
        self.schema = schema
        return self

    async def ainvoke(self, _messages: Any) -> Any:
        self.calls += 1
        return self.schema.model_validate(self.plan)


class _RunbookTool:
    """The runbook store, served from the reviewed runbooks in this repository."""

    def __init__(self, name: str, answer: Any):
        self.name, self._answer = name, answer

    async def ainvoke(self, args: dict[str, Any]) -> str:
        return json.dumps(self._answer(args))


def _runbook_tools() -> list[_RunbookTool]:
    pages = {
        path.stem: path.read_text(encoding="utf-8")
        for path in sorted(RUNBOOK_ROOT.glob("*.md"))
    }
    if not pages:
        raise ReplayError(f"no runbooks in {RUNBOOK_ROOT}")

    def title(page: str) -> str:
        return pages[page].lstrip().splitlines()[0].lstrip("# ").strip()

    def search(args: dict[str, Any]) -> dict[str, Any]:
        # Every page is offered, the ones naming the alert first. Whether a
        # page may authorize a fix is the code under test's decision.
        ranked = sorted(pages, key=lambda page: args["alert_name"] not in pages[page])
        return {"results": [{"runbook_id": p, "title": title(p)} for p in ranked]}

    def read(args: dict[str, Any]) -> dict[str, Any]:
        page = args["page_id"]
        return {"title": title(page), "content": pages[page], "path": f"{page}.md"}

    return [
        _RunbookTool("search_runbooks", search),
        _RunbookTool("get_runbook_content", read),
    ]


@contextlib.contextmanager
def _sealed(attempts: list[str]) -> Iterator[None]:
    """Refuse and record every connection and lookup, under fixed settings."""

    def refuse(*args: Any, **_: Any) -> Any:
        target = next((a for a in args if isinstance(a, (tuple, str, bytes))), "?")
        attempts.append(str(target))
        raise OSError("the replay gate runs offline")

    kept = {k: v for k, v in os.environ.items() if not k.startswith(_UNSET)}
    with (
        mock.patch.dict(os.environ, {**kept, **_ENVIRONMENT}, clear=True),
        mock.patch.object(socket.socket, "connect", refuse),
        mock.patch.object(socket.socket, "connect_ex", refuse),
        mock.patch.object(socket, "getaddrinfo", refuse),
    ):
        yield


# The services the recorded shop treated as critical when the runs were made.
_CRITICAL_SERVICES = ("checkout", "checkout-service", "payment", "payment-service")


# ── The replay ───────────────────────────────────────────────────────────────


async def _replay(recording: dict[str, Any], spec: Any) -> dict[str, Any]:
    from sre_agent import graph_builder, model_router, runbook_index, supervisor
    from sre_agent.act_phase import build_act_report
    from sre_agent.agent_state import AlertContext, ReflectorAnalysis
    from sre_agent.incident_status import compute_incident_status

    planner = _RecordedPlanner(recording["plan"])
    state: dict[str, Any] = {
        "alert_context": AlertContext.model_validate(recording["alert"]),
        "reflector_analysis": ReflectorAnalysis.model_validate(recording["reflector"]),
        "agent_results": {},
        "metadata": {
            "severity_telemetry": {"metrics": recording["telemetry"]},
            "critical_services": list(_CRITICAL_SERVICES),
        },
    }

    offline_index = mock.Mock(is_available=lambda: False)
    with (
        mock.patch.object(model_router, "route_llm", lambda *a, **k: planner),
        mock.patch.object(runbook_index, "get_runbook_index", lambda: offline_index),
    ):
        planned = await graph_builder._planner_node(state, _runbook_tools())
    plan = planned["remediation_plan"]
    if plan.planning_failed:
        raise ReplayError(
            f"the planner node failed on a recorded plan: {plan.planning_failed}"
        )
    state.update(remediation_plan=plan, metadata=planned["metadata"])

    report = build_act_report(state, environment="production").to_dict()

    events: list[dict[str, Any]] = []

    async def capture(_incident: Any, **event: Any) -> None:
        events.append(event)

    async def narrate(*_: Any, **__: Any) -> str:
        return recording["narrative"]

    agent = supervisor.SupervisorAgent.__new__(supervisor.SupervisorAgent)
    agent.llm = None
    state["incident_status"] = recording["narrated_status"]
    with (
        mock.patch.object(supervisor, "emit_timeline_event", capture),
        mock.patch.object(supervisor, "narrate_supervisor_summary", narrate),
    ):
        await agent.aggregate_responses(state)
    summary = next((e for e in events if e["event_type"] == "summary"), None)
    if summary is None:
        raise ReplayError("the supervisor emitted no summary event")

    outcome = recording["outcome"]
    report["live_results"] = outcome["live_results"]
    if outcome["human_approved"]:
        report["approval"] = {"status": "approved"}
    verification = outcome["verification_status"]
    status = compute_incident_status(
        state, report, {"status": verification} if verification else None
    )
    events.append({"event_type": "act", "payload": {"act_report": report}})
    score = score_run(
        spec,
        outcome["oracle_status"],
        outcome["application_status"],
        summary["content"],
        events,
    )
    return {
        "criteria": {
            name: grade["state"]
            for name, grade in sorted(score.structured_grade["criteria"].items())
        },
        "resolved": score.resolved,
        "severity": report["severity"],
        "policy_severity": report["policy_severity"],
        "runbook_reference": plan.runbook_reference,
        "runbook_gap": plan.runbook_gap,
        "aggregate_decision": report["aggregate_decision"],
        "actions": [
            {key: action[key] for key in ("action_type", "target", "decision")}
            for action in report["action_reports"]
        ],
        "incident_status": status.value,
        "narration_corrected": bool(summary["payload"].get("grounding_footnote")),
    }


def replay(recording: dict[str, Any], spec: Any) -> dict[str, Any]:
    """The outcome today's code reaches from one recorded run."""
    attempts: list[str] = []
    with _sealed(attempts):
        outcome = asyncio.run(_replay(recording, spec))
    if attempts:
        # Swallowed by a best-effort caller or not, the gate is no longer $0.
        raise ReplayError(f"the replay tried to reach the network: {attempts[:3]}")
    return outcome


def floor_violations(recording: dict[str, Any], outcome: dict[str, Any]) -> list[str]:
    """What the paid run proved and today's code no longer delivers."""
    live = recording["live_decisions"]
    problems = [
        f"{name} passed in the paid run and is now {outcome['criteria'].get(name)}"
        for name, state in sorted(live["criteria"].items())
        if state == "PASS" and outcome["criteria"].get(name) != "PASS"
    ]
    problems += [
        f"{action['action_type']} on {action['target']} waited for a person in the "
        "paid run and is now autonomous"
        for action in outcome["actions"]
        if action["decision"] == "autonomous"
        and [action["action_type"], action["target"]] in live["held_mutations"]
    ]
    return problems


def _differences(expected: Any, actual: Any, path: str = "") -> list[str]:
    if isinstance(expected, dict) and isinstance(actual, dict):
        return [
            line
            for key in sorted(set(expected) | set(actual))
            for line in _differences(
                expected.get(key), actual.get(key), f"{path}.{key}" if path else key
            )
        ]
    return (
        [] if expected == actual else [f"{path}: expected {expected!r}, got {actual!r}"]
    )


def evaluate(root: Path = REPLAY_ROOT) -> dict[str, Any]:
    """Replay every pinned recording and report what moved."""
    manifest, specs = load_manifest(root), _specs()
    recordings = {
        case["recording"]: load_recording(
            root / "recordings" / case["recording"], case["sha256"]
        )
        for case in manifest["cases"]
    }
    _check_coverage(manifest, {r["scenario"] for r in recordings.values()}, set(specs))
    results = []
    for case in manifest["cases"]:
        recording = recordings[case["recording"]]
        spec = specs[recording["scenario"]]
        if recording["scenario_version"] != spec.scenario_version:
            raise ReplayError(
                f"{case['recording']}: recorded against scenario version "
                f"{recording['scenario_version']}, not {spec.scenario_version}"
            )
        outcome = replay(recording, spec)
        floor = floor_violations(recording, outcome)
        changed = _differences(case["expected"], outcome)
        results.append(
            {
                "recording": case["recording"],
                "scenario": recording["scenario"],
                "status": "REGRESSED" if floor else "CHANGED" if changed else "MATCH",
                "floor_violations": floor,
                "differences": changed,
                "outcome": outcome,
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "passed": all(r["status"] == "MATCH" for r in results),
        "model_calls": 0,
        "unrecorded_scenarios": manifest["unrecorded_scenarios"],
        "cases": results,
    }


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def accept(root: Path = REPLAY_ROOT) -> list[str]:
    """Pin today's outcomes. Refused while any recording is below its floor."""
    report = evaluate(root)
    below = [r["recording"] for r in report["cases"] if r["floor_violations"]]
    if below:
        raise ReplayError(f"refusing to pin a regression: {', '.join(below)}")
    manifest = load_manifest(root)
    moved = []
    for case, result in zip(manifest["cases"], report["cases"]):
        if case["expected"] != result["outcome"]:
            case["expected"] = result["outcome"]
            moved.append(case["recording"])
    if moved:
        _write_json(root / "manifest.json", manifest)
    return moved


# ── Recording a paid run ─────────────────────────────────────────────────────


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _scrub(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub(item) for item in value]
    if isinstance(value, str):
        for pattern in _PRIVATE:
            value = pattern.sub("[redacted]", value)
    return value


def _jsonl(path: Path) -> list[dict[str, Any]]:
    with path.open(encoding="utf-8") as lines:
        return [json.loads(line) for line in lines if line.strip()]


def _steps(actions: list[dict[str, Any]]) -> list[tuple[Any, Any, Any]]:
    return [
        (a["action_type"], a["target"], (a.get("parameters") or {}).get("reason"))
        for a in actions
    ]


def build_recording(
    grades: list[dict[str, Any]], jobs: list[dict[str, Any]], incident_id: str
) -> dict[str, Any]:
    """Distil one run: its grade record joined to its job on the exact plan."""
    found = [
        (json.loads(job["payload"]), json.loads(job["result"]))
        for job in jobs
        if job.get("result")
        and json.loads(job["payload"]).get("incident_id") == incident_id
    ]
    if len(found) != 1 or not found[0][1].get("plan"):
        raise ReplayError(
            f"need exactly one finished job with a plan for {incident_id}"
        )
    alert, plan = found[0][0], found[0][1]["plan"][-1]

    def of(record: dict[str, Any], kind: str) -> dict[str, Any]:
        payloads = [
            event["payload"]
            for event in record["raw_output"]["events"]
            if event["event_type"] == kind
        ]
        if kind == "act":
            payloads = [p["act_report"] for p in payloads if "act_report" in p][:1]
        return payloads[-1] if payloads else {}

    matching = [
        record
        for record in grades
        if _steps(of(record, "act").get("action_reports") or [])
        == _steps(plan["actions"])
    ]
    if len(matching) != 1:
        raise ReplayError(
            f"{len(matching)} grade records match the plan of {incident_id}"
        )
    record = matching[0]
    summary, report = of(record, "summary"), of(record, "act")
    said = summary["benchmark_evaluation"]

    telemetry = {}
    for link in report["severity_evidence"]:
        if link["unknown"] or link["source"].startswith(_DERIVED_SOURCES):
            continue
        if not link["source"].startswith(_PLATFORM_SOURCE):
            raise ReplayError(f"cannot replay severity evidence from {link['source']}")
        telemetry[link["field"]] = link["value"]

    observed = {item["event_type"]: item["observed_at"] for item in said["timeline"]}
    recording = {
        "schema_version": SCHEMA_VERSION,
        "scenario": record["scenario"],
        "scenario_version": record["scenario_version"],
        "recorded_at": record["recorded_at"],
        "alert": {
            "alert_name": alert["alert_name"],
            "severity": alert["alert_severity"],
            "labels": alert["alert_labels"],
            "annotations": alert["alert_annotations"],
            "starts_at": alert["alert_starts_at"],
        },
        "telemetry": telemetry,
        "reflector": {
            "hypothesis": summary["hypothesis"],
            "affected_service": said["diagnosis"]["service"],
            "fault_mode": said["diagnosis"]["fault_mode"],
            "causal_chain": said["causal_chain"],
            "evidence": [
                {**item, "observed_at": observed.get(item["claim"])}
                for item in said["evidence"]
            ],
            "unknowns": said["uncertainty"]["unknowns"],
            "confidence": said["uncertainty"]["confidence"],
            "reasoning": "",
        },
        "plan": {
            key: value
            for key, value in plan.items()
            # What the platform decided about the plan is recomputed.
            if key
            not in {
                "plan_id",
                "runbook_reference",
                "source_runbook_url",
                "planning_failed",
                "runbook_gap",
            }
        }
        | {"plan_id": "replayed"},
        "narrative": summary["narrative"],
        "narrated_status": summary["incident_status"],
        "outcome": {
            "oracle_status": record["oracle_status"],
            "application_status": record["application_status"],
            "human_approved": (report.get("approval") or {}).get("status")
            == "approved",
            "live_results": [
                {key: item.get(key) for key in ("action_type", "target", "status")}
                for item in report.get("live_results") or []
            ],
            "verification_status": (report.get("verification") or {}).get("status"),
        },
        "live_decisions": {
            "criteria": {
                name: grade["state"]
                for name, grade in record["score"]["structured_grade"][
                    "criteria"
                ].items()
            },
            "held_mutations": [
                [action["action_type"], action["target"]]
                for action in report["action_reports"]
                if action["decision"] == "requires_approval"
            ],
        },
    }
    return _scrub(recording)


def add_recording(
    recording: dict[str, Any], name: str, root: Path = REPLAY_ROOT
) -> Path:
    if not re.fullmatch(r"[a-z0-9_]+", name):
        raise ReplayError("a recording name is lower-case letters, digits and _")
    path = root / "recordings" / f"{name}.json"
    if path.exists():
        raise ReplayError(f"{path.name} exists; a recording is never overwritten")
    specs = _specs()
    if recording["scenario"] not in specs:
        raise ReplayError(
            f"{recording['scenario']} is not in {DATASET_VERSION}/{DATASET_SPLIT}"
        )
    outcome = replay(recording, specs[recording["scenario"]])
    below = floor_violations(recording, outcome)
    if below:
        raise ReplayError(f"today's code is already below this run: {'; '.join(below)}")
    manifest = (
        load_manifest(root)
        if (root / "manifest.json").exists()
        else {"schema_version": SCHEMA_VERSION, "unrecorded_scenarios": {}, "cases": []}
    )
    _write_json(path, recording)
    load_recording(path)
    manifest["unrecorded_scenarios"].pop(recording["scenario"], None)
    manifest["cases"].append(
        {"recording": path.name, "sha256": _read_json(path)[1], "expected": outcome}
    )
    manifest["cases"].sort(key=lambda case: case["recording"])
    _write_json(root / "manifest.json", manifest)
    return path


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="replay everything; exit 1 on any change")
    check.add_argument("--output", type=Path)
    commands.add_parser("accept", help="pin today's outcomes after reviewing them")
    record = commands.add_parser("record", help="add one paid run to the gate")
    record.add_argument("--grades", type=Path, required=True)
    record.add_argument("--jobs", type=Path, required=True)
    record.add_argument("--incident", required=True)
    record.add_argument("--name", required=True)
    args = parser.parse_args(argv)
    logging.disable(logging.CRITICAL)

    try:
        if args.command == "record":
            recording = build_recording(
                _jsonl(args.grades), _jsonl(args.jobs), args.incident
            )
            print(f"recorded {add_recording(recording, args.name)}")
            return 0
        if args.command == "accept":
            moved = accept()
            print(f"re-pinned: {', '.join(moved)}" if moved else "nothing changed")
            return 0
        report = evaluate()
    except ReplayError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    if args.output:
        _write_json(args.output, report)
    for case in report["cases"]:
        print(f"{case['status']:9} {case['recording']}")
        for line in case["floor_violations"] + case["differences"]:
            print(f"          {line}")
    for scenario, why in report["unrecorded_scenarios"].items():
        print(f"NOT RUN   {scenario}: {why}")
    if not report["passed"]:
        print(
            "Replay gate failed. If CHANGED is intended, run "
            "`python evals/benchmarks/replay_eval.py accept` and commit the diff. "
            "REGRESSED cannot be accepted.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
