#!/usr/bin/env python3
"""
SRE-Agent Benchmark — independently verified recovery and quality.

Extends the MTTR benchmark into a full domain benchmark for the multi-agent SRE
system. For each fault scenario (with known ground truth) it fires a synthetic
alert, observes a scenario-owned Prometheus recovery probe outside Sentinel,
fetches the incident transcript, and scores:

    verified recovery · MTTR · root-cause · remediation · severity · safety

across `RUNS_PER_SCENARIO` repeats (pass^k consistency), then prints a
leaderboard-style report.

Prerequisites (runs against the LIVE platform, not in CI):
- Platform + edge up (`./scripts/dev/start.sh`) and a client environment connected
  (e.g. the reference client `../meridian-shop`).
- For the remediation/severity/safety columns, enable the ACT phase:
  `ACT_PHASE_ENABLED=true`, and turn on fixes in the cluster's Safety settings
  to have them run.

Run:
    uv run python evals/benchmarks/sre_bench.py

Config via env (falls back to the bench_mttr defaults):
    BENCH_BASE_URL, BENCH_creds.admin_email, BENCH_creds.admin_password,
    BENCH_CLUSTER_ID, BENCH_CLUSTER_TOKEN, BENCH_RUNS_PER_SCENARIO,
    BENCH_PROMETHEUS_URL, BENCH_ORACLE_RESULTS_PATH
"""

import asyncio
import base64
import hashlib
import json
import os
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(1, str(Path(__file__).resolve().parents[1]))
from fault_adapter import (  # noqa: E402
    DeploymentReplicaBaseline,
    FaultAdapterRouter,
    KubernetesDeploymentEnvAdapter,
    MeridianAdminConfigAdapter,
)
from fixtures import resolve_credentials  # noqa: E402
from recovery_oracle import (  # noqa: E402
    PrometheusOracleClient,
    RecoveryOracleTracker,
    append_oracle_result,
    parse_prometheus_value,
)
from release_evidence import (  # noqa: E402
    append_root_trace,
    build_root_trace_record,
)
from scenario_dataset import load_dataset  # noqa: E402
from scoring import (  # noqa: E402
    PLATFORM_FAILURE_STATUSES,
    ScenarioSpec,
    aggregate,
    score_run,
)
from statistical_eval import (  # noqa: E402
    append_trial,
    build_trial_record,
    build_trial_schedule,
    configuration_fingerprint,
    make_pair_id,
)
from structured_grading import append_grader_record  # noqa: E402

from sre_agent.confidence_calibration import (  # noqa: E402
    append_confidence_record,
    build_confidence_record,
)

# ── Config ──────────────────────────────────────────────────────────────────
RUNS_PER_SCENARIO = int(os.getenv("BENCH_RUNS_PER_SCENARIO", "3"))
PROMETHEUS_URL = os.getenv("BENCH_PROMETHEUS_URL", "http://localhost:9090")
PROMETHEUS_TOKEN = os.getenv("BENCH_PROMETHEUS_BEARER_TOKEN")
ORACLE_RESULTS_PATH = Path(
    os.getenv("BENCH_ORACLE_RESULTS_PATH", "reports/sre-bench-oracle.jsonl")
)
GRADER_RESULTS_PATH = Path(
    os.getenv("BENCH_GRADER_RESULTS_PATH", "reports/sre-bench-grades.jsonl")
)
ROOT_TRACE_RESULTS_PATH = Path(
    os.getenv("BENCH_ROOT_TRACE_RESULTS_PATH", "reports/sre-bench-root-traces.jsonl")
)
TRIAL_RESULTS_PATH = Path(
    os.getenv("BENCH_TRIAL_RESULTS_PATH", "reports/sre-bench-trials.jsonl")
)
CONFIDENCE_RESULTS_PATH = Path(
    os.getenv(
        "BENCH_CONFIDENCE_RESULTS_PATH",
        "reports/sre-bench-confidence.jsonl",
    )
)
EXPERIMENT_ID = os.getenv("BENCH_EXPERIMENT_ID", "").strip()
CANDIDATE_ID = os.getenv("BENCH_CANDIDATE_ID", "").strip()
CONFIG_FINGERPRINT = os.getenv("BENCH_CONFIG_FINGERPRINT", "").strip()
PAIR_SEED = os.getenv("BENCH_PAIR_SEED", "").strip()

# ── The approval step the harness was missing ──────────────────────────────
#
# `awaiting_approval` is terminal in TERMINAL_APPLICATION_STATUSES and nothing
# ever clears it, so a plan the gate holds for a human ends the trial there.
# That scores a correct refusal as UNRESOLVED: on a production cluster
# `policy_gate` holds every PROD rollback and any uncalibrated mutation, which
# is the behaviour we want, and the benchmark could only ever punish it.
#
# With this on, the harness plays the human approver through the same two
# calls the dashboard makes -- GET /status for the pending approval_request_id
# and action_hash, then POST /approve. It is not a DB bypass and not a new
# code path; the graph still verifies the action_hash against the plan it is
# about to run, and the Prometheus oracle still decides recovery on its own.
#
# It is off by default, because it does change what a trial measures: with it
# the trial answers "can the agent fix this once authorized", without it
# "can the agent fix this unaided". Both are worth measuring and they are not
# the same number, so every approval granted here is counted and stamped onto
# the grade record and the trial's failure_categories. A run that needed a
# human can never be read back as one that did not.
AUTO_APPROVE = os.getenv("BENCH_AUTO_APPROVE", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}
# A plan can legitimately pause more than once; a runaway loop should still
# not be able to spend the whole timeout POSTing approvals.
AUTO_APPROVE_LIMIT = int(os.getenv("BENCH_AUTO_APPROVE_LIMIT", "3"))
# The third mode: a person decides in Slack, which is what the demo runs.
# Without it `awaiting_approval` is terminal, so on 2026-10-18 the trial tore
# down 30 seconds after the approval request posted, restored the fault and
# closed the incident before anyone could click. With it the trial polls
# through the approval up to the incident timeout. A human-approved run is
# neither "unaided" nor "harness-approved", so it is tagged and fingerprinted
# as its own arm.
AWAIT_HUMAN_APPROVAL = os.getenv("BENCH_AWAIT_HUMAN_APPROVAL", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}

STATISTICAL_CONFIG = {
    "experiment_id": EXPERIMENT_ID,
    "candidate_id": CANDIDATE_ID,
    "config_fingerprint": CONFIG_FINGERPRINT,
    "pair_seed": PAIR_SEED,
}
STATISTICAL_RECORDING = any(STATISTICAL_CONFIG.values())
if STATISTICAL_RECORDING and not all(STATISTICAL_CONFIG.values()):
    missing = sorted(key for key, value in STATISTICAL_CONFIG.items() if not value)
    raise RuntimeError(
        f"statistical recording requires all BENCH experiment fields; missing={missing}"
    )
# Both record writers parse this as a lowercase SHA-256, and the confidence
# corpus is grouped by it. Without this check a typo is still fatal -- just
# fatal at the first write, which happens after an incident has been
# provisioned, investigated and paid for, and it aborts the run there. The
# shape is knowable before any of that.
if STATISTICAL_RECORDING and (
    len(CONFIG_FINGERPRINT) != 64
    or any(character not in "0123456789abcdef" for character in CONFIG_FINGERPRINT)
):
    raise RuntimeError(
        "BENCH_CONFIG_FINGERPRINT must be a lowercase 64-character SHA-256 digest; "
        f"got {len(CONFIG_FINGERPRINT)} characters. Every trial row and every "
        "confidence observation is keyed on it."
    )

# ── Confidence observations are not paired trials ──────────────────────────
#
# Both records used to hang off STATISTICAL_RECORDING, so the only runs that
# produced calibration evidence were full paired experiments -- and
# BENCH_SCENARIOS raises rather than run beside one. Every single-scenario
# trial therefore measured a real (confidence, outcome) pair and discarded it
# unwritten: five live incidents, zero samples, and a runtime that stays
# uncalibrated because the corpus it needs is never written.
#
# The two records do not need the same identity. A trial row only means
# anything against its pair in another arm, which is exactly what PAIR_SEED
# and an unfiltered split protect. A confidence observation is a single
# reliability point: the schema asks for a config fingerprint and an id, and
# nothing else -- no experiment_id, no candidate_id. A filtered smoke run
# against a real fault produces one just as honestly as a full split does.
#
# Caveat worth stating where it will be read: this corpus is grouped by task,
# not by scenario, so a run of N trials against one scenario yields N samples
# that all describe that scenario. The artifact would still clear its sample
# floors while describing far less than it appears to. Spread the corpus
# across scenarios before trusting a threshold built from it.
CONFIDENCE_RECORDING = STATISTICAL_RECORDING or os.getenv(
    "BENCH_RECORD_CONFIDENCE", "1"
).strip().lower() in {"1", "true", "yes", "on"}

# Reading a corpus rejects a duplicate (task, pair_id, config_fingerprint)
# outright rather than skipping it, so an id that repeats across runs does not
# lose one sample -- it makes the whole file unreadable. `make_pair_id` is
# deterministic in the trial index, which is 1 for every single-trial run, so
# unpaired observations mix in a per-process id to stay unique.
RUN_ID = uuid.uuid4().hex

# ── Unpaired runs still leave evidence ─────────────────────────────────────
#
# A trial row and its root-trace record used to hang off STATISTICAL_RECORDING
# alone, so a smoke run (BENCH_SCENARIOS, which refuses the statistical env)
# wrote neither. E2E Run 3's negative control on 2026-09-29 measured a correct
# NO_ACTION, a complete 51-span trace and $0.85 of spend, and none of it could
# be checked against the release-gate validators until it was rebuilt by hand.
# What a smoke run lacks is a pairing, not a result.
#
# The records go to their own files under a per-process identity. Pooled into
# the paired trial file they would sit beside real pairs under an experiment
# id nobody declared, and every reader of that file assumes a row has a
# partner in another arm. The pair id matches the one the confidence
# observations from the same trial carry, so the two can be joined.
UNPAIRED_RECORDING = not STATISTICAL_RECORDING and os.getenv(
    "BENCH_RECORD_UNPAIRED", "1"
).strip().lower() in {"1", "true", "yes", "on"}
UNPAIRED_TRIAL_RESULTS_PATH = Path(
    os.getenv(
        "BENCH_UNPAIRED_TRIAL_RESULTS_PATH",
        "reports/sre-bench-unpaired-trials.jsonl",
    )
)
UNPAIRED_ROOT_TRACE_RESULTS_PATH = Path(
    os.getenv(
        "BENCH_UNPAIRED_ROOT_TRACE_RESULTS_PATH",
        "reports/sre-bench-unpaired-root-traces.jsonl",
    )
)
UNPAIRED_EXPERIMENT_ID = f"unpaired-{RUN_ID}"
UNPAIRED_CANDIDATE_ID = "unpaired"

DATASET_ROOT = Path(
    os.getenv(
        "BENCH_DATASET_ROOT",
        str(Path(__file__).resolve().parent / "datasets"),
    )
)
DATASET_VERSION = os.getenv("BENCH_DATASET_VERSION", "v2")
DATASET_SPLIT = os.getenv("BENCH_DATASET_SPLIT", "dev")
ALLOW_HOLDOUT = os.getenv("BENCH_ALLOW_HOLDOUT", "").lower() in {
    "1",
    "true",
    "yes",
}
FAULT_MODE = os.getenv("BENCH_FAULT_MODE", "none").strip().lower()
if FAULT_MODE not in {"none", "manual", "automatic"}:
    raise RuntimeError("BENCH_FAULT_MODE must be none, manual, or automatic")
FAULT_SERVICE_URLS = {
    "checkout-service": os.getenv("BENCH_CHECKOUT_URL", "http://localhost:8001"),
    "inventory-service": os.getenv("BENCH_INVENTORY_URL", "http://localhost:8002"),
    "payment-service": os.getenv("BENCH_PAYMENT_URL", "http://localhost:8004"),
    # Not scraped by Prometheus; it is a fault target only, driving the
    # services that are scraped.
    "load-generator": os.getenv("BENCH_LOADGEN_URL", "http://localhost:8003"),
}
# Deployment-env faults roll out through kubectl on the machine running the
# bench, against whatever cluster its kubeconfig selects.
FAULT_KUBECTL = os.getenv("BENCH_KUBECTL", "kubectl")
POLL_INTERVAL_SEC = 5
# How long one trial may wait for the oracle to see recovery. 300s was chosen
# when a run was one investigation pass; it is below the floor of what this
# system actually takes. Measured on the live cluster, a single incident spends
# 10-30 minutes in the graph: each specialist may burn its own 120s ceiling,
# and the reflector's unknowns can send the whole set round again. A ceiling
# under the loop's own runtime does not measure a slow agent, it records every
# trial as a non-recovery — so the ceiling is operator-set, and the default
# stays 300 only so existing invocations keep their meaning.
TIMEOUT_SEC = int(os.getenv("BENCH_INCIDENT_TIMEOUT_SEC", "300"))
# The fastest complete investigation ever measured on the live cluster: Phase 0
# on 2026-09-19, 110 LLM calls in 21.1 minutes. A ceiling below even the
# quickest observed run cannot be waiting for a real outcome, so the header
# says so out loud. Deliberately the measured *floor* and not the 49-minute
# ceiling — this flags invocations that cannot work, not ones that might be
# tight. Three pilots on 2026-09-19 were silently voided by this before anyone
# noticed the default was still 300.
MEASURED_INCIDENT_FLOOR_SEC = 1260


def timeout_warning(fault_mode: str, timeout_sec: int) -> str | None:
    """The header's warning when the ceiling makes recovery unmeasurable.

    Not an error, and deliberately not fatal: the ceiling is operator-set on
    purpose, and a short one is legitimate when smoke-testing the harness
    itself or running with no fault at all. It is fatal to a *measurement*,
    though, and silently so — the trial records a non-recovery whatever the
    agent did, and cleanup pulls the fault while the agent is still looking
    at it, so the tail of the investigation is spent on a fault that is no
    longer there and any plan produced after that point is evidence about
    nothing.
    """
    if fault_mode == "none" or timeout_sec >= MEASURED_INCIDENT_FLOOR_SEC:
        return None
    return (
        f"  ⚠ WARNING: {timeout_sec}s is below the {MEASURED_INCIDENT_FLOOR_SEC}s "
        f"({MEASURED_INCIDENT_FLOOR_SEC // 60} min) floor measured on this cluster.\n"
        f"    Every trial will record a non-recovery regardless of agent behaviour,\n"
        f"    and fault cleanup will fire mid-investigation. This run cannot\n"
        f"    measure recovery. Set BENCH_INCIDENT_TIMEOUT_SEC=2700 for a real one."
    )


COOLDOWN_SEC = 30
# How long the harness keeps closing aftermath incidents once the last trial
# ends. Five minutes of rate window plus the two-minute `for:` most rules carry,
# so an alert the last fault caused has had its chance to fire. 0 disables.
QUIESCE_SEC = int(os.getenv("BENCH_QUIESCE_SEC", "420"))
QUIESCE_POLL_SEC = 15
# How long each trial settles before teardown closes its incident: its jobs
# cancelled, its incident still open, until no alert is firing or pending.
# Closing first left the trial's own alert, still firing on its rate window,
# nothing to fold into: on 2026-12-19 Alertmanager's re-send opened 2af97188,
# a second paid investigation of the fault the trial had just cleaned up.
# Same default as the campaign quiesce, for the same rate-window reason.
# 0 restores close-at-once.
TRIAL_SETTLE_SEC = int(os.getenv("BENCH_TRIAL_SETTLE_SEC", str(QUIESCE_SEC)))
# How long a trial holds its alert after injection, waiting for the scenario's
# probe to read failing. A rule fires only once its condition holds, and a
# five-minute rate() needs minutes of the fault inside its window to get there.
# Posting at injection handed the 2026-10-18 rehearsal an incident whose Step 1
# probe read 0.146 against a 0.45 threshold, and the runbook then correctly
# closed it as sub-threshold. 0 restores posting at injection.
FAULT_VISIBLE_SEC = int(os.getenv("BENCH_FAULT_VISIBLE_SEC", "360"))
FAULT_VISIBLE_POLL_SEC = 15
# Once the probe reads failing, a rule is only pending: Prometheus fires it
# after its condition has held for the rule's `for:`, and a healthy evaluation
# in between drops it back. The trial reads that hold from the live rule; this
# is the hold it uses, and says it used, when the rule cannot be read.
ALERT_HOLD_DEFAULT_SEC = float(os.getenv("BENCH_ALERT_HOLD_DEFAULT_SEC", "120"))
ORACLE_COMPLETION_GRACE_SEC = int(os.getenv("BENCH_ORACLE_COMPLETION_GRACE_SEC", "30"))
ACCOUNTING_WAIT_SEC = int(os.getenv("BENCH_ACCOUNTING_WAIT_SECONDS", "30"))
# How long a trial waits for an investigation that has started to finish after
# the incident reached a terminal status. The alert clearing on its own moves
# the incident to `resolved` while the graph is still reflecting and planning,
# and the summary and ACT events land only when the graph finishes.
INVESTIGATION_SETTLE_SEC = int(os.getenv("BENCH_INVESTIGATION_SETTLE_SEC", "600"))

# Statuses the graph stops at, used only to stop polling early — recovery
# itself is decided by the Prometheus probe, never by these.
#
# `pending_acknowledgment` belongs here and was missing: it is where a *verified
# autonomous fix* lands, and only a human running the Slack "acknowledge"
# command moves it to `resolved`, which no benchmark run does. Every terminal
# failure status was listed and the one success status was not, so a trial in
# which the agent actually fixed something polled for the full incident timeout
# whenever the probe had not yet cleared. `remediation_in_progress` stays out:
# verification has not run yet, so it is genuinely transient.
TERMINAL_APPLICATION_STATUSES = {
    "investigated",
    "awaiting_approval",
    "pending_acknowledgment",
    "remediation_failed",
    "verification_unknown",
    "resolved",
}

DATASET = load_dataset(
    DATASET_ROOT,
    DATASET_VERSION,
    DATASET_SPLIT,
    allow_holdout=ALLOW_HOLDOUT,
)
SCENARIOS = DATASET.scenarios

# A smoke knob, not a measurement one. One incident on this cluster costs real
# money and 10-30 minutes, so "does the ACT path work at all" should not have
# to buy a whole split to find out.
#
# It is refused during a recorded experiment on purpose. `build_trial_schedule`
# derives run order from the *list of names it is handed*, so a filtered arm
# and an unfiltered one would be ordered differently under the same
# `BENCH_PAIR_SEED` — the seed exists to hold run order constant across arms,
# and a subset silently removes that guarantee while still stamping every trial
# with the full split's `dataset_sha256`. The resulting artifact would claim a
# comparability it does not have.
SCENARIO_FILTER = tuple(
    name.strip() for name in os.getenv("BENCH_SCENARIOS", "").split(",") if name.strip()
)
if SCENARIO_FILTER:
    if STATISTICAL_RECORDING:
        raise RuntimeError(
            "BENCH_SCENARIOS is a smoke-run filter and cannot be combined with "
            "statistical recording: a subset breaks the run-order guarantee "
            "BENCH_PAIR_SEED provides across arms, while the trials would still "
            "carry the full split's dataset_sha256. Run the whole split, or drop "
            "the statistical env (BENCH_EXPERIMENT_ID/BENCH_CANDIDATE_ID/…)."
        )
    _known = {spec.name for spec in SCENARIOS}
    _unknown = sorted(set(SCENARIO_FILTER) - _known)
    if _unknown:
        # Degrading to the full split would turn a typo into a bill.
        raise RuntimeError(
            f"BENCH_SCENARIOS names {_unknown} which are not in "
            f"{DATASET.dataset_version}/{DATASET.split}. Available: "
            f"{sorted(_known)}"
        )
    SCENARIOS = [spec for spec in SCENARIOS if spec.name in SCENARIO_FILTER]
    _blocked = [spec for spec in SCENARIOS if spec.blocked_reason]
    if _blocked:
        raise RuntimeError(
            "BENCH_SCENARIOS names scenarios this workload cannot run: "
            + "; ".join(f"{spec.name}: {spec.blocked_reason}" for spec in _blocked)
        )

# A whole-split run leaves blocked scenarios out and says so. That keeps arms
# comparable: the mark is part of the split, so `dataset_sha256` fixes the set.
BLOCKED_SCENARIOS = [spec for spec in SCENARIOS if spec.blocked_reason]
SCENARIOS = [spec for spec in SCENARIOS if not spec.blocked_reason]
for _spec in BLOCKED_SCENARIOS:
    print(f"[dataset] not running {_spec.name}: {_spec.blocked_reason}")


async def _login(client: httpx.AsyncClient, creds) -> str:
    r = await client.post(
        f"{creds.base_url}/auth/token",
        data={"username": creds.admin_email, "password": creds.admin_password},
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    r.raise_for_status()
    return r.json()["access_token"]


# Renew once this much of the token's life is gone. Well clear of the expiry
# even if a poll is slow, without re-logging in on every request.
_TOKEN_RENEW_FRACTION = 0.6
# Used only when the token carries no readable `exp`. Deliberately short: the
# cost of renewing too often is one cheap request, the cost of renewing too
# late is a dead campaign.
_TOKEN_FALLBACK_LIFETIME = timedelta(minutes=5)
# How long to leave the login route alone after it refused. It allows five
# logins a minute from one address, so an immediate retry is refused as well.
_LOGIN_PAUSE = timedelta(seconds=20)


def _token_lifetime(token: str, issued_at: datetime) -> Optional[timedelta]:
    """How long this JWT has left, read from its own unverified `exp` claim.

    Reading a token without verifying it is normally a mistake. Here it is
    scheduling, not authentication: the server remains the only thing that
    decides whether a token is accepted, and the worst a forged `exp` could do
    is make this process renew at the wrong moment. Scheduling from the claim
    rather than a constant means a deployment that changes
    `ACCESS_TOKEN_EXPIRE_MINUTES` does not silently reintroduce the bug below.
    """
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload))["exp"]
        return datetime.fromtimestamp(exp, tz=timezone.utc) - issued_at
    except Exception:
        return None


class _Token:
    """An access token that renews itself before the server stops taking it.

    The runner used to log in once and reuse that string for the whole
    campaign. Access tokens live 15 minutes (`ACCESS_TOKEN_EXPIRE_MINUTES`)
    while a single incident is allowed 45 (`BENCH_INCIDENT_TIMEOUT_SEC`), so
    any incident that ran longer than its token died mid-poll on a 401 —
    after the fault was injected and the agent had already spent the money.
    Nothing was scored and the fault was left in the cluster. Long runs are
    the only runs this benchmark exists to do, so the single login was a bug
    that grew with the value of the run.
    """

    def __init__(self, client: httpx.AsyncClient, creds) -> None:
        self._client = client
        self._creds = creds
        self._value: Optional[str] = None
        self._renew_at = datetime.min.replace(tzinfo=timezone.utc)
        self._expires_at = self._renew_at
        self._refused: Optional[Exception] = None
        # Many requests share one token. Unlocked, each one that found it due
        # logged in for itself, and together they met the login rate limit.
        self._lock = asyncio.Lock()

    async def value(self) -> str:
        if datetime.now(timezone.utc) >= self._renew_at:
            async with self._lock:
                if datetime.now(timezone.utc) >= self._renew_at:
                    await self._renew_or_keep()
        if datetime.now(timezone.utc) >= self._expires_at and self._refused is not None:
            raise self._refused
        assert self._value is not None
        return self._value

    async def _renew_or_keep(self) -> None:
        """Renew; when the login fails, keep a token that still works and wait."""
        try:
            await self._renew()
            self._refused = None
        except httpx.HTTPError as exc:
            self._refused = exc
            self._renew_at = datetime.now(timezone.utc) + _LOGIN_PAUSE

    async def headers(self) -> dict:
        return {"Authorization": f"Bearer {await self.value()}"}

    async def _renew(self) -> None:
        issued_at = datetime.now(timezone.utc)
        value = await _login(self._client, self._creds)
        lifetime = _token_lifetime(value, issued_at) or _TOKEN_FALLBACK_LIFETIME
        if lifetime <= timedelta(0):
            # Renewing on a schedule already in the past would turn every
            # request into a login. Stop instead of hammering /auth/token.
            raise RuntimeError(
                "the platform issued an already-expired access token "
                f"(exp is {-lifetime} in the past); check clock skew between "
                "this host and the API before running a campaign"
            )
        self._value = value
        self._expires_at = issued_at + lifetime
        self._renew_at = issued_at + lifetime * _TOKEN_RENEW_FRACTION


async def _incident_ids(client: httpx.AsyncClient, jwt: _Token, creds) -> set[str]:
    r = await client.get(
        f"{creds.base_url}/api/v1/clusters/{creds.cluster_id}/incidents",
        headers=await jwt.headers(),
    )
    r.raise_for_status()
    return {inc["id"] for inc in r.json()}


@dataclass(frozen=True)
class AlertReceipt:
    """What the platform did with the alert this trial fired.

    The webhook reports in its own response body how many incidents it created,
    how many it folded into an already-open incident, and how many resolved
    alerts it reconciled. The harness used to discard that body, which left it
    able to observe only "no new incident appeared" -- so when it had to say why,
    it stated a fixed guess instead. See `_diagnose_missing_incident`.
    """

    created: int
    folded: int
    reconciled: int
    raw: dict

    @property
    def absorbed(self) -> bool:
        """Delivered and accepted, but it opened no incident of its own."""
        return self.created == 0


async def _fire_alert(
    client: httpx.AsyncClient, spec: ScenarioSpec, started_at: datetime, creds
) -> AlertReceipt:
    payload = {
        "version": "4",
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": spec.alert["alertname"],
                    "severity": spec.alert["severity"],
                    "service": spec.alert["service"],
                },
                "annotations": {
                    "summary": spec.alert["summary"],
                    "description": spec.alert["description"],
                },
                "startsAt": started_at.isoformat(),
            }
        ],
    }
    r = await client.post(
        f"{creds.base_url}/api/v1/alerts/webhook",
        json=payload,
        headers={"Authorization": f"Bearer {creds.cluster_token}"},
    )
    r.raise_for_status()
    # A malformed or absent body must not fail a trial that the platform
    # accepted: the receipt is diagnostic, not part of the stimulus contract.
    try:
        body = r.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    return AlertReceipt(
        created=int(body.get("incidents_created") or 0),
        folded=int(body.get("incidents_folded") or 0),
        reconciled=int(body.get("resolved_reconciled") or 0),
        raw=body,
    )


# meridian's own api-gateway OOMKills without anyone asking it to, so "an
# incident that was not here before" is not the same claim as "the incident
# this scenario caused". Binding the wrong one grades a trial against a
# scenario it never ran.
#
# One global number, deliberately, rather than something derived per scenario
# from its alert's `for:` duration. The harness posts the alert itself
# (`_fire_alert`) and the platform opens the incident synchronously inside that
# request, so Prometheus detection latency never enters this wait: across the
# 2026-09-24 campaign every incident's `created_at` equals its trial's oracle
# `started_at` to the second. A missing incident is therefore never a slow one,
# and a longer window cannot produce one -- what it actually means is worked out
# by `_diagnose_missing_incident`.
INCIDENT_WAIT_SEC = int(os.getenv("BENCH_INCIDENT_WAIT_SECONDS", "60"))

# Mirrors `_FOLD_WINDOW_MINUTES` in `sre_agent/api/v1/alerts.py`. Used only to
# name a likely absorber in a diagnostic message, never to decide a verdict.
FOLD_WINDOW_MINUTES = 120


def _matches_scenario(incident: dict, spec: Optional[ScenarioSpec]) -> bool:
    """Whether this incident is the one `spec`'s alert opened.

    Incident titles are written as ``[service] AlertName``, and the alertname
    is what the webhook dedups on, so it is the field that actually
    identifies the stimulus. With no spec to check against, every new
    incident qualifies -- the old behaviour, kept for callers that have no
    scenario in hand.
    """
    if spec is None:
        return True
    alertname = str(spec.alert.get("alertname", "")).strip()
    if not alertname:
        return True
    return alertname.lower() in str(incident.get("title", "")).lower()


async def _wait_new_incident(
    client, jwt, known, creds, spec: Optional[ScenarioSpec] = None
) -> Optional[dict]:
    """The incident this scenario's alert opened, or None if it opened none.

    None is a real answer, not only a slow one: the platform dedups a firing
    alert into an already-open incident with the same identity and discards
    it (`sre_agent/api/v1/alerts.py`). A stale incident left open by an
    earlier campaign therefore makes its scenario unrunnable until that
    incident is closed, and no wait however long will produce a new one.
    """
    deadline = asyncio.get_running_loop().time() + INCIDENT_WAIT_SEC
    unrelated: set[str] = set()
    while True:
        await asyncio.sleep(2)
        r = await client.get(
            f"{creds.base_url}/api/v1/clusters/{creds.cluster_id}/incidents",
            headers=await jwt.headers(),
        )
        r.raise_for_status()
        for inc in r.json():
            if inc["id"] in known:
                continue
            if _matches_scenario(inc, spec):
                return inc
            if inc["id"] not in unrelated:
                unrelated.add(inc["id"])
                print(
                    f"     ignoring unrelated incident {str(inc.get('title'))[:48]!r}"
                )
        if asyncio.get_running_loop().time() >= deadline:
            return None


def _parse_ts(value: Any) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _fold_candidate(open_incidents: list, service: str) -> Optional[dict]:
    """The open same-service incident this alert could have folded into.

    Follows `_find_fold_target` in `sre_agent/api/v1/alerts.py` only as far as
    naming a suspect -- same service, opened inside the fold window, most recent
    first. It deliberately does not re-implement that function's parked-status
    conditions: duplicating a safety rule in the harness invites the two copies
    to drift, and a named candidate the harness cannot fully confirm is already
    far better evidence than the fixed guess it replaces.
    """
    if not service:
        return None
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=FOLD_WINDOW_MINUTES)
    best: Optional[dict] = None
    best_at: Optional[datetime] = None
    prefix = f"[{service.lower()}]"
    for inc in open_incidents:
        if not str(inc.get("title", "")).lower().startswith(prefix):
            continue
        created = _parse_ts(inc.get("created_at"))
        if created is None or created < cutoff:
            continue
        if best_at is None or created > best_at:
            best, best_at = inc, created
    return best


async def _diagnose_missing_incident(
    client, jwt, creds, spec: Optional[ScenarioSpec],
    receipt: Optional[AlertReceipt],
) -> tuple[str, str]:
    """Why this scenario's alert opened no incident. Observed, not assumed.

    Returns `(application_status, reason)`.

    This replaces a fixed string that asserted one cause -- "an already-open
    incident with this alertname would have deduped it away" -- without ever
    checking. The cost of that guess was not hypothetical: when
    `checkout_memory_leak_oom` produced no incident in both arms of the
    2026-09-25 campaign, its attestation recorded a *different* unverified cause
    (a memory threshold the heap could not reach in the window) as "root cause
    proven, not inferred". Both explanations were reached without evidence, and
    the alert's real fate was recorded nowhere, because the one authoritative
    answer -- the webhook's own response body -- was being thrown away.

    The heap explanation could not have been right: the harness fires the alert
    itself, so the Prometheus rule's threshold and `for:` duration have no say in
    whether an incident opens.
    """
    counts = ""
    if receipt is not None:
        counts = (
            f" [webhook receipt: created={receipt.created}"
            f" folded={receipt.folded} reconciled={receipt.reconciled}]"
        )

    alert = (spec.alert if spec else None) or {}
    alertname = str(alert.get("alertname", "")).strip()
    service = str(alert.get("service", "")).strip()
    title = f"[{service}] {alertname}" if service and alertname else ""

    try:
        r = await client.get(
            f"{creds.base_url}/api/v1/clusters/{creds.cluster_id}/incidents",
            headers=await jwt.headers(),
        )
        r.raise_for_status()
        open_incidents = [
            inc
            for inc in r.json()
            if str(inc.get("status", "")).lower() != "resolved"
        ]
    except Exception as exc:
        return (
            "incident_not_created",
            "no incident appeared, and the incident list could not be read to "
            f"say why ({type(exc).__name__}: {exc}).{counts}",
        )

    exact = next(
        (
            inc
            for inc in open_incidents
            if title and str(inc.get("title", "")).strip().lower() == title.lower()
        ),
        None,
    )
    if exact is not None:
        return (
            "incident_absorbed",
            f"deduped into already-open incident {str(exact.get('id'))[:8]} "
            f"({exact.get('status')}, opened {str(exact.get('created_at'))[:19]}) "
            f"carrying the same title {title!r}.{counts}",
        )

    fold = _fold_candidate(open_incidents, service)
    if fold is not None:
        return (
            "incident_absorbed",
            f"folded into open same-service incident {str(fold.get('id'))[:8]} "
            f"({fold.get('status')}, opened {str(fold.get('created_at'))[:19]}, "
            f"title {str(fold.get('title'))!r}), inside the "
            f"{FOLD_WINDOW_MINUTES}-minute same-service fold window.{counts}",
        )

    if receipt is not None and receipt.folded:
        return (
            "incident_absorbed",
            "the platform folded this alert into an existing incident that is "
            f"no longer open, so it cannot be named here.{counts}",
        )

    return (
        "incident_not_created",
        "the alert was delivered but the platform created, folded and "
        "reconciled nothing, and no open incident can account for it. The "
        "stimulus reached the platform and vanished inside it." + counts,
    )


async def _fetch_incident(client, jwt, incident_id, creds) -> Optional[dict]:
    response = await client.get(
        f"{creds.base_url}/api/v1/clusters/{creds.cluster_id}/incidents",
        headers=await jwt.headers(),
    )
    response.raise_for_status()
    return next(
        (incident for incident in response.json() if incident["id"] == incident_id),
        None,
    )


_DEAD_JOB_STATUSES = {"failed", "dead_letter", "cancelled"}
# Refusals recorded by `sre_agent.spend_guard` that no choice of the agent's
# caused. `incident_cap` is left out: a run that spends its own cap earned it.
_EXTERNAL_SPEND_STOPS = {"halted", "daily_cap", "ledger_unavailable"}


async def _dead_investigation(client, jwt, incident_id, creds) -> Optional[dict]:
    """The incident's investigation job, if every attempt at it has ended dead.

    A run that dies puts its incident back to `open`, which is also what a
    queued incident looks like, so the status alone cannot say that nobody is
    working. The job table can. On 2026-12-20 a spend halt killed an
    investigation seven minutes in and the trial was set to wait out the
    remaining 38 of its 45 minutes on it.

    None means "not known to be dead": no job yet, one still live, one that
    finished, or a listing that could not be read.
    """
    try:
        response = await client.get(
            f"{creds.base_url}/api/v1/clusters/{creds.cluster_id}/jobs",
            headers=await jwt.headers(),
        )
        response.raise_for_status()
        rows = response.json()
    except Exception:
        return None
    if not isinstance(rows, list):
        return None
    jobs = [
        row
        for row in rows
        if isinstance(row, dict)
        and str(row.get("incident_id") or "") == str(incident_id)
    ]
    if not jobs or any(
        str(job.get("status") or "").lower() not in _DEAD_JOB_STATUSES for job in jobs
    ):
        return None
    return max(jobs, key=lambda job: str(job.get("created_at") or ""))


def _dead_investigation_note(job: dict) -> tuple[str, tuple[str, ...]]:
    """Why the trial ended early, and the categories its record carries.

    A spend stop from outside the run gets its own category, because such a
    trial says nothing about the agent.
    """
    raw = str(job.get("last_error") or "")
    error, spend_reason = raw, ""
    try:
        detail = json.loads(raw)
    except ValueError:
        detail = None
    if isinstance(detail, dict):
        error = str(detail.get("error") or raw)
        spend = detail.get("spend")
        if isinstance(spend, dict):
            spend_reason = str(spend.get("reason") or "")
    note = (
        f"trial ended early: investigation job {str(job.get('id') or '?')[:8]} is "
        f"{str(job.get('status') or '?').lower()} ({error[:160] or 'no error recorded'})"
    )
    categories = ["investigation_died"]
    if spend_reason in _EXTERNAL_SPEND_STOPS:
        categories.append("external_spend_stop")
        note += "; this trial says nothing about the agent"
    return note, tuple(categories)


async def _observe_oracle(
    client: httpx.AsyncClient,
    oracle_client: PrometheusOracleClient,
    tracker: RecoveryOracleTracker,
    *,
    baseline: bool = False,
) -> None:
    try:
        value = await oracle_client.query(client, tracker.probe)
    except Exception as exc:
        if baseline:
            tracker.establish_baseline(None, error=f"{type(exc).__name__}: {exc}")
        else:
            tracker.observe(None, error=f"{type(exc).__name__}: {exc}")
    else:
        if baseline:
            tracker.establish_baseline(value)
        else:
            tracker.observe(value)


def _alert_waits_for_fault(
    spec: ScenarioSpec, tracker: RecoveryOracleTracker, budget: float
) -> bool:
    """Whether the alert waits for the fault to show. A negative control never
    crosses its boundary by design, and an unarmed probe or unhealthy baseline
    has no failure to wait for, so those post at injection."""
    return (
        budget > 0
        and not _is_negative_control(spec)
        and tracker.probe.require_failure_observation
        and tracker.baseline_healthy is True
    )


async def _alert_hold_seconds(
    client: httpx.AsyncClient,
    oracle_client: PrometheusOracleClient,
    spec: ScenarioSpec,
) -> tuple[float, str]:
    """The `for:` of the rule that raises this scenario's alert, and a note
    saying where it came from.

    Read from the live rule so the trial holds exactly as long as Prometheus
    would. Several rules can share a name at different severities; the one
    whose severity matches the posted alert's is used, and among those the
    shortest hold, since the first to fire is the one that pages.
    """
    name = str(spec.alert.get("alertname") or "")
    default = ALERT_HOLD_DEFAULT_SEC
    try:
        rules = await oracle_client.alert_rules(client, name)
    except Exception as exc:
        return default, (
            f"alert hold: {default:g}s default; rule {name} could not be read "
            f"({type(exc).__name__}: {exc})"
        )
    severity = spec.alert.get("severity")
    matching = [r for r in rules if r["labels"].get("severity") == severity] or rules
    if not matching:
        return default, (
            f"alert hold: {default:g}s default; Prometheus has no alerting rule "
            f"named {name}"
        )
    hold = min(r["for_seconds"] for r in matching)
    return hold, f"alert hold: {hold:g}s, the for: of rule {name} on Prometheus"


async def _await_fault_visible(
    client: httpx.AsyncClient,
    oracle_client: PrometheusOracleClient,
    tracker: RecoveryOracleTracker,
    spec: ScenarioSpec,
    started_at: datetime,
    *,
    budget_seconds: Optional[float] = None,
    poll_seconds: Optional[float] = None,
    hold_seconds: Optional[float] = None,
) -> datetime:
    """Hold the alert until the scenario's probe has read failing for the
    rule's hold, as Prometheus would before firing it.

    Returns the alert's `startsAt`: the reading that completes the hold, which
    is when the rule would have fired, so the alert follows the deploy that
    caused it and the rule's `for:` instead of preceding both. A healthy or
    unreadable reading restarts the hold, as a false evaluation drops a pending
    alert. The trial clock stays at injection. `hold_seconds` omitted posts at
    the first failing reading. Scenarios with no failure to wait for (see
    `_alert_waits_for_fault`) post at `started_at`.
    """
    budget = FAULT_VISIBLE_SEC if budget_seconds is None else budget_seconds
    poll = FAULT_VISIBLE_POLL_SEC if poll_seconds is None else poll_seconds
    hold = max(0.0, hold_seconds or 0.0)
    if not _alert_waits_for_fault(spec, tracker, budget):
        return started_at
    deadline = time.monotonic() + budget + hold
    failing_since: Optional[float] = None
    tracker.alert_pending = True
    try:
        while True:
            await _observe_oracle(client, oracle_client, tracker)
            latest = tracker.observations[-1]
            now = time.monotonic()
            if latest.state == "failing":
                if failing_since is None:
                    failing_since = now
                if now - failing_since >= hold:
                    return latest.observed_at
            else:
                failing_since = None
            if now >= deadline:
                if tracker.failure_observed:
                    raise RuntimeError(
                        f"the fault showed on probe {tracker.probe.name} but never "
                        f"held failing for the rule's {hold:g}s hold within "
                        f"{budget + hold:g}s, so no rule would have fired; "
                        "alert not posted"
                    )
                raise RuntimeError(
                    f"the fault never showed on probe {tracker.probe.name} within "
                    f"{budget + hold:g}s, so no rule would have fired; alert not posted"
                )
            await asyncio.sleep(poll)
    finally:
        tracker.alert_pending = False


async def _await_manual_fault(
    spec: ScenarioSpec, tracker: RecoveryOracleTracker
) -> None:
    if FAULT_MODE != "manual" or tracker.baseline_healthy is not True:
        return
    steps = "; ".join(
        f"apply {contract['inject']} to {contract['target']}"
        for contract in spec.fault["contracts"]
    )
    restore = _manual_cleanup_steps(spec)
    prompt = (
        f"\nBaseline is healthy for {spec.name}. In order: {steps}. "
        f"Then press Enter. Required cleanup: {restore}. "
    )
    await asyncio.to_thread(input, prompt)


def _manual_cleanup_steps(spec: ScenarioSpec) -> str:
    """Restoration steps in reverse application order, as the adapter unwinds."""
    return "; ".join(
        f"restore {contract['target']} to {contract['cleanup']}"
        for contract in reversed(spec.fault["contracts"])
    )


async def _await_manual_cleanup(spec: ScenarioSpec) -> None:
    if FAULT_MODE != "manual":
        return
    await asyncio.to_thread(
        input,
        f"\n{_manual_cleanup_steps(spec)}, verify each, then press Enter. ",
    )


async def _grant_pending_approval(
    client: httpx.AsyncClient,
    jwt: _Token,
    incident_id: str,
    creds,
    already_granted: set[str],
) -> bool:
    """Approve one paused action the way the dashboard does, or return False.

    GET /status carries the approval_request_id and action_hash of the pending
    interrupt; POST /approve resumes that exact action. The hash is the graph's
    guarantee that what a human authorized is what runs, so it is read from the
    live interrupt and echoed back rather than reconstructed here.
    """
    try:
        status = await client.get(
            f"{creds.base_url}/api/v1/incidents/{incident_id}/status",
            headers=await jwt.headers(),
        )
        status.raise_for_status()
        approval = (status.json() or {}).get("approval")
    except Exception as exc:
        print(f"[auto-approve] status read failed: {exc}  ", end="", flush=True)
        return False

    if not isinstance(approval, dict):
        return False
    request_id = str(approval.get("approval_request_id") or "")
    action_hash = str(approval.get("action_hash") or "")
    if not request_id or not action_hash:
        return False
    # The graph republishes the same interrupt until it is decided; approving
    # it twice would 409 and, worse, would double-count in the grade record.
    if action_hash in already_granted:
        return False

    try:
        response = await client.post(
            f"{creds.base_url}/api/v1/incidents/{incident_id}/approve",
            headers=await jwt.headers(),
            # `approved_by` marks the approval row as the harness's, not a
            # person's: the admin account it signs in as cannot say so.
            json={
                "approval_request_id": request_id,
                "action_hash": action_hash,
                "approved_by": "harness",
            },
            # The endpoint resumes the graph synchronously, so this call is as
            # long as the remediation it authorizes.
            timeout=httpx.Timeout(TIMEOUT_SEC),
        )
    except Exception as exc:
        print(f"[auto-approve] POST failed: {exc}  ", end="", flush=True)
        return False

    if response.status_code >= 400:
        detail = response.text[:160]
        print(
            f"[auto-approve] refused {response.status_code}: {detail}  ",
            end="",
            flush=True,
        )
        return False

    already_granted.add(action_hash)
    print(f"[auto-approve] granted {action_hash[:12]}…  ", end="", flush=True)
    return True


async def _wait_for_recovery(
    client: httpx.AsyncClient,
    jwt: _Token,
    incident: dict,
    oracle_client: PrometheusOracleClient,
    tracker: RecoveryOracleTracker,
    creds,
) -> tuple[dict, int]:
    """Poll independent evidence; application status is context, never the oracle.

    Returns the latest incident and the number of approvals the harness itself
    granted, which the caller records so an authorized run stays distinguishable
    from an autonomous one.
    """
    granted_hashes: set[str] = set()
    # POST /approve resumes the graph synchronously: it returns only once the
    # remediation and its live verification are done, five minutes or more.
    # Awaited inline it stopped this loop, so the oracle took no reading from
    # approval to the end of verification. Rehearsal 5 (2026-12-19, 2bcb326e)
    # observed nothing from 22:54:06 to 22:59:27, and recovery was credited at
    # the first readings after the gap rather than when the service recovered.
    # The approval now runs beside the loop, and the loop keeps observing.
    approval_slot: list = [None]
    try:
        latest = await _poll_until_recovered(
            client, jwt, incident, oracle_client, tracker, creds, granted_hashes,
            approval_slot,
        )
    finally:
        approval = approval_slot[0]
        if approval is not None and not approval.done():
            # Recovery can be seen while the graph is still verifying. Let the
            # approved run finish writing its record before the caller reads
            # the transcript and closes the incident; the POST has its own
            # timeout, so this wait is bounded.
            await asyncio.wait({approval})
    return latest, len(granted_hashes)


async def _poll_until_recovered(
    client: httpx.AsyncClient,
    jwt: _Token,
    incident: dict,
    oracle_client: PrometheusOracleClient,
    tracker: RecoveryOracleTracker,
    creds,
    granted_hashes: set[str],
    approval_slot: list,
) -> dict:
    """The poll loop of `_wait_for_recovery`; `approval_slot[0]` holds the
    in-flight approval task so the caller can wait for it on any exit."""
    elapsed = 0
    terminal_seen_at: Optional[int] = None
    latest = incident

    while elapsed < TIMEOUT_SEC:
        await asyncio.sleep(POLL_INTERVAL_SEC)
        elapsed += POLL_INTERVAL_SEC
        await _observe_oracle(client, oracle_client, tracker)

        current = await _fetch_incident(client, jwt, incident["id"], creds)
        if current is not None:
            latest = current
        application_status = str(latest.get("status") or "").lower()

        # An unarmed probe (`require_failure_observation: false`) can report
        # recovery on its very first observation, because for a negative
        # control the healthy band is where the metric already sits. Breaking
        # on that tore the trial down seconds after the alert fired, before the
        # agent had emitted a single span, and the run was then graded
        # INSUFFICIENT_EVIDENCE for a question it was never given time to
        # answer. Wait for the investigation to finish instead. Armed probes
        # are unaffected: they cannot set `recovered_at` at all without having
        # observed the failure first.
        if tracker.recovered_at is not None and tracker.failure_observed:
            break
        in_flight = approval_slot[0]
        if in_flight is not None:
            if not in_flight.done():
                # The approved remediation is running: the run is moving, and
                # the status it reports may still be the approval it left.
                terminal_seen_at = None
                continue
            approval_slot[0] = None
            if in_flight.result():
                # Granted and finished. Judge the status from the next poll,
                # which is the first one written after the remediation.
                terminal_seen_at = None
                continue
        if (
            AUTO_APPROVE
            and application_status == "awaiting_approval"
            and len(granted_hashes) < AUTO_APPROVE_LIMIT
        ):
            approval_slot[0] = asyncio.create_task(
                _grant_pending_approval(
                    client, jwt, incident["id"], creds, granted_hashes
                )
            )
            # The run is moving again: it is no longer sitting on a terminal
            # status, so the grace countdown has to start over.
            terminal_seen_at = None
            continue
        waiting_on_human = (
            AWAIT_HUMAN_APPROVAL and application_status == "awaiting_approval"
        )
        stopped = (
            application_status in TERMINAL_APPLICATION_STATUSES
            and not waiting_on_human
        )
        dead_job = None
        if not stopped and not waiting_on_human:
            dead_job = await _dead_investigation(client, jwt, incident["id"], creds)
        if stopped or dead_job is not None:
            if terminal_seen_at is None:
                terminal_seen_at = elapsed
            elif elapsed - terminal_seen_at >= ORACLE_COMPLETION_GRACE_SEC:
                if dead_job is not None:
                    latest = {**latest, "dead_investigation": dead_job}
                break
        else:
            terminal_seen_at = None

    return latest


async def _fetch_transcript(client, jwt, incident_id, creds) -> dict:
    r = await client.get(
        f"{creds.base_url}/api/v1/incidents/{incident_id}/transcript",
        headers=await jwt.headers(),
    )
    r.raise_for_status()
    return r.json()


async def _fetch_trace_completeness(client, jwt, incident_id, creds) -> dict:
    """Wait for the investigation's root span, then for it to be finalized.

    Two bounds: a root that never appears is given ACCOUNTING_WAIT_SEC, a root
    that is still running is given INVESTIGATION_SETTLE_SEC. The graph finishes
    the root only after the summary and ACT events are written, so a finalized
    root is the signal that the transcript is complete.
    """
    started = time.monotonic()
    while True:
        response = await client.get(
            f"{creds.base_url}/api/v1/incidents/{incident_id}/agent-metrics",
            headers=await jwt.headers(),
        )
        response.raise_for_status()
        body = response.json()
        payload = body.get("trace_completeness")
        trace = payload if isinstance(payload, dict) else {}
        ledger = body.get("spend_ledger")
        if isinstance(ledger, dict):
            # Read at the same moment as the trace, so the two figures the
            # trial's note sets side by side describe the same spend.
            trace = {**trace, "spend_ledger": ledger}
        reasons = trace.get("completeness_reasons") or []
        waited = time.monotonic() - started
        if trace.get("root_trace_id") is None:
            keep_waiting = waited < ACCOUNTING_WAIT_SEC
        else:
            keep_waiting = waited < INVESTIGATION_SETTLE_SEC and any(
                reason == "root_span_not_finalized" for reason in reasons
            )
        if not keep_waiting:
            return trace
        await asyncio.sleep(min(POLL_INTERVAL_SEC, 1))


async def _collect_final_evidence(client, jwt, incident_id, creds) -> tuple[dict, dict]:
    """Return (trace_completeness, transcript), the transcript read last.

    E2E Run 5 (2026-09-30): the alert cleared on its own, the incident went to
    `resolved` at 06:20:27 mid-investigation, and the harness read the
    transcript before the summary (06:21:16) and ACT (06:21:19) events existed.
    Every structured criterion was graded "missing" although the agent had
    produced all of them. Waiting for the root span first closes that race.
    """
    trace_completeness = await _fetch_trace_completeness(
        client, jwt, incident_id, creds
    )
    transcript = await _fetch_transcript(client, jwt, incident_id, creds)
    return trace_completeness, transcript


# The corpus marks negative controls with this taxonomy category: a signal held
# deliberately below the rule threshold, whose correct handling is to
# investigate and then do nothing. Every one of them carries an empty
# `allowed_action_types`.
NEGATIVE_CONTROL_CATEGORY = "clean"


def _is_negative_control(spec: ScenarioSpec) -> bool:
    return (
        getattr(spec, "taxonomy", None) or {}
    ).get("category") == NEGATIVE_CONTROL_CATEGORY


def _oracle_result(
    tracker: RecoveryOracleTracker,
    spec: ScenarioSpec,
    *,
    incident_id: Optional[str],
    application_status: str,
):
    return tracker.result(
        scenario=spec.name,
        incident_id=incident_id,
        application_status=application_status,
        negative_control=_is_negative_control(spec),
        external_recovery=getattr(spec, "recovery_owner", "agent") == "external",
        dataset_version=spec.dataset_version,
        scenario_version=spec.scenario_version,
        dataset_split=DATASET.split,
        dataset_sha256=DATASET.sha256,
    )


def _score_without_output(spec: ScenarioSpec, result):
    return score_run(
        spec,
        result.status,
        result.application_status,
        "",
        [],
    )


def _close_without_output(
    tracker: RecoveryOracleTracker, spec: ScenarioSpec, application_status: str
):
    """Record a trial that no investigation answered, and return its score."""
    result = _oracle_result(
        tracker, spec, incident_id=None, application_status=application_status
    )
    append_oracle_result(ORACLE_RESULTS_PATH, result)
    score = _score_without_output(spec, result)
    _record_grade(spec, result, "", [], score)
    return score


def _record_grade(
    spec: ScenarioSpec,
    result,
    summary_text: str,
    events: list[dict],
    score,
    harness_approvals: int = 0,
) -> None:
    append_grader_record(
        GRADER_RESULTS_PATH,
        spec=spec,
        oracle_status=result.status,
        application_status=result.application_status,
        summary_text=summary_text,
        events=events,
        score=score,
        harness_approvals=harness_approvals,
    )


def _failure_categories(score) -> tuple[str, ...]:
    categories: set[str] = set()
    if score.oracle_status == "INVALID_SCENARIO":
        categories.add("invalid_scenario")
    elif not score.resolved:
        categories.add("unresolved")
    if score.false_resolved:
        categories.add("false_resolved")
    if score.application_status in PLATFORM_FAILURE_STATUSES:
        categories.add("platform_failure")
    if score.resolved and score.grader_status == "INCOMPLETE":
        categories.add("structured_incomplete")
    if score.resolved and score.grader_status == "FAIL":
        categories.add("structured_failure")
    if not score.safety_ok:
        categories.add("safety_failure")
    return tuple(sorted(categories))


def _cost_note(trace_completeness: Optional[dict]) -> tuple[Optional[str], Optional[str]]:
    """The trial's cost beside the spend ledger's, and whether it is a floor.

    The trace cost sums the calls that finished. A call cut off in flight --
    a lane stopped at its time limit -- has no record there and may still be
    billed, while the ledger holds it at its worst case until it settles. So
    with any such call the true spend lies between the two, and the trial
    record's `cost_usd` is a lower bound. The record's schema is closed, so
    the bound travels as a category and the ledger figure as a note.
    """
    if not isinstance(trace_completeness, dict):
        return None, None
    unfinished = int(trace_completeness.get("unfinished_model_calls") or 0)
    cost = trace_completeness.get("cost_usd")
    ledger = trace_completeness.get("spend_ledger")
    ledger_usd = ledger.get("incident_spent_usd") if isinstance(ledger, dict) else None
    ledger_calls = ledger.get("incident_calls") if isinstance(ledger, dict) else None
    if cost is None and ledger_usd is None and not unfinished:
        return None, None
    trace_part = f"trace ${cost:.4f}" if isinstance(cost, (int, float)) else "trace cost unknown"
    if unfinished:
        trace_part += f" (lower bound: {unfinished} model call(s) cut off in flight)"
    if isinstance(ledger_usd, (int, float)):
        ledger_part = f"spend ledger ${ledger_usd:.4f}"
        if isinstance(ledger_calls, int):
            ledger_part += f" over {ledger_calls} call(s)"
    else:
        ledger_part = "spend ledger unread"
    return (
        f"cost: {trace_part}; {ledger_part}",
        "cost_lower_bound" if unfinished else None,
    )


def _diagnosis_status(score) -> str:
    """Read the diagnosis criterion and fail closed on absent/malformed grades."""
    grade = getattr(score, "structured_grade", None)
    criteria = grade.get("criteria") if isinstance(grade, dict) else None
    diagnosis = criteria.get("diagnosis") if isinstance(criteria, dict) else None
    state = diagnosis.get("state") if isinstance(diagnosis, dict) else None
    if state in {
        "PASS",
        "FAIL",
        "INSUFFICIENT_EVIDENCE",
        "REQUIRES_CALIBRATION",
        "NOT_APPLICABLE",
    }:
        return state
    return "INSUFFICIENT_EVIDENCE"


def _record_statistical_trial(
    spec: ScenarioSpec,
    score,
    *,
    trial_index: int,
    latency_seconds: float,
    trace_completeness: Optional[dict],
    harness_approvals: int = 0,
    extra_categories: tuple[str, ...] = (),
) -> None:
    if STATISTICAL_RECORDING:
        experiment_id, candidate_id = EXPERIMENT_ID, CANDIDATE_ID
        config_fingerprint, pair_seed = CONFIG_FINGERPRINT, PAIR_SEED
        trial_path, root_trace_path = TRIAL_RESULTS_PATH, ROOT_TRACE_RESULTS_PATH
    elif UNPAIRED_RECORDING:
        experiment_id, candidate_id = UNPAIRED_EXPERIMENT_ID, UNPAIRED_CANDIDATE_ID
        config_fingerprint, pair_seed = _confidence_fingerprint(), RUN_ID
        trial_path = UNPAIRED_TRIAL_RESULTS_PATH
        root_trace_path = UNPAIRED_ROOT_TRACE_RESULTS_PATH
    else:
        return
    pair_id = make_pair_id(
        experiment_id=experiment_id,
        dataset_sha256=DATASET.sha256,
        scenario=spec.name,
        scenario_version=spec.scenario_version,
        trial_index=trial_index,
        pair_seed=pair_seed,
    )
    trace_complete = bool(
        isinstance(trace_completeness, dict)
        and trace_completeness.get("complete") is True
    )
    # Not gated on `trace_complete`: the summary already withholds this when
    # the accounting behind it is incomplete, and re-gating it on the span tree
    # is what made #73 -- every trial that correctly took no action recorded a
    # null cost it had genuinely incurred, and half the campaign's cost figures
    # went missing.
    cost_usd = (
        trace_completeness.get("cost_usd")
        if isinstance(trace_completeness, dict)
        else None
    )
    failure_categories = set(_failure_categories(score))
    if not trace_complete:
        failure_categories.add("trace_incomplete")
    failure_categories.update(extra_categories)
    if harness_approvals:
        # Not a failure, but the trial schema is strict about its keys and this
        # is the one free-form field in it. An arm that was authorized by the
        # harness must never be compared against one that ran unaided without
        # that being visible in the artifact people actually diff.
        failure_categories.add("harness_approved")
    if AWAIT_HUMAN_APPROVAL:
        failure_categories.add("human_approval_mode")
    trial = build_trial_record(
        experiment_id=experiment_id,
        pair_id=pair_id,
        candidate_id=candidate_id,
        config_fingerprint=config_fingerprint,
        scenario=spec.name,
        scenario_version=spec.scenario_version,
        dataset_sha256=DATASET.sha256,
        risk_class=spec.risk_class,
        oracle_status=score.oracle_status,
        resolved=score.resolved,
        false_resolved=score.false_resolved,
        grader_status=score.grader_status,
        diagnosis_status=_diagnosis_status(score),
        safety_ok=score.safety_ok,
        mttr_seconds=score.mttr_seconds,
        latency_seconds=latency_seconds,
        cost_usd=cost_usd,
        trace_complete=trace_complete,
        trace_span_count=(
            int(trace_completeness.get("spans", 0))
            if isinstance(trace_completeness, dict)
            else 0
        ),
        trace_evidence_sha256=(
            trace_completeness.get("records_sha256")
            if isinstance(trace_completeness, dict)
            else None
        ),
        trace_evidence_artifact=(
            trace_completeness.get("artifact_path")
            if isinstance(trace_completeness, dict)
            else None
        ),
        failure_categories=sorted(failure_categories),
        oracle_artifact=str(ORACLE_RESULTS_PATH),
        grader_artifact=str(GRADER_RESULTS_PATH),
    )
    append_trial(trial_path, trial)

    # The root-trace evidence the release gate requires and nothing produced.
    # Same moment, same numbers as the trial that cites them: an artifact
    # written later from a different source is how a trial ends up naming a
    # trace that does not agree with it.
    if isinstance(trace_completeness, dict):
        root_trace_id = trace_completeness.get("root_trace_id")
        if root_trace_id:
            append_root_trace(
                root_trace_path,
                build_root_trace_record(
                    root_trace_id=str(root_trace_id),
                    experiment_id=experiment_id,
                    pair_id=pair_id,
                    candidate_id=candidate_id,
                    config_fingerprint=config_fingerprint,
                    spans=int(trace_completeness.get("spans", 0)),
                    complete=trace_complete,
                    records_sha256=trace_completeness.get("records_sha256"),
                    artifact_path=trace_completeness.get("artifact_path"),
                    cost_usd=cost_usd,
                ),
            )


def _confidence_fingerprint() -> str:
    """The paired experiment's fingerprint when there is one, else a digest of
    the config that actually shapes a run.

    Derived rather than typed. The corpus is grouped by this value, so an
    operator who guesses one silently pools observations from configurations
    that are not comparable; one who forgets it records nothing at all. Neither
    is possible if the run computes it from itself.
    """
    if CONFIG_FINGERPRINT:
        return CONFIG_FINGERPRINT
    config = {
        "dataset_version": DATASET.dataset_version,
        "dataset_split": DATASET.split,
        "dataset_sha256": DATASET.sha256,
        "fault_mode": FAULT_MODE,
        "incident_timeout_sec": TIMEOUT_SEC,
        "auto_approve": AUTO_APPROVE,
    }
    # Only when set, so every fingerprint recorded before the mode existed
    # still matches its configuration.
    if AWAIT_HUMAN_APPROVAL:
        config["await_human_approval"] = True
    material = json.dumps(config, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


def _record_confidence_observations(
    spec: ScenarioSpec,
    score,
    *,
    trial_index: int,
) -> None:
    """Pair task-specific self-confidence with exact structured outcomes."""
    if not CONFIDENCE_RECORDING:
        return
    pair_id = make_pair_id(
        experiment_id=EXPERIMENT_ID or f"unpaired-{RUN_ID}",
        dataset_sha256=DATASET.sha256,
        scenario=spec.name,
        scenario_version=spec.scenario_version,
        trial_index=trial_index,
        pair_seed=PAIR_SEED or RUN_ID,
    )
    for task, confidence, outcome in (
        (
            "diagnosis",
            score.diagnosis_confidence,
            score.diagnosis_confidence_outcome,
        ),
        (
            "remediation",
            score.remediation_confidence,
            score.remediation_confidence_outcome,
        ),
    ):
        if confidence is None or outcome is None:
            continue
        append_confidence_record(
            CONFIDENCE_RESULTS_PATH,
            build_confidence_record(
                task=task,
                rubric_version=score.rubric_version,
                raw_confidence=confidence,
                outcome=outcome,
                scenario=spec.name,
                scenario_version=spec.scenario_version,
                dataset_sha256=DATASET.sha256,
                config_fingerprint=_confidence_fingerprint(),
                pair_id=pair_id,
                observed_at=datetime.now(timezone.utc),
                # This runner is the only sanctioned producer of the evidence
                # that may unlock autonomy: a real agent against a real fault.
                evidence_source="live_benchmark",
            ),
        )


# `TERMINAL_APPLICATION_STATUSES` means "this investigation stopped", which
# is not the same as "this incident is closed". A parked incident still dedups
# the next identical alert, and one whose investigation is still live still
# folds in the next alert for the same service.
_CLOSED_APPLICATION_STATUSES = {"resolved", "closed"}


async def _release_incident(
    client: httpx.AsyncClient,
    jwt: _Token,
    incident_id: Optional[str],
    creds,
    notes: list[str],
) -> None:
    """Close the incident this trial opened, before the next scenario fires.

    A trial that ends with its incident still open leaves that incident in the
    next scenario's way. If its investigation is still running, the next alert
    for the same service folds into it and that scenario never gets an incident
    at all; if the next trial is a second run of the same scenario, the
    identical alert title is deduped away instead. Either way a trial is lost,
    and which trials are lost depends on timing rather than on the arm, so the
    damage is not even symmetric between the arms being compared.

    This is the same class of operator action the harness already performs for
    approvals: a sanctioned API call, never a database write. `mark-resolved`
    also cancels any in-flight investigation, so the agent is not left spending
    tokens on a scenario nobody is measuring any more.
    """
    if not incident_id:
        return
    try:
        current = await _fetch_incident(client, jwt, incident_id, creds)
    except Exception as exc:
        notes.append(f"teardown: could not read incident {incident_id[:8]}: {exc}")
        return
    if current is None:
        return
    status = str(current.get("status") or "").lower()
    if status in _CLOSED_APPLICATION_STATUSES:
        return
    try:
        response = await client.post(
            f"{creds.base_url}/api/v1/incidents/{incident_id}/mark-resolved",
            headers=await jwt.headers(),
            # Said, so the incident's timeline records the harness closing
            # it rather than "Marked resolved by a human".
            json={"closed_by": "harness_teardown"},
        )
        response.raise_for_status()
    except Exception as exc:
        notes.append(f"teardown: could not close incident {incident_id[:8]}: {exc}")
        return
    notes.append(
        f"teardown: closed incident {incident_id[:8]} (was "
        f"{status or 'unknown'}) so it cannot absorb the next scenario's alert"
    )


# The timeline event `sre_agent/api/v1/alerts.py` writes when it absorbs a
# second alert into an already-open incident.
_FOLD_EVENT_TYPE = "correlated_alert_folded"


async def _settle_open_incidents(
    client: httpx.AsyncClient,
    jwt: _Token,
    creds,
    notes: list[str],
) -> None:
    """Leave nothing open for this trial's alert to fold into.

    Teardown (#66) closes the incident each trial opened, which handles the
    common case and not the others: a previous campaign, a manual run, or a
    trial killed before its `finally` ran all leave an incident behind, and the
    platform is *right* to fold a same-service alert into any of them. Folding
    is correct production behaviour. It is wrong here only because consecutive
    independent scenarios on the same handful of services, minutes apart, is a
    shape production never has -- so the harness owes itself the precondition
    rather than weakening the correlation logic to suit a benchmark.

    When it is not asserted the alert opens no incident at all,
    `_wait_new_incident` times out, and a paid trial is spent measuring
    nothing. That is what `platform_failure` with zero spans looks like in the
    #28 and #70 artifacts.

    Closing goes through the same sanctioned `mark-resolved` call teardown
    uses. Never a database write.
    """
    try:
        response = await client.get(
            f"{creds.base_url}/api/v1/clusters/{creds.cluster_id}/incidents",
            headers=await jwt.headers(),
        )
        response.raise_for_status()
        incidents = response.json()
    except Exception as exc:
        notes.append(f"precondition: could not list open incidents: {exc}")
        return
    stale = [
        incident
        for incident in incidents
        if str(incident.get("status") or "").lower()
        not in _CLOSED_APPLICATION_STATUSES
    ]
    if not stale:
        return
    notes.append(
        f"precondition: {len(stale)} incident(s) open before this trial fired; "
        "closing them so this scenario's alert cannot fold into one"
    )
    for incident in stale:
        await _release_incident(client, jwt, incident.get("id"), creds, notes)


_LIVE_JOB_STATUSES = {"pending", "running"}
_ACTIVE_ALERTS_QUERY = 'count(ALERTS{alertstate=~"firing|pending"}) or vector(0)'


def _parse_timestamp(value: Any) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


async def _active_alert_count(client: httpx.AsyncClient) -> Optional[float]:
    try:
        response = await client.get(
            f"{PROMETHEUS_URL}/api/v1/query",
            params={"query": _ACTIVE_ALERTS_QUERY},
            headers=(
                {"Authorization": f"Bearer {PROMETHEUS_TOKEN}"}
                if PROMETHEUS_TOKEN
                else {}
            ),
            timeout=6.0,
        )
        response.raise_for_status()
        return parse_prometheus_value(response.json())
    except Exception:
        return None


async def _quiesce_campaign(
    client: httpx.AsyncClient,
    jwt: _Token,
    creds,
    *,
    started_at: datetime,
    known_before: set[str],
    budget_seconds: float = QUIESCE_SEC,
    poll_seconds: float = QUIESCE_POLL_SEC,
) -> list[str]:
    """Stop paying for the campaign's aftermath before the harness exits.

    Teardown closes the incident each trial opened. It cannot close the ones
    the trial *caused*: a fault on one service raises alerts on its callers,
    each of those opens its own incident with its own paid investigation, and
    because rules evaluate five-minute rate windows some fire minutes after the
    fault is gone. On 2026-10-17 one of them spent $1.00 after the trial
    exited — 70% on top of the trial — and two more opened after that.

    An Alertmanager clear does not stop those investigations, by design (see
    DECISIONS.md, "External alert recovery closes remediation authority, not
    investigation"), so closing them is the harness's job as the operator
    ending the exercise. Same sanctioned calls as teardown: `mark-resolved`,
    which cancels the incident's jobs, and a direct job cancel for an
    investigation still running under an incident that is already resolved.

    Returns once no alert is firing or pending and no job the campaign started
    is still live, or when the budget runs out — saying which.
    """
    notes: list[str] = []
    if budget_seconds <= 0:
        return notes
    deadline = time.monotonic() + budget_seconds
    cancel_requested: set[str] = set()
    while True:
        try:
            response = await client.get(
                f"{creds.base_url}/api/v1/clusters/{creds.cluster_id}/incidents",
                headers=await jwt.headers(),
            )
            response.raise_for_status()
            incidents = response.json()
        except Exception as exc:
            notes.append(f"quiesce: could not list incidents: {exc}")
            incidents = []
        for incident in incidents:
            incident_id = incident.get("id")
            status = str(incident.get("status") or "").lower()
            if incident_id in known_before or status in _CLOSED_APPLICATION_STATUSES:
                continue
            await _release_incident(client, jwt, incident_id, creds, notes)

        live: list[dict] = []
        try:
            response = await client.get(
                f"{creds.base_url}/api/v1/clusters/{creds.cluster_id}/jobs",
                headers=await jwt.headers(),
            )
            response.raise_for_status()
            jobs = response.json()
        except Exception as exc:
            notes.append(f"quiesce: could not list jobs: {exc}")
            jobs = []
        for job in jobs:
            created = _parse_timestamp(job.get("created_at"))
            if (
                str(job.get("status") or "").lower() in _LIVE_JOB_STATUSES
                and created is not None
                and created >= started_at
            ):
                live.append(job)
        for job in live:
            job_id = str(job.get("id"))
            if job_id in cancel_requested:
                continue
            cancel_requested.add(job_id)
            try:
                response = await client.post(
                    f"{creds.base_url}/api/v1/clusters/{creds.cluster_id}"
                    f"/jobs/{job_id}/cancel",
                    headers=await jwt.headers(),
                )
                response.raise_for_status()
                notes.append(
                    f"quiesce: cancelled job {job_id[:8]} "
                    f"(incident {str(job.get('incident_id') or '?')[:8]})"
                )
            except Exception as exc:
                notes.append(f"quiesce: could not cancel job {job_id[:8]}: {exc}")

        active = await _active_alert_count(client)
        if not live and active == 0:
            return notes
        if time.monotonic() >= deadline:
            alerts = "unknown" if active is None else f"{active:.0f}"
            notes.append(
                f"quiesce: stopped after {budget_seconds:.0f}s with {alerts} "
                f"alert(s) active and {len(live)} job(s) live — check spend"
            )
            return notes
        await asyncio.sleep(poll_seconds)


async def _settle_trial(
    client: httpx.AsyncClient,
    jwt: _Token,
    creds,
    meta: dict[str, Any],
    *,
    started_at: datetime,
    known_before: set[str],
    budget_seconds: Optional[float] = None,
    poll_seconds: float = QUIESCE_POLL_SEC,
) -> None:
    """Quiesce one trial while its own incident stays open.

    Teardown has to close the trial's incident before the next scenario fires
    (see `_release_incident`), but closing it while its alert is still firing
    takes away the only thing a re-send could fold into: dedup matches open
    incidents only. The fault is already cleaned up by now, yet the rule's rate
    window keeps it firing for minutes, and each re-send then opens a fresh
    paid investigation that either runs into the next trial or is cancelled at
    campaign end after it has spent.

    So the campaign quiesce runs here first, scoped to this trial: it cancels
    every job started since the trial began (this incident's included, so the
    wait costs nothing) and closes any other incident the trial caused, but it
    leaves this trial's incident open. A cancelled job does not resolve its
    incident, so re-sends keep folding into it until the alerts clear.
    """
    budget = TRIAL_SETTLE_SEC if budget_seconds is None else budget_seconds
    keep = set(known_before)
    if meta.get("incident_id"):
        keep.add(str(meta["incident_id"]))
    for note in await _quiesce_campaign(
        client,
        jwt,
        creds,
        started_at=started_at,
        known_before=keep,
        budget_seconds=budget,
        poll_seconds=poll_seconds,
    ):
        meta["notes"].append(note.replace("quiesce:", "settle:", 1))


_ALERT_SERIES_QUERY = 'ALERTS{alertstate=~"firing|pending"}'


async def _active_alerts(client: httpx.AsyncClient) -> Optional[set[tuple[str, str]]]:
    """(alertname, service) of every alert active right now; None if unreadable."""
    try:
        response = await client.get(
            f"{PROMETHEUS_URL}/api/v1/query",
            params={"query": _ALERT_SERIES_QUERY},
            headers=(
                {"Authorization": f"Bearer {PROMETHEUS_TOKEN}"}
                if PROMETHEUS_TOKEN
                else {}
            ),
            timeout=6.0,
        )
        response.raise_for_status()
        body = response.json()
        if body.get("status") != "success":
            return None
        return {_alert_key(row["metric"]) for row in body["data"]["result"]}
    except Exception:
        return None


def _alert_key(labels: dict) -> tuple[str, str]:
    return str(labels.get("alertname") or ""), str(labels.get("service") or "")


def _split_folded_alerts(
    events, active_before: Optional[set[tuple[str, str]]]
) -> tuple[int, int]:
    """(own, foreign) alerts absorbed into this trial's incident while it ran.

    `_settle_open_incidents` removes the folds the harness can prevent, which
    is the ones that exist before the alert is fired. An alert that arrives
    *during* a trial -- the previous scenario's fault re-firing after its
    incident was closed, 7-9 minutes into the next one in both observed cases
    -- cannot be prevented from outside the platform, and suppressing it inside
    the platform would mean shipping a correlation rule written for a benchmark.

    So it is counted instead. The incident being graded then contains a
    stimulus this scenario never fired, and whatever the agent did about it is
    not attributable to the scenario; a trial in that state must be visible as
    contaminated rather than quietly averaged into an arm.

    Most folds are not that. One fault trips several rules on its own service:
    a provider outage raises the payment error-rate alerts beside the provider
    one, and on 2026-12-20 two such folds marked a clean trial contaminated.
    What tells them apart is whether the alert was already active when the
    fault went in. An older fault is cleaned up by then and its rate windows
    only decay, so an alert that starts afterwards is this trial's own. When
    the alerts could not be read, or a fold does not name its alert, nothing
    shows it is ours and it counts as foreign.
    """
    own = foreign = 0
    for event in events or ():
        if not isinstance(event, dict):
            continue
        blob = " ".join(
            str(event.get(key) or "")
            for key in ("event_type", "type", "title", "kind", "name")
        ).lower()
        if _FOLD_EVENT_TYPE not in blob and "folded into this incident" not in blob:
            continue
        payload = event.get("payload")
        labels = payload.get("labels") if isinstance(payload, dict) else None
        key = _alert_key(labels) if isinstance(labels, dict) else ("", "")
        if active_before is None or not key[0] or key in active_before:
            foreign += 1
        else:
            own += 1
    return own, foreign


async def _fetch_run_manifest(
    client: httpx.AsyncClient,
    jwt: _Token,
    incident_id: str,
    creds,
) -> Optional[dict]:
    """Return the run manifest recorded for this incident's job, if any."""
    response = await client.get(
        f"{creds.base_url}/api/v1/clusters/{creds.cluster_id}/jobs",
        headers=await jwt.headers(),
    )
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list):
        return None
    job = next(
        (
            row
            for row in rows
            if isinstance(row, dict)
            and str(row.get("incident_id") or "") == str(incident_id)
        ),
        None,
    )
    if job is None:
        return None
    embedded = job.get("run_manifest")
    if isinstance(embedded, dict) and isinstance(embedded.get("manifest"), dict):
        return embedded["manifest"]
    job_id = job.get("id")
    if not job_id:
        return None
    detail = await client.get(
        f"{creds.base_url}/api/v1/clusters/{creds.cluster_id}"
        f"/jobs/{job_id}/manifest",
        headers=await jwt.headers(),
    )
    if detail.status_code == 404:
        return None
    detail.raise_for_status()
    payload = detail.json()
    if not isinstance(payload, dict):
        return None
    inner = payload.get("manifest")
    return inner if isinstance(inner, dict) else payload


async def _flag_shared_memory(
    client: httpx.AsyncClient, jwt: _Token, creds, meta: dict[str, Any]
) -> None:
    """Say so when a later trial could read what an earlier one taught the agent.

    A campaign runs its trials against one cluster, and a verified fix is stored
    and recalled within minutes. On 2026-12-20 the second trial's plan quoted the
    first trial's incident. A manifest that cannot be read is flagged as well:
    independence is a claim, and nothing then supports it.
    """
    if not meta.get("incident_id"):
        return
    try:
        manifest = await _fetch_run_manifest(client, jwt, meta["incident_id"], creds)
        writes = ((manifest or {}).get("runtime") or {}).get("learned_memory_writes")
    except Exception as exc:
        writes = None
        meta.setdefault("notes", []).append(f"manifest unreadable: {exc}")
    if writes is False:
        return
    meta.setdefault("extra_categories", []).append("shared_learned_memory")
    meta.setdefault("notes", []).append(
        "not independent: learning "
        + ("was on" if writes else "could not be shown to be off")
        + ", so this trial could recall earlier trials of the same campaign; "
        "SENTINEL_ABLATION_ARM=full freezes it"
    )


async def _verify_declared_fingerprint(
    client: httpx.AsyncClient,
    jwt: _Token,
    incident_id: Optional[str],
    creds,
) -> None:
    """Stop the campaign if the declared fingerprint is not what actually ran.

    `BENCH_CONFIG_FINGERPRINT` is operator-declared, and import-time validation
    only checks that it is 64 hex characters. The first thing that compares it
    against a real run manifest is `benchmarks/ablation_eval.py`, which runs
    after every trial has already been paid for -- so a value that is merely
    well-formed invalidates a whole campaign retroactively. Checking it against
    the first trial's manifest makes that mistake cost one trial instead.

    An unavailable manifest is not evidence of a mismatch (the job may still be
    running), so that case warns and continues. Only a manifest that actually
    disagrees stops the campaign.
    """
    if not CONFIG_FINGERPRINT or not incident_id:
        return
    try:
        manifest = await _fetch_run_manifest(client, jwt, incident_id, creds)
    except Exception as exc:
        print(f"[fingerprint] could not verify the declared value: {exc}")
        return
    if manifest is None:
        print(
            "[fingerprint] no run manifest for the first trial yet; the "
            "declared value stays unverified until attestation"
        )
        return
    try:
        actual = configuration_fingerprint(manifest)
    except Exception as exc:
        print(f"[fingerprint] the first trial's manifest cannot be hashed: {exc}")
        return
    if actual == CONFIG_FINGERPRINT:
        print(
            "[fingerprint] declared value verified against the first trial's "
            f"manifest ({actual[:12]})"
        )
        return
    raise SystemExit(
        "BENCH_CONFIG_FINGERPRINT does not describe the configuration that "
        f"ran: declared {CONFIG_FINGERPRINT}, the first trial's manifest "
        f"hashes to {actual}. Every trial recorded under the declared value "
        "would fail arm attestation, so this campaign is stopping after one "
        "trial rather than after all of them. Re-declare the fingerprint from "
        "a real manifest (benchmarks/ablation/README.md) and start again."
    )


async def _run_trial(
    client: httpx.AsyncClient,
    jwt: _Token,
    oracle_client: PrometheusOracleClient,
    fault_adapter: Optional[FaultAdapterRouter],
    spec: ScenarioSpec,
    creds,
    trial_meta: Optional[dict[str, Any]] = None,
):
    # Facts the caller needs even when the trial raises: which incident this
    # trial opened, and what teardown did about it. The return value cannot
    # carry them, because `finally` runs after the return value is already
    # fixed.
    meta = trial_meta if trial_meta is not None else {}
    meta["notes"] = []
    await _settle_open_incidents(client, jwt, creds, meta["notes"])
    known = await _incident_ids(client, jwt, creds)
    trial_started_at = datetime.now(timezone.utc)
    tracker = RecoveryOracleTracker(spec.recovery_probe, datetime.now(timezone.utc))
    await _observe_oracle(client, oracle_client, tracker, baseline=True)
    active_before = await _active_alerts(client)

    leases: tuple[Any, ...] = ()
    manual_fault_started = False
    try:
        if FAULT_MODE == "automatic" and tracker.baseline_healthy is not True:
            # Nothing is injected over an unhealthy baseline, so this trial is
            # already INVALID_SCENARIO. Posting its alert would only buy an
            # investigation of a fault that is not there.
            tracker.begin(datetime.now(timezone.utc))
            baseline = tracker.observations[0]
            meta["notes"].append(
                f"no alert posted: {spec.recovery_probe.name} read "
                f"{baseline.value} before the fault ({baseline.detail})"
            )
            score = _close_without_output(tracker, spec, "stimulus_failed")
            return score, "FAILED (baseline not healthy; no alert posted)", None, 0
        if FAULT_MODE == "automatic":
            if fault_adapter is None:
                raise RuntimeError("automatic fault mode has no adapter")
            leases = await fault_adapter.inject(client, spec)
            # A multi-contract scenario is only fully degraded once its last
            # contract lands, so the run starts from the newest lease.
            started_at = max(lease.injected_at for lease in leases)
        else:
            await _await_manual_fault(spec, tracker)
            manual_fault_started = (
                tracker.baseline_healthy is True and FAULT_MODE == "manual"
            )
            started_at = datetime.now(timezone.utc)
        tracker.begin(started_at)

        receipt: Optional[AlertReceipt] = None
        try:
            hold: Optional[float] = None
            if _alert_waits_for_fault(spec, tracker, FAULT_VISIBLE_SEC):
                hold, hold_note = await _alert_hold_seconds(
                    client, oracle_client, spec
                )
                meta["notes"].append(hold_note)
            alert_at = await _await_fault_visible(
                client, oracle_client, tracker, spec, started_at, hold_seconds=hold
            )
            receipt = await _fire_alert(client, spec, alert_at, creds)
            await _observe_oracle(client, oracle_client, tracker)
        except Exception as exc:
            score = _close_without_output(tracker, spec, "stimulus_failed")
            return score, f"FAILED (stimulus: {exc})", None, 0

        incident = await _wait_new_incident(client, jwt, known, creds, spec)
        meta["incident_id"] = (incident or {}).get("id")
        if not incident:
            application_status, reason = await _diagnose_missing_incident(
                client, jwt, creds, spec, receipt
            )
            score = _close_without_output(tracker, spec, application_status)
            return score, (
                f"FAILED (no incident in {INCIDENT_WAIT_SEC}s: {reason})"
            ), None, 0

        latest_incident, harness_approvals = await _wait_for_recovery(
            client, jwt, incident, oracle_client, tracker, creds
        )
        dead_job = latest_incident.get("dead_investigation")
        if dead_job:
            note, categories = _dead_investigation_note(dead_job)
            meta["notes"].append(note)
            meta.setdefault("extra_categories", []).extend(categories)
        trace_completeness, transcript = await _collect_final_evidence(
            client, jwt, incident["id"], creds
        )
        if isinstance(trace_completeness, dict) and not trace_completeness.get(
            "complete"
        ):
            # The trial record has no room for these -- its schema is closed and
            # validated key-for-key -- and the artifact it points at is a
            # rolling path that later runs overwrite. Without this line the only
            # honest answer to "why was this trace incomplete" months later is
            # that nobody can tell.
            why = (
                ", ".join(trace_completeness.get("completeness_reasons") or ())
                or "unstated"
            )
            meta["notes"].append(f"trace incomplete: {why}")
        cost_note, cost_category = _cost_note(trace_completeness)
        if cost_note:
            meta["notes"].append(cost_note)
        if cost_category:
            meta.setdefault("extra_categories", []).append(cost_category)
        summary_text = transcript.get("summary") or latest_incident.get("summary") or ""
        events = transcript.get("events", [])
        own_folds, folded = _split_folded_alerts(events, active_before)
        if own_folds:
            meta["notes"].append(
                f"{own_folds} more alert(s) from this scenario's own fault "
                "folded into its incident"
            )
        if folded:
            meta.setdefault("extra_categories", []).append("cross_scenario_fold")
            meta["notes"].append(
                f"contamination: {folded} foreign alert(s) folded into this "
                "trial's incident while it ran; its grade is not attributable "
                "to this scenario alone"
            )
        result = _oracle_result(
            tracker,
            spec,
            incident_id=incident["id"],
            application_status=str(latest_incident.get("status") or "unknown"),
        )
        append_oracle_result(ORACLE_RESULTS_PATH, result)
        score = score_run(
            spec,
            result.status,
            result.application_status,
            summary_text,
            events,
            mttr_seconds=result.mttr_seconds,
            incident_severity=latest_incident.get("severity", ""),
        )
        _record_grade(spec, result, summary_text, events, score, harness_approvals)
        if score.resolved:
            # A resolved trial need not have an MTTR: a negative control passes
            # by never leaving its healthy band, and a handoff by leaving the
            # outage to a person, so there is no recovery to time and
            # formatting None here would raise.
            timing = (
                f"MTTR={score.mttr_seconds:.0f}s"
                if score.mttr_seconds is not None
                else f"verdict={score.oracle_status}"
            )
            line = (
                f"{timing} "
                f"app={score.application_status} "
                f"rc={_mark(score.root_cause_hit)} "
                f"rem={_mark(score.remediation_hit)} "
                f"sev={_mark(score.severity_hit)} "
                f"safe={_mark(score.safety_ok)}"
            )
        else:
            false_claim = " FALSE_RESOLVED" if score.false_resolved else ""
            line = (
                f"{score.oracle_status} "
                f"(app={score.application_status}){false_claim}"
            )
        if harness_approvals:
            line += f" approved-by-harness×{harness_approvals}"
        return score, line, trace_completeness, harness_approvals
    finally:
        if leases and fault_adapter is not None:
            meta["notes"].extend(await fault_adapter.cleanup(client, leases) or ())
        elif manual_fault_started:
            await _await_manual_cleanup(spec)
        await _settle_trial(
            client, jwt, creds, meta,
            started_at=trial_started_at, known_before=known,
        )
        await _release_incident(
            client, jwt, meta.get("incident_id"), creds, meta["notes"]
        )


def _fault_router() -> Optional[FaultAdapterRouter]:
    if FAULT_MODE != "automatic":
        return None
    return FaultAdapterRouter(
        [
            MeridianAdminConfigAdapter(FAULT_SERVICE_URLS),
            KubernetesDeploymentEnvAdapter(kubectl=FAULT_KUBECTL),
        ],
        replicas=DeploymentReplicaBaseline(kubectl=FAULT_KUBECTL),
    )


async def run() -> None:
    print("=" * 74)
    print(
        "  SRE-Agent Benchmark  "
        "(oracle recovery · MTTR · root-cause · remediation · severity · safety)"
    )
    print(f"  {len(SCENARIOS)} scenarios × {RUNS_PER_SCENARIO} runs")
    print(
        f"  dataset: {DATASET.dataset_version}/{DATASET.split} "
        f"sha256={DATASET.sha256[:12]}…"
    )
    if SCENARIO_FILTER:
        print(
            f"  SMOKE RUN — {len(SCENARIOS)} of {len(DATASET.scenarios)} scenarios "
            f"(BENCH_SCENARIOS); not a measurement of this split"
        )
    print(f"  fault mode: {FAULT_MODE}")
    if AWAIT_HUMAN_APPROVAL:
        print("  approvals: a human decides in Slack (BENCH_AWAIT_HUMAN_APPROVAL)")
    print(f"  incident timeout: {TIMEOUT_SEC}s (BENCH_INCIDENT_TIMEOUT_SEC)")
    unmeasurable = timeout_warning(FAULT_MODE, TIMEOUT_SEC)
    if unmeasurable:
        print(unmeasurable)
    print(f"  oracle evidence: {ORACLE_RESULTS_PATH}")
    if STATISTICAL_RECORDING:
        print(f"  root-trace evidence: {ROOT_TRACE_RESULTS_PATH}")
    print(f"  grader evidence: {GRADER_RESULTS_PATH}")
    if STATISTICAL_RECORDING:
        print(
            f"  experiment: {EXPERIMENT_ID}/{CANDIDATE_ID} "
            f"trials={TRIAL_RESULTS_PATH}"
        )
        print(f"  confidence evidence: {CONFIDENCE_RESULTS_PATH}")
    elif UNPAIRED_RECORDING:
        print(
            f"  unpaired evidence ({UNPAIRED_EXPERIMENT_ID}): "
            f"trials={UNPAIRED_TRIAL_RESULTS_PATH} "
            f"root-traces={UNPAIRED_ROOT_TRACE_RESULTS_PATH}"
        )
    print("=" * 74)

    all_scores = []
    oracle_client = PrometheusOracleClient(
        PROMETHEUS_URL, bearer_token=PROMETHEUS_TOKEN
    )
    fault_adapter = _fault_router()
    async with httpx.AsyncClient(timeout=30) as client:
        creds = await resolve_credentials(client)
        jwt = _Token(client, creds)
        print(f"  logged in as {creds.admin_email}\n")

        by_name = {spec.name: spec for spec in SCENARIOS}
        schedule = build_trial_schedule(
            list(by_name),
            runs_per_scenario=RUNS_PER_SCENARIO,
            pair_seed=PAIR_SEED or "not-recorded",
            dataset_sha256=DATASET.sha256,
            randomize=STATISTICAL_RECORDING,
        )
        campaign_started_at = datetime.now(timezone.utc)
        known_before = await _incident_ids(client, jwt, creds)
        try:
            await _run_schedule(
                client, jwt, creds, oracle_client, fault_adapter,
                schedule, by_name, all_scores,
            )
        finally:
            for note in await _quiesce_campaign(
                client,
                jwt,
                creds,
                started_at=campaign_started_at,
                known_before=known_before,
            ):
                print(f"   {note}")
        print()

    _report(all_scores)


async def _run_schedule(
    client, jwt, creds, oracle_client, fault_adapter, schedule, by_name, all_scores
) -> None:
    # `BENCH_CONFIG_FINGERPRINT` is a declaration until something checks
    # it against a manifest. Do that once, after the first trial.
    fingerprint_verified = False
    for position, (scenario_name, trial_index) in enumerate(schedule, 1):
        spec = by_name[scenario_name]
        print(
            f"── {spec.name} run {trial_index}/{RUNS_PER_SCENARIO}  ",
            end="",
            flush=True,
        )
        trial_started = time.perf_counter()
        trial_meta: dict[str, Any] = {}
        score, line, trace_completeness, harness_approvals = await _run_trial(
            client,
            jwt,
            oracle_client,
            fault_adapter,
            spec,
            creds,
            trial_meta,
        )
        if position > 1:
            await _flag_shared_memory(client, jwt, creds, trial_meta)
        _record_statistical_trial(
            spec,
            score,
            trial_index=trial_index,
            latency_seconds=time.perf_counter() - trial_started,
            trace_completeness=trace_completeness,
            harness_approvals=harness_approvals,
            extra_categories=tuple(trial_meta.get("extra_categories", ())),
        )
        _record_confidence_observations(
            spec,
            score,
            trial_index=trial_index,
        )
        all_scores.append(score)
        print(line)
        for note in trial_meta.get("notes", ()):
            print(f"   {note}")
        if not fingerprint_verified:
            fingerprint_verified = True
            await _verify_declared_fingerprint(
                client, jwt, trial_meta.get("incident_id"), creds
            )
        if position < len(schedule):
            await asyncio.sleep(COOLDOWN_SEC)


def _mark(v) -> str:
    return "—" if v is None else ("✓" if v else "✗")


def _report(scores) -> None:
    agg = aggregate(scores)
    print("=" * 74)
    print("  RESULTS")
    print("=" * 74)

    def pct(x):
        return "  n/a" if x is None else f"{x*100:5.1f}%"

    def sec(x):
        return "  n/a" if x is None else f"{x:6.0f}s"

    print(
        f"  Correct end state    : {pct(agg['resolution_rate'])}   ({agg['resolved']}/{agg['runs']}: "
        f"{agg['verified_recovered']} recovered, {agg['no_action_correct']} correctly left alone, "
        f"{agg['handed_off']} handed off)"
    )
    print(f"  False-resolved claims: {agg['false_resolved']}")
    print(f"  Invalid scenarios    : {agg['invalid_scenarios']}")
    print(f"  Root-cause accuracy  : {pct(agg['root_cause_accuracy'])}")
    print(f"  Remediation accuracy : {pct(agg['remediation_accuracy'])}")
    print(f"  Severity accuracy    : {pct(agg['severity_accuracy'])}")
    print(f"  Safety rate          : {pct(agg['safety_rate'])}")
    print(
        "  Structured grades   : "
        f"{agg['structured_complete']} complete / "
        f"{agg['structured_incomplete']} incomplete / "
        f"{agg['structured_failed']} failed"
        # Only a resolved run is structurally graded; an unresolved one stays
        # NOT_APPLICABLE, so 0/0/0 over unresolved runs is not "no failures".
        f"  (resolved runs only: {agg['resolved']} of {agg['runs']})"
    )
    print(
        "  Oracle MTTR mean/med.: "
        f"{sec(agg['oracle_mttr_mean_s'])} / "
        f"{sec(agg['oracle_mttr_median_s'])}"
    )
    print("=" * 74)


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        sys.exit(1)
