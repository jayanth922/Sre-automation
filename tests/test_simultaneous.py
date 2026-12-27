"""Two problems at once: held in step, graded apart, and checked for mixing."""

import asyncio
import copy
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals" / "benchmarks"))

import simultaneous  # noqa: E402
import sre_bench  # noqa: E402
from scenario_dataset import load_dataset  # noqa: E402

CHECKOUT, INVENTORY = "checkout_bad_config_deploy", "inventory_slow_queries"
T0 = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)


def _events(service, start, end, reference):
    at = [(T0 + timedelta(seconds=s)).isoformat() for s in (start, end, 9999)]
    return [
        {"event_type": "alert", "created_at": at[0], "payload": {}},
        {
            "event_type": "hypotheses",
            "created_at": at[0],
            "payload": {"evidence": [{"reference": reference, "claim": "c", "check": "matched"}]},
        },
        {
            "event_type": "summary",
            "created_at": at[1],
            "payload": {"benchmark_evaluation": {"diagnosis": {"service": service, "fault_mode": "x"}}},
        },
        {"event_type": "status", "created_at": at[2], "payload": {}},
    ]


class Platform:
    """Everything `_run_trial` reaches over the network, with a log of the order."""

    def __init__(self):
        self.log, self.baseline, self.shows, self.running = [], {}, {}, 0

    def note(self, what, name):
        self.log.append((what, name))

    def when(self, what):
        return [i for i, (w, _) in enumerate(self.log) if w == what]

    async def inject(self, client, spec):
        self.running += 1
        assert self.running == 1, "two injections at once"
        await asyncio.sleep(0.01)
        self.running -= 1
        self.note("inject", spec.name)
        return (SimpleNamespace(name=spec.name, injected_at=datetime.now(timezone.utc)),)

    async def cleanup(self, client, leases):
        self.note("cleanup", leases[0].name)
        return []


@pytest.fixture
def platform(monkeypatch, tmp_path):
    p, b = Platform(), sre_bench
    dataset = load_dataset(b.DATASET_ROOT, "v3", "dev")
    services = {s.ground_truth_service: s.name for s in dataset.scenarios if s.name in (CHECKOUT, INVENTORY)}

    def name_of(tracker):
        return next(n for n, s in p.specs.items() if s.recovery_probe is tracker.probe)

    async def observe(client, oracle, tracker, *, baseline=False):
        if baseline:
            name = name_of(tracker)
            p.note("baseline", name)
            tracker.establish_baseline(p.baseline.get(name, 0.0))

    async def visible(client, oracle, tracker, spec, started_at, **_):
        await asyncio.sleep(0.01)
        if not p.shows.get(spec.name, True):
            raise RuntimeError("the fault never showed")
        p.note("visible", spec.name)
        return started_at

    async def fire(client, spec, started_at, creds):
        p.note("fire", spec.name)

    async def opened(client, jwt, known, creds, spec):
        return {"id": f"incident-{spec.name}"}

    async def recovered(client, jwt, incident, oracle, tracker, creds):
        # The second problem takes longer, so the first has to wait to clean up.
        await asyncio.sleep(0.05 if INVENTORY in incident["id"] else 0)
        return {"status": "resolved", "severity": "SEV2"}, 0

    async def evidence(client, jwt, incident_id, creds):
        name = incident_id.removeprefix("incident-")
        p.note("graded", name)
        service = p.specs[name].ground_truth_service
        return {"complete": True}, {"summary": "s", "events": _events(service, 0, 60, f"{service} logs")}

    async def settle(client, jwt, creds, meta, *, started_at, known_before):
        p.note("settle", frozenset(known_before))

    async def release(client, jwt, incident_id, creds, notes):
        p.note("release", incident_id)

    async def nothing(*_, **__):
        return []

    async def hold(*_):
        return 0.0, "alert hold: 0s"

    async def ids(*_):
        return {"old"}

    async def creds(_client):
        return SimpleNamespace(base_url="http://bench.invalid", cluster_id="c")

    for name, value in {
        "DATASET": dataset,
        "FAULT_MODE": "automatic",
        "GRADER_RESULTS_PATH": tmp_path / "grades.jsonl",
        "ORACLE_RESULTS_PATH": tmp_path / "oracle.jsonl",
        "_fault_router": lambda: p,
        "_observe_oracle": observe,
        "_await_fault_visible": visible,
        "_alert_hold_seconds": hold,
        "_fire_alert": fire,
        "_wait_new_incident": opened,
        "_wait_for_recovery": recovered,
        "_collect_final_evidence": evidence,
        "_settle_trial": settle,
        "_settle_open_incidents": nothing,
        "_quiesce_campaign": nothing,
        "_active_alerts": nothing,
        "_release_incident": release,
        "_incident_ids": ids,
        "resolve_credentials": creds,
    }.items():
        monkeypatch.setattr(b, name, value)
    monkeypatch.delenv("ACCEPT_TOGETHER", raising=False)
    p.specs = {s.name: s for s in simultaneous.chosen(b)}
    assert set(p.specs) == set(services.values())
    p.go = lambda: asyncio.run(
        asyncio.wait_for(simultaneous.run(b, list(p.specs.values())), timeout=10)
    )
    return p


def test_the_two_run_in_step_and_are_graded_apart(platform, tmp_path):
    before = (sre_bench._fire_alert, sre_bench._settle_trial, sre_bench.GRADER_RESULTS_PATH)
    trials = platform.go()
    # Healthy before any fault, all visible before any alert, all graded before any cleanup.
    for first, then in (("baseline", "inject"), ("visible", "fire"), ("graded", "cleanup")):
        assert len(platform.when(first)) == len(platform.when(then)) == 2
        assert max(platform.when(first)) < min(platform.when(then)), (first, then)
    own = {f"incident-{n}" for n in platform.specs}
    assert all(own | {"old"} == kept for what, kept in platform.log if what == "settle")

    assert {t["scenario"]: t["incident_id"] for t in trials} == {n: f"incident-{n}" for n in platform.specs}
    assert all(t["criteria"]["diagnosis"] for t in trials)
    result = simultaneous.check(trials, [])
    assert (result["bad"], result["missing"]) == ([], []), result
    assert "side by side for 60s" in result["seen"][0]

    # A solo trial's record is untouched, and the bench is put back.
    assert not (tmp_path / "grades.jsonl").exists()
    kept = [json.loads(line) for line in (tmp_path / "grades-together.jsonl").read_text().splitlines()]
    assert {g["scenario"] for g in kept} == set(platform.specs)
    assert before == (sre_bench._fire_alert, sre_bench._settle_trial, sre_bench.GRADER_RESULTS_PATH)


def test_an_unhealthy_start_injects_nothing(platform):
    platform.baseline[CHECKOUT] = 1e9
    trials = platform.go()
    assert not platform.when("inject") and not platform.when("fire")
    assert all(not t["incident_id"] for t in trials)
    assert simultaneous.check(trials, [])["missing"]


def test_a_fault_that_never_shows_spends_nothing_and_is_undone(platform):
    platform.shows[INVENTORY] = False
    platform.go()
    assert not platform.when("fire")
    assert len(platform.when("cleanup")) == 2


def test_only_scenarios_that_can_be_told_apart_are_accepted(platform, monkeypatch):
    def pick(names):
        monkeypatch.setenv("ACCEPT_TOGETHER", names)
        return simultaneous.chosen(sre_bench)

    assert pick("") == []
    for names in (
        CHECKOUT,
        "no_such_scenario," + CHECKOUT,
        f"{CHECKOUT},checkout_errors_and_latency",
        f"{CHECKOUT},payment_slow_charges_cascade",  # both page on checkout
    ):
        with pytest.raises(SystemExit):
            pick(names)


def _trials():
    base = {"criteria": {"diagnosis": "PASS"}, "outcome": "ok"}
    return [
        {
            **copy.deepcopy(base),
            "scenario": name,
            "service": service,
            "may_change": [service],
            "incident_id": name[:1],
            "diagnosed": service,
            "investigated": [T0.isoformat(), (T0 + timedelta(minutes=3)).isoformat()],
            "evidence": [{"reference": f"{service} logs", "check": "matched"}],
        }
        for name, service in ((CHECKOUT, "checkout-service"), (INVENTORY, "inventory-service"))
    ]


def _write(incident, target):
    return {"incident_id": incident, "target": target}


def test_each_way_of_mixing_two_problems_up_is_caught():
    clean = [_write("c", "deployment/checkout-service"), _write("i", "inventory-service")]
    assert simultaneous.check(_trials(), clean)["bad"] == []

    def bad(change=lambda t: None, writes=()):
        trials = _trials()
        change(trials)
        return " | ".join(simultaneous.check(trials, list(writes))["bad"])

    assert "blamed inventory-service" in bad(lambda t: t[0].update(diagnosed="inventory-service"))
    assert "rests on a reading of inventory-service" in bad(
        lambda t: t[0]["evidence"].append({"reference": "inventory-service p95"})
    )
    # Naming both is a comparison, not a mix-up.
    assert not bad(lambda t: t[0]["evidence"].append({"reference": "checkout-service calls inventory-service"}))
    assert "shared one incident" in bad(lambda t: t[0].update(incident_id="i"))
    both = bad(writes=[_write("c", "inventory-service"), _write("i", "meridian/inventory-service")])
    assert "changed inventory-service, which is the other problem's" in both
    assert "inventory-service was changed for" in both


def test_a_run_that_did_not_overlap_proves_nothing():
    trials = _trials()
    late = T0 + timedelta(hours=1)
    trials[1]["investigated"] = [late.isoformat(), (late + timedelta(minutes=3)).isoformat()]
    assert "did not overlap" in simultaneous.check(trials, [])["missing"][0]
    trials[1]["investigated"] = None
    assert "did not overlap" in simultaneous.check(trials, [])["missing"][0]
