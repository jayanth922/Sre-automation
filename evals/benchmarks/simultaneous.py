"""Break several services at the same moment and check the problems stay apart.

A quiet trial cannot show whether two investigations running side by side
borrow each other's evidence or fix each other's service. Here every fault goes
in together, all the alerts fire together, and each incident is graded by the
same oracle and grader as when it runs alone. `check` then looks at what only
overlap can break.

These are `sre_bench`'s own trials, held in step at three points: nobody
injects until every baseline has read healthy, nobody's alert fires until every
fault shows, and nobody cleans up until every incident is graded. If one trial
drops out before the alerts fire, all of them stop there and nothing is spent.

The scenarios must alert on different services, because the platform folds a
second alert on one service into the first incident on purpose, and must have
different root causes. In dataset v3 that leaves two at a time: the others share
checkout or are felt there.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from datetime import datetime, timezone
from typing import Any, Optional

import httpx

DEFAULT = "checkout_bad_config_deploy,inventory_slow_queries"


def chosen(bench) -> list:
    """The scenarios to run at once, or none when `ACCEPT_TOGETHER` is empty."""
    names = [n.strip() for n in os.getenv("ACCEPT_TOGETHER", DEFAULT).split(",") if n.strip()]
    if not names:
        return []
    known = {s.name: s for s in bench.DATASET.scenarios if not s.blocked_reason}
    if missing := [n for n in names if n not in known]:
        raise SystemExit(f"cannot run together, not in this dataset: {', '.join(missing)}")
    specs = [known[n] for n in names]
    for what, services in (
        ("alert on", [s.alert["service"] for s in specs]),
        ("break", [s.ground_truth_service for s in specs]),
    ):
        if len(specs) < 2 or len(set(services)) != len(specs):
            raise SystemExit(f"scenarios run together must each {what} a different service: {names}")
    return specs


class _InStep:
    """One trial's hold on the others, standing in for its fault adapter."""

    def __init__(self, group: "_Group"):
        self.group, self.fired = group, False

    async def inject(self, client, spec):
        await self.group.together.wait()
        # One at a time: each injection first checks that no rollout is in flight.
        async with self.group.one_at_a_time:
            return await self.group.router.inject(client, spec)

    async def cleanup(self, client, leases):
        # Restoring replicas would undo a neighbour's fix that is still being graded.
        await self.finished()
        async with self.group.one_at_a_time:
            return await self.group.router.cleanup(client, leases)

    async def finished(self) -> None:
        """This trial is graded or has failed. Wait until they all are."""
        if not self.fired:
            await self.group.together.abort()
        self.group.done.add(self)
        if len(self.group.done) == self.group.size:
            self.group.all_done.set()
        await self.group.all_done.wait()


class _Group:
    def __init__(self, size: int, router: Any):
        self.size, self.router = size, router
        self.together = asyncio.Barrier(size)
        self.one_at_a_time = asyncio.Lock()
        self.done: set[_InStep] = set()
        self.all_done = asyncio.Event()


@contextlib.contextmanager
def _replaced(module, **values):
    before = {name: getattr(module, name) for name in values}
    for name, value in values.items():
        setattr(module, name, value)
    try:
        yield
    finally:
        for name, value in before.items():
            setattr(module, name, value)


def _apart(path):
    """A file of its own, so these grades never stand in for a solo trial's."""
    return path.with_name(f"{path.stem}-together{path.suffix}")


async def run(bench, specs: list) -> list[dict[str, Any]]:
    """Run every scenario at once; return what each trial did."""
    if bench.FAULT_MODE != "automatic":
        raise SystemExit("faults can only be injected together in automatic mode")
    print(f"\n── together: {', '.join(s.name for s in specs)}", flush=True)
    group = _Group(len(specs), bench._fault_router())
    steps = {s.name: _InStep(group) for s in specs}
    metas: dict[str, dict[str, Any]] = {s.name: {} for s in specs}
    events: dict[str, list] = {}
    fire, record, settle = bench._fire_alert, bench._record_grade, bench._settle_trial

    async def fire_together(client, spec, started_at, creds):
        await group.together.wait()
        steps[spec.name].fired = True
        return await fire(client, spec, started_at, creds)

    def record_and_keep(spec, result, summary_text, trial_events, *rest):
        events[spec.name] = trial_events
        return record(spec, result, summary_text, trial_events, *rest)

    async def settle_together(client, jwt, creds, meta, *, known_before, **rest):
        # Every incident here stays open until no alert is left to reopen it.
        own = {str(m["incident_id"]) for m in metas.values() if m.get("incident_id")}
        await settle(client, jwt, creds, meta, known_before=set(known_before) | own, **rest)

    async def already_settled(*_):
        return None

    async def trial(client, jwt, oracle, creds, spec) -> dict[str, Any]:
        score, line = None, "FAILED"
        try:
            score, line, *_ = await bench._run_trial(
                client, jwt, oracle, steps[spec.name], spec, creds, metas[spec.name]
            )
        except Exception as exc:
            line = f"FAILED ({type(exc).__name__}: {exc})"
        finally:
            await steps[spec.name].finished()
        meta = metas[spec.name]
        print(f"── {spec.name} (together)  {line}")
        for note in meta.get("notes", ()):
            print(f"   {note}")
        return _facts(spec, meta.get("incident_id"), score, line, events.get(spec.name) or [])

    async with httpx.AsyncClient(timeout=30) as client:
        creds = await bench.resolve_credentials(client)
        jwt = bench._Token(client, creds)
        oracle = bench.PrometheusOracleClient(bench.PROMETHEUS_URL, bearer_token=bench.PROMETHEUS_TOKEN)
        notes: list[str] = []
        await bench._settle_open_incidents(client, jwt, creds, notes)
        for note in notes:
            print(f"   {note}")
        started_at, known = datetime.now(timezone.utc), await bench._incident_ids(client, jwt, creds)
        with _replaced(
            bench,
            _fire_alert=fire_together,
            _record_grade=record_and_keep,
            _settle_trial=settle_together,
            _settle_open_incidents=already_settled,
            GRADER_RESULTS_PATH=_apart(bench.GRADER_RESULTS_PATH),
            ORACLE_RESULTS_PATH=_apart(bench.ORACLE_RESULTS_PATH),
        ):
            try:
                return list(await asyncio.gather(*(trial(client, jwt, oracle, creds, s) for s in specs)))
            finally:
                # Alerts these faults raise late must not go on spending.
                for note in await bench._quiesce_campaign(
                    client, jwt, creds, started_at=started_at, known_before=known
                ):
                    print(f"   {note}")


def _last(events: list, kind: str) -> dict[str, Any]:
    found = [e.get("payload") for e in events if e.get("event_type") == kind]
    return next((p for p in reversed(found) if isinstance(p, dict)), {})


def _facts(spec, incident_id, score, line: str, events: list) -> dict[str, Any]:
    """What `check` needs from one trial, small enough to keep in the report."""
    grade = getattr(score, "structured_grade", None) or {}
    evaluation = _last(events, "summary").get("benchmark_evaluation") or {}
    # From the first thing recorded to the summary: afterwards it is only waiting.
    until = next((i for i, e in enumerate(events) if e.get("event_type") == "summary"), None)
    times = sorted(e["created_at"] for e in events[: until + 1] if e.get("created_at")) if until is not None else []
    return {
        "scenario": spec.name,
        "service": spec.ground_truth_service,
        "may_change": sorted(
            {spec.ground_truth_service, *(t for ts in spec.expected_action_targets.values() for t in ts)}
        ),
        "incident_id": incident_id,
        "outcome": line,
        "investigated": [times[0], times[-1]] if times else None,
        "diagnosed": (evaluation.get("diagnosis") or {}).get("service"),
        "criteria": {k: v["state"] for k, v in grade.get("criteria", {}).items()},
        "evidence": [
            {k: item.get(k) for k in ("reference", "claim", "check")}
            for item in _last(events, "hypotheses").get("evidence") or ()
        ],
    }


def _workload(target: Any) -> str:
    return str(target or "").strip().lower().split("/")[-1]


def _at(value: str) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def check(trials: list[dict[str, Any]], writes: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Whether problems that overlapped were kept apart.

    The evidence rule is deliberately blunt: a diagnosis that rests on a reading
    naming only the other broken service has mixed the two up, or has to be read
    by a person to see why not.
    """
    bad: list[str] = []
    missing: list[str] = []
    ids = [t["incident_id"] for t in trials]
    missing += [f"{t['scenario']} opened no incident: {t['outcome']}" for t in trials if not t["incident_id"]]
    if len(set(filter(None, ids))) < len([i for i in ids if i]):
        bad.append("two problems shared one incident")
    missing += [f"{t['scenario']} was not graded" for t in trials if t["incident_id"] and not t["criteria"]]

    spans = [t["investigated"] for t in trials]
    shared: Optional[float] = None
    if all(spans):
        shared = (min(_at(s[1]) for s in spans) - max(_at(s[0]) for s in spans)).total_seconds()
    if shared is None or shared <= 0:
        missing.append("the investigations did not overlap, so nothing was tested")

    changed: dict[str, set[str]] = {}
    for trial in trials:
        others = {t["service"] for t in trials if t is not trial}
        name = trial["scenario"]
        if trial["diagnosed"] in others:
            bad.append(f"{name} blamed {trial['diagnosed']}, which is the other problem")
        for item in trial["evidence"]:
            cited = str(item.get("reference") or "").lower()
            stray = sorted(o for o in others if o in cited)
            if stray and trial["service"] not in cited:
                bad.append(f"{name} rests on a reading of {', '.join(stray)}: {cited[:120]}")
        for write in writes:
            if not trial["incident_id"] or write["incident_id"] != trial["incident_id"]:
                continue
            target = _workload(write["target"])
            changed.setdefault(target, set()).add(name)
            if target in others - set(trial["may_change"]):
                bad.append(f"{name} changed {target}, which is the other problem's")
    bad += [
        f"{target} was changed for {' and '.join(sorted(names))}"
        for target, names in changed.items()
        if len(names) > 1
    ]
    cited = [i for t in trials for i in t["evidence"]]
    unfound = sum(i.get("check") == "unmatched" for i in cited)
    return {
        "bad": bad,
        "missing": missing,
        "seen": [
            f"{len(trials)} problems at once, investigated side by side for {max(shared or 0, 0):.0f}s",
            f"{len(cited)} sources cited, {unfound} not found in the record",
            f"changed: {', '.join(sorted(changed)) or 'nothing'}",
        ],
    }

