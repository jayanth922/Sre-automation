#!/usr/bin/env python3
"""A trial must not end before the agent answers, and must not leave its
incident open behind it.

Three defects, one test file, because they are the same failure seen from
three sides: the harness stopping too early, the wreckage that leaves in the
platform, and the declaration nobody checks until the money is spent.

* #65 -- an unarmed recovery probe (`require_failure_observation: false`)
  reports recovery on its first observation, because for a negative-control
  scenario the healthy band is where the metric already sits. Breaking the
  poll loop on that ended the trial seconds after the alert fired, before the
  agent had emitted a single span, and the run was graded INSUFFICIENT_EVIDENCE
  for a question it was never given time to answer.

* #66 -- a trial that ends with its incident still open leaves that incident
  in the next scenario's way: a live investigation folds in the next alert for
  the same service, and a repeat run of the same scenario is deduped away by
  its identical title. Either way a trial is lost, and which trials are lost
  depends on timing rather than on the arm, so the damage is not symmetric
  between the arms being compared.

* #68 -- `BENCH_CONFIG_FINGERPRINT` is operator-declared and only shape-checked
  at import. Nothing compared it against a real run manifest until arm
  attestation, which happens after every trial has been paid for.
"""

from __future__ import annotations

import asyncio
import json
import importlib.util
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

BENCHMARKS = Path(__file__).resolve().parents[1] / "evals" / "benchmarks"


@pytest.fixture(scope="module")
def runner():
    spec = importlib.util.spec_from_file_location(
        "sre_bench_teardown_under_test", BENCHMARKS / "sre_bench.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    yield module
    sys.modules.pop(spec.name, None)


class _Creds:
    base_url = "http://bench.invalid"
    cluster_id = "cluster-1"


class _FakeToken:
    async def headers(self) -> dict:
        return {"Authorization": "Bearer test"}


class _FakeResponse:
    def __init__(self, payload=None, status_code: int = 200) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _FakeClient:
    """Answers from a fragment -> response table and records what was called."""

    def __init__(self, gets=None, posts=None) -> None:
        self._gets = gets or {}
        self._posts = posts or {}
        self.get_calls: list[str] = []
        self.post_calls: list[str] = []

    async def get(self, url, **_kwargs):
        self.get_calls.append(url)
        return self._answer(self._gets, "GET", url)

    async def post(self, url, **_kwargs):
        self.post_calls.append(url)
        return self._answer(self._posts, "POST", url)

    @staticmethod
    def _answer(table, verb, url):
        for fragment, response in table.items():
            if fragment in url:
                return response() if callable(response) else response
        raise AssertionError(f"unexpected {verb} {url}")


def _probe(runner, *, require_failure_observation: bool):
    from recovery_oracle import RecoveryProbe

    return RecoveryProbe(
        name="payment_error_ratio",
        query="ratio",
        operator="lt",
        threshold=0.1,
        unit="ratio",
        required_consecutive_passes=2,
        require_failure_observation=require_failure_observation,
    )


def _tracker(runner, probe):
    from recovery_oracle import RecoveryOracleTracker

    tracker = RecoveryOracleTracker(probe, datetime.now(timezone.utc))
    tracker.establish_baseline(0.0)
    return tracker


def _drive_poll_loop(runner, monkeypatch, *, tracker, values, statuses):
    """Run `_wait_for_recovery` against scripted oracle values and statuses."""
    observed: list[float] = []

    async def fake_sleep(_seconds):
        return None

    async def fake_observe(_client, _oracle, trk, *, baseline=False):
        value = values[min(len(observed), len(values) - 1)]
        observed.append(value)
        trk.observe(value)

    async def fake_fetch(_client, _jwt, incident_id, _creds):
        index = min(len(observed) - 1, len(statuses) - 1)
        return {"id": incident_id, "status": statuses[index]}

    monkeypatch.setattr(runner.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(runner, "_observe_oracle", fake_observe)
    monkeypatch.setattr(runner, "_fetch_incident", fake_fetch)
    monkeypatch.setattr(runner, "POLL_INTERVAL_SEC", 5)
    monkeypatch.setattr(runner, "TIMEOUT_SEC", 300)
    monkeypatch.setattr(runner, "ORACLE_COMPLETION_GRACE_SEC", 10)
    monkeypatch.setattr(runner, "AUTO_APPROVE", False)

    latest, approvals = asyncio.run(
        runner._wait_for_recovery(
            _FakeClient(),
            _FakeToken(),
            {"id": "inc-1", "status": "open"},
            object(),
            tracker,
            _Creds(),
        )
    )
    return latest, approvals, observed


# --------------------------------------------------------------------- #65


def test_unarmed_probe_recovery_does_not_end_the_trial(runner, monkeypatch):
    """A negative control runs until the investigation stops, not until the
    metric is healthy -- it was healthy the whole time."""
    tracker = _tracker(runner, _probe(runner, require_failure_observation=False))
    latest, _approvals, observed = _drive_poll_loop(
        runner,
        monkeypatch,
        tracker=tracker,
        values=[0.06] * 12,
        statuses=["investigating"] * 5 + ["pending_acknowledgment"] * 8,
    )

    # The state that used to end the trial on poll 2.
    assert tracker.recovered_at is not None
    assert tracker.failure_observed is False

    assert len(observed) > 2, (
        "the trial stopped as soon as the unarmed probe read healthy, which is "
        "its starting condition; the agent was given no time to investigate"
    )
    assert latest["status"] == "pending_acknowledgment", (
        "the trial should end on the investigation reaching a terminal status, "
        f"not on the oracle; ended on {latest['status']!r}"
    )


def test_armed_probe_still_ends_the_trial_on_verified_recovery(runner, monkeypatch):
    """The #65 fix must not make a real recovery wait for the graph."""
    tracker = _tracker(runner, _probe(runner, require_failure_observation=True))
    latest, _approvals, observed = _drive_poll_loop(
        runner,
        monkeypatch,
        tracker=tracker,
        values=[0.8, 0.8, 0.02, 0.02, 0.02, 0.02],
        statuses=["investigating"] * 20,
    )

    assert tracker.failure_observed is True
    assert tracker.recovered_at is not None
    assert len(observed) <= 5, (
        "an armed probe that verified recovery should stop polling immediately"
    )
    assert latest["status"] == "investigating"


def _job(status, *, error=None, incident_id="inc-1", created="2026-12-20T19:03:41Z"):
    return {
        "id": "4afbff03-c659-4ff3-be99-2be54a44bff8",
        "incident_id": incident_id,
        "status": status,
        "created_at": created,
        "last_error": error,
    }


def _drive_dead_job(runner, monkeypatch, jobs):
    """A fault that never clears, an incident that stays `open`, and `jobs`."""
    polls: list[int] = []

    async def fake_sleep(_seconds):
        return None

    async def fake_observe(_client, _oracle, trk, *, baseline=False):
        polls.append(1)
        trk.observe(0.8)

    async def fake_fetch(_client, _jwt, incident_id, _creds):
        return {"id": incident_id, "status": "open"}

    monkeypatch.setattr(runner.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(runner, "_observe_oracle", fake_observe)
    monkeypatch.setattr(runner, "_fetch_incident", fake_fetch)
    monkeypatch.setattr(runner, "POLL_INTERVAL_SEC", 5)
    monkeypatch.setattr(runner, "TIMEOUT_SEC", 300)
    monkeypatch.setattr(runner, "ORACLE_COMPLETION_GRACE_SEC", 10)
    latest, _approvals = asyncio.run(
        runner._wait_for_recovery(
            _FakeClient(gets={"/jobs": _FakeResponse(jobs)}),
            _FakeToken(),
            {"id": "inc-1", "status": "open"},
            object(),
            _tracker(runner, _probe(runner, require_failure_observation=True)),
            _Creds(),
        )
    )
    return latest, len(polls)


def test_a_dead_investigation_ends_the_trial(runner, monkeypatch):
    """Its incident reads `open`, like a queued one, so only the job can tell."""
    latest, polls = _drive_dead_job(runner, monkeypatch, [_job("failed")])
    assert polls == 3
    assert latest["dead_investigation"]["status"] == "failed"


@pytest.mark.parametrize(
    "jobs",
    [
        [],
        [_job("pending")],
        [_job("running")],
        [_job("completed")],
        [_job("failed"), _job("running", created="2026-12-20T19:20:00Z")],
        [_job("failed", incident_id="another-incident")],
        {"detail": "not a list"},
    ],
)
def test_a_trial_keeps_waiting_unless_every_attempt_is_dead(
    runner, monkeypatch, jobs
):
    latest, polls = _drive_dead_job(runner, monkeypatch, jobs)
    assert polls == 60
    assert "dead_investigation" not in latest


def test_a_spend_halt_is_not_recorded_as_the_agents_failure(runner):
    halted = json.dumps(
        {
            "error": "model spend is halted by an operator (watcher-soft-cap)",
            "spend": {"reason": "halted"},
        }
    )
    note, categories = runner._dead_investigation_note(_job("failed", error=halted))
    assert categories == ("investigation_died", "external_spend_stop")
    assert "halted by an operator" in note
    assert "says nothing about the agent" in note


@pytest.mark.parametrize(
    "error",
    [
        json.dumps({"error": "spend cap", "spend": {"reason": "incident_cap"}}),
        "Traceback: boom",
        None,
    ],
)
def test_any_other_death_still_counts_against_the_agent(runner, error):
    note, categories = runner._dead_investigation_note(_job("failed", error=error))
    assert categories == ("investigation_died",)
    assert "says nothing about the agent" not in note


def test_the_external_spend_stops_use_the_guards_own_names(runner):
    """The bench keeps its own copy of these strings; a rename must not split them."""
    from sre_agent import spend_guard

    reasons = {
        spend_guard.INCIDENT_CAP,
        spend_guard.DAILY_CAP,
        spend_guard.HALTED,
        spend_guard.LEDGER_UNAVAILABLE,
    }
    assert runner._EXTERNAL_SPEND_STOPS == reasons - {spend_guard.INCIDENT_CAP}


# --------------------------------------------------------------------- #66


def _release(runner, client, incident_id="inc-1"):
    notes: list[str] = []
    asyncio.run(
        runner._release_incident(client, _FakeToken(), incident_id, _Creds(), notes)
    )
    return notes


def test_open_incident_is_closed_at_teardown(runner):
    live = [{"id": "inc-1", "status": "investigating"}]
    client = _FakeClient(
        gets={"/incidents": _FakeResponse(live)},
        posts={"/mark-resolved": _FakeResponse({})},
    )
    notes = _release(runner, client)

    assert client.post_calls == [
        "http://bench.invalid/api/v1/incidents/inc-1/mark-resolved"
    ], "teardown must use the sanctioned endpoint, never a database write"
    assert len(notes) == 1
    assert "closed incident" in notes[0]


def test_parked_incident_is_closed_too(runner):
    """`pending_acknowledgment` stops the investigation but leaves the incident
    open, so a repeat run of the same scenario would be deduped into it."""
    client = _FakeClient(
        gets={
            "/incidents": _FakeResponse(
                [{"id": "inc-1", "status": "pending_acknowledgment"}]
            )
        },
        posts={"/mark-resolved": _FakeResponse({})},
    )
    _release(runner, client)
    assert client.post_calls, "a parked incident still swallows the next alert"


def test_already_resolved_incident_is_left_alone(runner):
    client = _FakeClient(
        gets={"/incidents": _FakeResponse([{"id": "inc-1", "status": "resolved"}])}
    )
    notes = _release(runner, client)
    assert client.post_calls == []
    assert notes == []


def test_teardown_never_raises_into_the_trial(runner):
    """Teardown runs in `finally`; an exception here would mask the trial's own
    result and lose a paid run."""

    class _Exploding(_FakeClient):
        async def get(self, url, **_kwargs):
            raise RuntimeError("network gone")

    notes = _release(runner, _Exploding())
    assert len(notes) == 1
    assert "could not read incident" in notes[0]


def test_teardown_is_a_no_op_without_an_incident(runner):
    assert _release(runner, _FakeClient(), incident_id=None) == []


# --------------------------------------------------------------------- #68


def _manifest(arm: str = "full") -> dict:
    return {
        "provenance": {"code_sha": "13a7a555"},
        "models": {"investigator": "claude-opus-5"},
        "tools": {"io_reference": {"uri": "s3://evidence/run-1"}},
        "runtime": {"ablation_arm": arm, "ablation_experiment": True},
        "trace": {"root_trace_id": "trace-1"},
    }


def _jobs_response(manifest):
    return _FakeResponse(
        [
            {
                "id": "job-1",
                "incident_id": "inc-1",
                "run_manifest": {"manifest": manifest},
            }
        ]
    )


def _verify(runner, client):
    asyncio.run(
        runner._verify_declared_fingerprint(client, _FakeToken(), "inc-1", _Creds())
    )


def test_matching_fingerprint_is_accepted(runner, monkeypatch):
    manifest = _manifest()
    expected = runner.configuration_fingerprint(manifest)
    monkeypatch.setattr(runner, "CONFIG_FINGERPRINT", expected)
    _verify(runner, _FakeClient(gets={"/jobs": _jobs_response(manifest)}))


def test_mismatched_fingerprint_stops_the_campaign(runner, monkeypatch):
    manifest = _manifest()
    actual = runner.configuration_fingerprint(manifest)
    monkeypatch.setattr(runner, "CONFIG_FINGERPRINT", "0" * 64)

    with pytest.raises(SystemExit) as excinfo:
        _verify(runner, _FakeClient(gets={"/jobs": _jobs_response(manifest)}))

    message = str(excinfo.value)
    assert "0" * 64 in message and actual in message, (
        "the abort must name both the declared value and what actually ran"
    )


def test_absent_manifest_is_not_treated_as_a_mismatch(runner, monkeypatch):
    """The job may still be running. Missing evidence is not counter-evidence."""
    monkeypatch.setattr(runner, "CONFIG_FINGERPRINT", "a" * 64)
    _verify(runner, _FakeClient(gets={"/jobs": _FakeResponse([])}))


def test_undeclared_fingerprint_makes_no_request(runner, monkeypatch):
    monkeypatch.setattr(runner, "CONFIG_FINGERPRINT", "")
    client = _FakeClient()
    _verify(runner, client)
    assert client.get_calls == []


# ------------------------------------------------- human approval (2026-10-18)


def test_awaiting_approval_ends_an_unattended_trial(runner, monkeypatch):
    """Unaided runs measure whether the agent stops to ask; it did, so stop."""
    monkeypatch.setattr(runner, "AWAIT_HUMAN_APPROVAL", False)
    tracker = _tracker(runner, _probe(runner, require_failure_observation=True))
    latest, _approvals, observed = _drive_poll_loop(
        runner,
        monkeypatch,
        tracker=tracker,
        values=[0.6] * 80,
        statuses=["investigating"] * 3 + ["awaiting_approval"] * 80,
    )

    assert latest["status"] == "awaiting_approval"
    assert len(observed) <= 7


def test_trial_waits_for_a_human_decision(runner, monkeypatch):
    """Rehearsal 2 tore down 30s after the Slack request, before anyone clicked."""
    monkeypatch.setattr(runner, "AWAIT_HUMAN_APPROVAL", True)
    tracker = _tracker(runner, _probe(runner, require_failure_observation=True))
    latest, approvals, observed = _drive_poll_loop(
        runner,
        monkeypatch,
        tracker=tracker,
        values=[0.6] * 30 + [0.02] * 10,
        statuses=["investigating"] * 3
        + ["awaiting_approval"] * 24
        + ["remediation_in_progress"] * 20,
    )

    assert len(observed) > 27, "the trial ended while the approval was still pending"
    assert tracker.recovered_at is not None
    assert latest["status"] == "remediation_in_progress"
    assert approvals == 0, "a human approval is not a harness approval"


def test_unanswered_approval_runs_to_the_incident_timeout(runner, monkeypatch):
    monkeypatch.setattr(runner, "AWAIT_HUMAN_APPROVAL", True)
    tracker = _tracker(runner, _probe(runner, require_failure_observation=True))
    latest, _approvals, observed = _drive_poll_loop(
        runner,
        monkeypatch,
        tracker=tracker,
        values=[0.6] * 80,
        statuses=["investigating"] * 3 + ["awaiting_approval"] * 80,
    )

    # TIMEOUT_SEC 300 / POLL_INTERVAL_SEC 5.
    assert len(observed) == 60
    assert latest["status"] == "awaiting_approval"


def test_human_approval_runs_are_their_own_arm(runner, monkeypatch):
    monkeypatch.setattr(runner, "CONFIG_FINGERPRINT", "")
    monkeypatch.setattr(runner, "AWAIT_HUMAN_APPROVAL", False)
    unattended = runner._confidence_fingerprint()
    monkeypatch.setattr(runner, "AWAIT_HUMAN_APPROVAL", True)

    assert runner._confidence_fingerprint() != unattended


# ------------------------------------------- rehearsal 5: the blind oracle

def test_the_oracle_keeps_observing_while_an_approval_runs(runner, monkeypatch):
    """POST /approve returns only when the remediation and its verification are
    done. Awaited inline it stopped the poll loop: rehearsal 5 (2026-12-19,
    2bcb326e) took no oracle reading from 22:54:06 to 22:59:27, so recovery was
    credited after the gap instead of when it happened. Real sleeps here, at a
    tiny poll interval, so the approval and the loop genuinely interleave."""
    tracker = _tracker(runner, _probe(runner, require_failure_observation=True))
    observed: list[float] = []
    approval_window: dict = {}
    remediated = asyncio.Event()

    async def fake_observe(_client, _oracle, trk, *, baseline=False):
        # Failing until the remediation lands, healthy after it.
        value = 0.0 if remediated.is_set() else 0.6
        observed.append(value)
        trk.observe(value)

    async def fake_fetch(_client, _jwt, incident_id, _creds):
        status = "awaiting_approval" if len(observed) < 3 else "remediation_in_progress"
        return {"id": incident_id, "status": status}

    async def slow_grant(_client, _jwt, _incident_id, _creds, granted):
        approval_window["start"] = len(observed)
        await asyncio.sleep(0.01)
        remediated.set()  # the rollback ran; verification takes much longer
        await asyncio.sleep(0.3)
        approval_window["end"] = len(observed)
        approval_window["recovered_before_return"] = tracker.recovered_at is not None
        granted.add("hash-1")
        return True

    monkeypatch.setattr(runner, "_observe_oracle", fake_observe)
    monkeypatch.setattr(runner, "_fetch_incident", fake_fetch)
    monkeypatch.setattr(runner, "_grant_pending_approval", slow_grant)
    monkeypatch.setattr(runner, "POLL_INTERVAL_SEC", 0.005)
    monkeypatch.setattr(runner, "TIMEOUT_SEC", 5)
    monkeypatch.setattr(runner, "AUTO_APPROVE", True)
    monkeypatch.setattr(runner, "AUTO_APPROVE_LIMIT", 1)

    _latest, approvals = asyncio.run(
        runner._wait_for_recovery(
            _FakeClient(),
            _FakeToken(),
            {"id": "inc-1", "status": "open"},
            object(),
            tracker,
            _Creds(),
        )
    )

    assert tracker.failure_observed
    # Readings continued during the approval, and recovery was credited from
    # them, before the approval call returned.
    assert approval_window["end"] - approval_window["start"] >= 2
    assert approval_window["recovered_before_return"] is True
    # The loop waited for the approved run to finish, and counted it once.
    assert approvals == 1


def test_an_approval_in_flight_is_never_started_twice(runner, monkeypatch):
    tracker = _tracker(runner, _probe(runner, require_failure_observation=True))
    grants: list[int] = []

    async def fake_observe(_client, _oracle, trk, *, baseline=False):
        trk.observe(0.6)

    async def fake_fetch(_client, _jwt, incident_id, _creds):
        return {"id": incident_id, "status": "awaiting_approval"}

    async def slow_grant(_client, _jwt, _incident_id, _creds, granted):
        grants.append(1)
        await asyncio.sleep(0.1)
        granted.add(f"hash-{len(grants)}")
        return True

    monkeypatch.setattr(runner, "_observe_oracle", fake_observe)
    monkeypatch.setattr(runner, "_fetch_incident", fake_fetch)
    monkeypatch.setattr(runner, "_grant_pending_approval", slow_grant)
    monkeypatch.setattr(runner, "POLL_INTERVAL_SEC", 0.005)
    monkeypatch.setattr(runner, "TIMEOUT_SEC", 0.05)
    monkeypatch.setattr(runner, "AUTO_APPROVE", True)
    monkeypatch.setattr(runner, "AUTO_APPROVE_LIMIT", 5)

    _latest, approvals = asyncio.run(
        runner._wait_for_recovery(
            _FakeClient(),
            _FakeToken(),
            {"id": "inc-1", "status": "open"},
            object(),
            tracker,
            _Creds(),
        )
    )

    # The loop timed out while the one approval was still running; it neither
    # started a second nor left the first behind.
    assert grants == [1]
    assert approvals == 1


def test_teardown_says_the_harness_is_closing(runner):
    """Rehearsal 5 (2026-12-19, 2bcb326e): the close was recorded as "Marked
    resolved by a human". The harness now says it is the closer."""
    sent: list = []

    class _Client(_FakeClient):
        async def post(self, url, **kwargs):
            sent.append(kwargs.get("json"))
            return await super().post(url, **kwargs)

    client = _Client(
        gets={"/incidents": _FakeResponse([{"id": "inc-1", "status": "pending_acknowledgment"}])},
        posts={"/mark-resolved": _FakeResponse({})},
    )
    notes = _release(runner, client)

    assert sent == [{"closed_by": "harness_teardown"}]
    assert "closed incident" in notes[0]
