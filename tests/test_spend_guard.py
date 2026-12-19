#!/usr/bin/env python3
"""Spend rails: every model call metered, capped, and stoppable without the API.

Two paid Act 1 rehearsals each opened a second paid investigation off a
cascade alert after the trial had ended, and the only way to stop it was to
stop the API. These tests hold the four rails that replace that:

* a call that would cross the incident's cap is refused before it is sent,
  and the investigation it belongs to stops for good, with its spend shown;
* the same for the UTC day's cap, across incidents;
* a kill switch refuses every model call and stops the worker claiming jobs;
* the ledger failing closed: a call nobody can meter is a call nobody makes.

The grouped-alert rail, which keeps the cascade from opening paid
investigations in the first place, is in `test_incident_fold.py`.
"""

from __future__ import annotations

import asyncio
import gc
import inspect
import json
import uuid
import warnings
from types import SimpleNamespace

import pytest

from backend import models
from sre_agent import agent_runtime, model_accounting, spend_guard
from sre_agent.spend_guard import (
    DAILY_CAP,
    HALTED,
    INCIDENT_CAP,
    LEDGER_UNAVAILABLE,
    SpendGuardCallback,
    SpendRefused,
)

MODEL = "claude-sonnet-4-5"
# claude-sonnet-4-5 in the pinned price table: $3/MTok input, $6/MTok for a
# 1h cache write, $15/MTok output.
SONNET_WORST_INPUT = 6e-06
SONNET_OUTPUT = 1.5e-05


@pytest.fixture
def ledger(_spend_ledger):
    return _spend_ledger


def _caps(monkeypatch, *, incident="off", daily="off"):
    monkeypatch.setenv(spend_guard.CAP_INCIDENT_ENV, str(incident))
    monkeypatch.setenv(spend_guard.CAP_DAILY_ENV, str(daily))


def _metadata(incident_id="incident-1", trace="trace-1"):
    return {"incident_id": incident_id, "root_trace_id": trace}


def _start(guard, run_id, *, incident_id="incident-1", trace="trace-1", max_tokens=1000):
    guard.on_chat_model_start(
        {},
        [["what is wrong with checkout?"]],
        run_id=run_id,
        metadata=_metadata(incident_id, trace),
        invocation_params={"model": MODEL, "max_tokens": max_tokens},
    )


def _response(*, cost=None, input_tokens=10, output_tokens=4, usage=True):
    response_metadata = {"model_name": MODEL}
    if cost is not None:
        response_metadata["response_cost"] = cost
    message = SimpleNamespace(
        usage_metadata=(
            {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
            }
            if usage
            else None
        ),
        response_metadata=response_metadata,
    )
    return SimpleNamespace(llm_output={}, generations=[[SimpleNamespace(message=message)]])


def _today(ledger, incident_id="incident-1"):
    return ledger.reading(day=spend_guard.utc_day(), incident_id=incident_id)


# ---------------------------------------------------------------------------
# The worst case
# ---------------------------------------------------------------------------

def test_input_is_reserved_at_the_dearest_rate_it_can_be_billed_at():
    """A 1h cache write is 2x base input. A call can cost less than its
    reservation, never more, so the cap holds before the bill arrives."""
    micros, pricing = spend_guard.worst_case_micros(MODEL, 1000, 500)
    assert micros == round((1000 * SONNET_WORST_INPUT + 500 * SONNET_OUTPUT) * 1e6)
    assert pricing["priced_by"] == "price_table"


def test_a_provider_qualified_name_prices_the_same():
    assert (
        spend_guard.worst_case_micros(f"anthropic/{MODEL}", 1000, 500)[0]
        == spend_guard.worst_case_micros(MODEL, 1000, 500)[0]
    )


def test_a_current_generation_model_is_reserved_at_its_own_tokenizer():
    """Claude 4.7+ spends ~1.35x the tokens cl100k_base counts for the same
    text. Unscaled, a Sonnet 5 call could cost more than its reservation."""
    micros, pricing = spend_guard.worst_case_micros("claude-sonnet-5", 1000, 500)
    assert pricing["counted_input_tokens"] == 1000
    assert pricing["tokenizer_ratio"] == 1.35
    assert pricing["input_tokens"] == 1350
    assert micros == round(
        (1350 * pricing["input_rate"] + 500 * pricing["output_rate"]) * 1e6
    )
    # The older tokenizer is counted as is.
    assert spend_guard.worst_case_micros(MODEL, 1000, 500)[1]["input_tokens"] == 1000


def test_an_unpriced_model_is_reserved_as_the_dearest_tier(monkeypatch):
    monkeypatch.delenv(spend_guard.FALLBACK_INPUT_ENV, raising=False)
    monkeypatch.delenv(spend_guard.FALLBACK_OUTPUT_ENV, raising=False)
    micros, pricing = spend_guard.worst_case_micros("someone/unlisted-model", 1000, 500)
    assert micros == round((1000 * 30 + 500 * 75))  # $30 / $75 per MTok
    assert pricing["priced_by"] == "fallback"


def test_the_reservation_counts_bound_tool_schemas():
    """Tool schemas ride along with every request and are billed as input."""
    tools = [{"name": f"tool_{i}", "description": "x" * 400} for i in range(10)]
    bare = spend_guard._input_tokens([["hi"]], {})
    with_tools = spend_guard._input_tokens([["hi"]], {"tools": tools})
    assert with_tools > bare + 500


def test_the_reservation_applies_the_tokenizer_ratio_once():
    """Context budgets count in the dearest tokenizer; the reservation counts in
    cl100k_base units and scales by the called model's own ratio, not both."""
    from sre_agent import context_compaction

    batch = [{"role": "user", "content": "x" * 4000}]
    counted = spend_guard._input_tokens([batch], {})
    assert counted == context_compaction.messages_tokens(batch, tokenizer_ratio=1.0)
    assert counted < context_compaction.messages_tokens(batch)


def test_a_typo_in_a_cap_never_turns_the_rail_off(monkeypatch):
    monkeypatch.setenv(spend_guard.CAP_INCIDENT_ENV, "3,00")
    monkeypatch.setenv(spend_guard.CAP_DAILY_ENV, "off")
    caps = spend_guard.spend_caps()
    assert caps.incident_micros == 3_000_000, "an unreadable cap falls back to the default"
    assert caps.daily_micros is None, "only an explicit `off` disables a cap"


# ---------------------------------------------------------------------------
# The incident cap, mid-investigation
# ---------------------------------------------------------------------------

def test_the_call_that_would_cross_the_incident_cap_is_refused(ledger, monkeypatch):
    """The first call is admitted and settles at what it actually cost; the
    second could cost more than the cap has left, so it is never sent."""
    _caps(monkeypatch, incident="0.05")
    guard = SpendGuardCallback(model=MODEL)

    _start(guard, "call-1")
    guard.on_llm_end(_response(cost=0.04), run_id="call-1")
    assert _today(ledger)["incident_micros"] == 40_000

    with pytest.raises(SpendRefused) as refused:
        _start(guard, "call-2")

    refusal = refused.value
    assert refusal.reason == INCIDENT_CAP
    assert refusal.incident_micros == 40_000
    assert refusal.incident_calls == 1
    assert refusal.requested_micros > 10_000, "1000 output tokens alone is $0.015"
    # The refused call is not counted, and nothing is held for it.
    reading = _today(ledger)
    assert reading["incident_micros"] == 40_000
    assert reading["incident_calls"] == 1
    assert reading["day_refused"] == 1
    summary = refusal.summary()
    assert summary["incident_spent_usd"] == 0.04
    assert summary["incident_cap_usd"] == 0.05


def test_a_call_settles_to_its_derived_cost_when_the_provider_names_none(
    ledger, monkeypatch
):
    _caps(monkeypatch, incident="1.00")
    guard = SpendGuardCallback(model=MODEL)
    _start(guard, "call-1")
    guard.on_llm_end(_response(input_tokens=1000, output_tokens=100), run_id="call-1")
    # 1000 * $3/MTok + 100 * $15/MTok = $0.0045
    assert _today(ledger)["incident_micros"] == 4_500


def test_a_call_with_no_usage_keeps_its_worst_case(ledger, monkeypatch):
    """No usage, no price: the worst case is the only honest number."""
    _caps(monkeypatch, incident="1.00")
    guard = SpendGuardCallback(model=MODEL)
    _start(guard, "call-1")
    reserved = _today(ledger)["incident_micros"]
    guard.on_llm_end(_response(usage=False), run_id="call-1")
    assert reserved > 0
    assert _today(ledger)["incident_micros"] == reserved


def test_an_error_response_is_released_but_a_timeout_is_not(ledger, monkeypatch):
    """A provider error is not billed. A timeout is the client giving up: the
    provider may have finished, and billed, the request."""
    _caps(monkeypatch, incident="1.00")
    guard = SpendGuardCallback(model=MODEL)

    _start(guard, "call-1")
    guard.on_llm_error(ValueError("400 invalid request"), run_id="call-1")
    assert _today(ledger)["incident_micros"] == 0

    _start(guard, "call-2")
    reserved = _today(ledger)["incident_micros"]
    guard.on_llm_error(asyncio.TimeoutError(), run_id="call-2")
    assert _today(ledger)["incident_micros"] == reserved > 0


def test_settling_never_raises_into_a_call_that_was_already_paid_for(monkeypatch):
    """`raise_error` applies to the end callbacks too, so a settle failure
    would reach the caller as if the call itself had failed."""
    _caps(monkeypatch, incident="1.00")
    guard = SpendGuardCallback(model=MODEL)
    _start(guard, "call-1")

    class Broken(spend_guard.InMemorySpendLedger):
        def _incr(self, deltas):
            raise spend_guard.LedgerUnavailable("redis went away")

    spend_guard.use_ledger(Broken())
    guard.on_llm_end(_response(cost=0.01), run_id="call-1")  # no exception


def test_a_refusal_survives_a_node_that_swallows_it(ledger, monkeypatch):
    """Specialist nodes catch every exception. The refusal is recorded by
    run, so the runner still sees it between steps."""
    _caps(monkeypatch, incident="0.000001")
    guard = SpendGuardCallback(model=MODEL)
    try:
        _start(guard, "call-1", trace="trace-swallowed")
    except Exception:
        pass  # what a broad `except` in a node does

    with pytest.raises(SpendRefused):
        agent_runtime._raise_if_spend_refused(
            root_trace_id="trace-swallowed", incident_id="incident-1"
        )
    # Handled once: the next step does not raise it again.
    agent_runtime._raise_if_spend_refused(
        root_trace_id="trace-swallowed", incident_id="incident-1"
    )


def test_a_refusal_ends_a_real_graph_before_its_next_node(ledger, monkeypatch, tmp_path):
    """End to end through LangChain and LangGraph: the refusal propagates out
    of `ainvoke`, a node swallows it, and the runner's between-step check
    stops the graph before the node that would act on the non-answer."""
    fake_models = pytest.importorskip("langchain_core.language_models.fake_chat_models")
    graph_module = pytest.importorskip("langgraph.graph")
    from typing import TypedDict

    _caps(monkeypatch, incident="0.000001")
    monkeypatch.setenv("MODEL_ACCOUNTING_PATH", str(tmp_path / "calls.jsonl"))
    llm = fake_models.FakeListChatModel(responses=["the database is down"])
    model_accounting.instrument_llm(
        llm,
        task_type="planning",
        tier="strong",
        requested_provider="anthropic",
        requested_model=MODEL,
        fallback_allowed=False,
    )

    class State(TypedDict, total=False):
        diagnosis: str
        acted: bool

    async def diagnose(state, config):
        try:
            answer = await llm.ainvoke("why?", config=config)
            return {"diagnosis": answer.content}
        except Exception as exc:
            return {"diagnosis": f"model failed: {type(exc).__name__}"}

    async def act(state):
        return {"acted": True}

    builder = graph_module.StateGraph(State)
    builder.add_node("diagnose", diagnose)
    builder.add_node("act", act)
    builder.add_edge(graph_module.START, "diagnose")
    builder.add_edge("diagnose", "act")
    builder.add_edge("act", graph_module.END)
    graph = builder.compile()

    trace = f"trace-{uuid.uuid4()}"
    seen = []

    async def run():
        async for event in graph.astream(
            {}, config={"metadata": {"incident_id": "incident-g", "root_trace_id": trace}}
        ):
            seen.extend(event)
            agent_runtime._raise_if_spend_refused(
                root_trace_id=trace, incident_id="incident-g"
            )

    # LangChain creates the non-inline handlers' coroutines before awaiting the
    # inline guard; when the guard refuses, the accounting handler's is
    # dropped unawaited. That is the proof it never ran, not a fault. The
    # refusal's traceback holds that frame, so it is let go before collecting.
    reason = None
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", "coroutine 'ahandle_event' was never awaited")
        try:
            asyncio.run(run())
        except SpendRefused as exc:
            reason = exc.reason
        gc.collect()

    assert reason == INCIDENT_CAP
    assert seen == ["diagnose"], "the node after a refused call must not run"
    assert llm.i == 0, "the refused call never reached the model"
    recorded = [
        record
        for record in model_accounting.get_model_accounting_recorder().records()
        if (record.get("trace") or {}).get("root_trace_id") == trace
    ]
    assert recorded == [], "the guard runs first, so nothing reached accounting"


def test_the_refusal_behind_a_failure_is_found_whatever_was_raised(monkeypatch):
    refusal = _refusal(INCIDENT_CAP)
    spend_guard._remember_refusal(_metadata(trace="trace-x"), refusal)

    found = agent_runtime._spend_refusal_behind(
        KeyError("diagnosis"), root_trace_id="trace-x", incident_id="incident-1"
    )
    assert found is refusal
    assert (
        agent_runtime._spend_refusal_behind(
            RuntimeError("provider down"), root_trace_id="trace-x", incident_id="incident-1"
        )
        is None
    ), "an ordinary failure is not a spend failure"


def test_a_stale_refusal_is_cleared_before_a_run_starts():
    """A refusal left by an earlier run of the incident (say, a halt since
    lifted) is not this run's: the runner clears it before streaming."""
    source = inspect.getsource(agent_runtime._run_graph_impl)
    clear = source.index("take_spend_refusal(root_trace_id=root_trace_id")
    stream = source.index("agent_graph.astream(")
    check = source.index("_raise_if_spend_refused(")
    assert clear < stream < check


def test_the_runner_escalates_a_refusal_instead_of_retrying_it():
    """Wired, not just available: the failure path finds the refusal, fails
    the job without a retry, and posts the spend escalation."""
    source = inspect.getsource(agent_runtime._run_graph_impl)
    assert "_spend_refusal_behind(" in source
    assert "retryable=spend_refusal is None" in source
    assert "escalation_text(spend_refusal)" in source
    assert '"source": "spend_guard"' in source


# ---------------------------------------------------------------------------
# Terminal: no retry, and the on-call sees the spend
# ---------------------------------------------------------------------------

def _refusal(reason, **overrides):
    values = dict(
        incident_id="incident-1",
        day="2026-10-19",
        requested_micros=61_500,
        incident_micros=2_960_000,
        incident_calls=37,
        day_micros=7_250_000,
        caps=spend_guard.SpendCaps(incident_micros=3_000_000, daily_micros=20_000_000),
        model=MODEL,
    )
    values.update(overrides)
    return SpendRefused(reason, **values)


def test_the_escalation_shows_the_spend_and_the_way_out():
    text = spend_guard.escalation_text(_refusal(INCIDENT_CAP))
    assert "$2.96" in text and "37 model call(s)" in text and "$3.00" in text
    assert "$7.25" in text and "$20.00 daily cap" in text
    assert "will not retry" in text
    assert "mark resolved" in text


def test_the_daily_escalation_says_when_spend_resumes():
    text = spend_guard.escalation_text(_refusal(DAILY_CAP))
    assert "00:00 UTC" in text
    assert "SPEND_CAP_DAILY_USD" in text


def test_a_halt_escalation_names_the_reason_and_the_resume():
    text = spend_guard.escalation_text(
        _refusal(HALTED, halt={"reason": "runaway cascade", "actor": "jk"})
    )
    assert "runaway cascade" in text
    assert "spend_guard resume" in text


class _JobSession:
    """`db.get` and the `select` in `fail_job` share one row, as in SQLAlchemy."""

    def __init__(self, job):
        self._job = job

    async def get(self, _model, _pk):
        return self._job

    async def execute(self, _stmt):
        job = self._job
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: job))

    async def commit(self):
        return None

    async def refresh(self, _obj):
        return None


def _running_job(attempt_count=1):
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    return models.Job(
        id=uuid.uuid4(),
        cluster_id=uuid.uuid4(),
        incident_id=uuid.uuid4(),
        job_type=models.JobType.INVESTIGATION,
        status=models.JobStatus.RUNNING,
        payload="{}",
        attempt_count=attempt_count,
        max_attempts=3,
        lease_owner="worker-a",
        lease_expires_at=now,
        heartbeat_at=now,
        cancel_requested_at=None,
        created_at=now,
        started_at=now,
        completed_at=None,
    )


def test_a_spend_refusal_fails_the_job_without_a_retry():
    """Attempt 1 of 3 would normally go back on the queue. A retry would be
    refused at its first model call, after burning an attempt and a slot."""
    job = _running_job(attempt_count=1)
    detail = json.dumps({"spend": _refusal(INCIDENT_CAP).summary()})

    terminal = asyncio.run(
        agent_runtime.record_investigation_job_failure(
            _JobSession(job), job.id, detail, retryable=False
        )
    )

    assert terminal is True, "terminal, so the on-call is told now"
    assert job.status == models.JobStatus.FAILED
    assert job.completed_at is not None
    assert json.loads(job.last_error)["spend"]["incident_spent_usd"] == 2.96


def test_an_ordinary_failure_still_retries():
    job = _running_job(attempt_count=1)
    terminal = asyncio.run(
        agent_runtime.record_investigation_job_failure(_JobSession(job), job.id, "{}")
    )
    assert terminal is False
    assert job.status == models.JobStatus.PENDING


# ---------------------------------------------------------------------------
# The daily cap, across incidents
# ---------------------------------------------------------------------------

def test_the_daily_cap_spans_incidents(ledger, monkeypatch):
    """Each incident is well inside its own cap; together they exhaust the day."""
    _caps(monkeypatch, incident="1.00", daily="0.10")
    guard = SpendGuardCallback(model=MODEL)

    for index in range(2):
        _start(guard, f"call-{index}", incident_id=f"incident-{index}", trace=f"t-{index}")
        guard.on_llm_end(_response(cost=0.045), run_id=f"call-{index}")

    with pytest.raises(SpendRefused) as refused:
        _start(guard, "call-3", incident_id="incident-3", trace="t-3")

    assert refused.value.reason == DAILY_CAP
    assert refused.value.day_micros == 90_000
    assert refused.value.incident_micros == 0, "the new incident had spent nothing"
    assert _today(ledger, "incident-3")["incident_calls"] == 0


def test_an_unattributed_call_still_counts_against_the_day(ledger, monkeypatch):
    """No incident id (a chat question, a summary): the day still pays."""
    _caps(monkeypatch, incident="0.000001", daily="1.00")
    guard = SpendGuardCallback(model=MODEL)
    guard.on_chat_model_start(
        {}, [["hello"]], run_id="call-1", metadata={}, invocation_params={"model": MODEL}
    )
    guard.on_llm_end(_response(cost=0.02), run_id="call-1")
    assert _today(ledger, None)["day_micros"] == 20_000


def test_the_daily_cap_resets_with_the_utc_day(ledger, monkeypatch):
    _caps(monkeypatch, daily="0.05")
    guard = SpendGuardCallback(model=MODEL)
    monkeypatch.setattr(spend_guard, "utc_day", lambda now=None: "2026-10-18")
    _start(guard, "call-1")
    guard.on_llm_end(_response(cost=0.049), run_id="call-1")
    with pytest.raises(SpendRefused):
        _start(guard, "call-2")

    monkeypatch.setattr(spend_guard, "utc_day", lambda now=None: "2026-10-19")
    _start(guard, "call-3")  # a new day, a new budget


# ---------------------------------------------------------------------------
# The kill switch
# ---------------------------------------------------------------------------

def test_a_halt_refuses_every_model_call(ledger, monkeypatch):
    _caps(monkeypatch)  # no caps at all: the halt alone refuses
    ledger.halt(reason="runaway cascade", actor="test")
    guard = SpendGuardCallback(model=MODEL)

    with pytest.raises(SpendRefused) as refused:
        _start(guard, "call-1")

    assert refused.value.reason == HALTED
    assert refused.value.halt["reason"] == "runaway cascade"
    assert _today(ledger)["day_calls"] == 0

    ledger.resume()
    _start(guard, "call-2")


def test_the_cli_halts_reports_and_resumes(ledger, capsys):
    assert spend_guard.main(["halt", "--reason", "trial over", "--actor", "jk"]) == 0
    assert json.loads(capsys.readouterr().out)["halted"]["reason"] == "trial over"
    assert spend_guard.investigations_halted()["reason"] == "trial over"

    assert spend_guard.main(["status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["halted"]["actor"] == "jk"

    assert spend_guard.main(["resume"]) == 0
    assert spend_guard.investigations_halted() is None


def test_a_halted_worker_claims_nothing_and_the_api_stays_up(monkeypatch, ledger):
    """The worker keeps looping, and claims nothing, until the halt lifts.
    Queued jobs stay PENDING and run after `resume`."""
    from sre_agent import job_worker

    ledger.halt(reason="trial over", actor="test")
    claims = []

    async def claim_jobs(*_args, **_kwargs):
        claims.append(1)
        job_worker._STOP.set()  # one claim after the resume is the proof
        return []

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

    class _Admission:
        def stats(self):
            return {"available": 1}

    from sre_agent import concurrency

    monkeypatch.setattr(job_worker, "claim_jobs", claim_jobs)
    monkeypatch.setattr(job_worker.database, "AsyncSessionLocal", lambda: _Session())
    monkeypatch.setattr(concurrency, "get_admission_controller", lambda: _Admission())
    monkeypatch.setattr(job_worker, "_poll_interval", lambda: 0.01)

    async def run():
        # Its own stop event: the module's is bound to whichever loop used it.
        monkeypatch.setattr(job_worker, "_STOP", asyncio.Event())
        task = asyncio.create_task(job_worker.worker_loop("worker-test"))
        await asyncio.sleep(0.1)
        assert claims == [], "a halted worker must not claim"
        ledger.resume()
        await asyncio.wait_for(task, timeout=2)

    asyncio.run(run())
    assert claims == [1], "claiming resumes once the halt lifts"


# ---------------------------------------------------------------------------
# Fail closed
# ---------------------------------------------------------------------------

class _FakeRedis:
    """Enough redis-py for the ledger: MULTI/EXEC INCRBY, GET, SET, DELETE."""

    def __init__(self):
        self.values = {}
        self.ttls = {}
        self.down = False
        self.transactions = []

    def _check(self):
        if self.down:
            raise ConnectionError("Error 61 connecting to redis:6379")

    def pipeline(self, transaction=True):
        self.transactions.append(transaction)
        return _FakePipeline(self)

    def get(self, key):
        self._check()
        return self.values.get(key)

    def set(self, key, value):
        self._check()
        self.values[key] = value

    def delete(self, key):
        self._check()
        self.values.pop(key, None)


class _FakePipeline:
    def __init__(self, redis):
        self._redis = redis
        self._ops = []

    def incrby(self, key, amount):
        self._ops.append(("incrby", key, amount))

    def expire(self, key, seconds):
        self._ops.append(("expire", key, seconds))

    def execute(self):
        self._redis._check()
        results = []
        for op, key, value in self._ops:
            if op == "incrby":
                total = int(self._redis.values.get(key, 0)) + value
                self._redis.values[key] = str(total)
                results.append(total)
            else:
                self._redis.ttls[key] = value
                results.append(True)
        return results


def test_the_redis_ledger_meters_in_one_transaction(monkeypatch):
    _caps(monkeypatch, incident="0.05")
    redis = _FakeRedis()
    spend_guard.use_ledger(spend_guard.RedisSpendLedger(redis))
    guard = SpendGuardCallback(model=MODEL)

    _start(guard, "call-1")
    guard.on_llm_end(_response(cost=0.04), run_id="call-1")
    with pytest.raises(SpendRefused):
        _start(guard, "call-2")

    day = spend_guard.utc_day()
    assert redis.values[f"sentinel:spend:v1:incident:incident-1:micros"] == "40000"
    assert redis.values[f"sentinel:spend:v1:day:{day}:micros"] == "40000"
    assert redis.values[f"sentinel:spend:v1:day:{day}:refused"] == "1"
    assert all(redis.transactions), "every increment is MULTI/EXEC"
    assert set(redis.ttls.values()) == {35 * 24 * 3600}


def test_an_unreachable_ledger_refuses_the_call(monkeypatch):
    """Nothing can be metered, so nothing is allowed — like the mutation
    gateway, the rail fails closed."""
    redis = _FakeRedis()
    redis.down = True
    spend_guard.use_ledger(spend_guard.RedisSpendLedger(redis))
    guard = SpendGuardCallback(model=MODEL)

    with pytest.raises(SpendRefused) as refused:
        _start(guard, "call-1")
    assert refused.value.reason == LEDGER_UNAVAILABLE
    assert "Error 61" in refused.value.detail


def test_a_missing_redis_client_refuses_the_call(monkeypatch):
    spend_guard.use_ledger(None)
    from sre_agent import redis_state_store

    monkeypatch.setattr(
        redis_state_store, "get_state_store", lambda: SimpleNamespace(redis_client=None)
    )
    guard = SpendGuardCallback(model=MODEL)
    with pytest.raises(SpendRefused) as refused:
        _start(guard, "call-1")
    assert refused.value.reason == LEDGER_UNAVAILABLE


def test_an_unreachable_ledger_also_stops_the_worker_claiming():
    redis = _FakeRedis()
    redis.down = True
    spend_guard.use_ledger(spend_guard.RedisSpendLedger(redis))
    halt = spend_guard.investigations_halted()
    assert halt is not None and halt["ledger_unavailable"] is True


def test_the_cli_reports_an_unreachable_ledger(capsys):
    redis = _FakeRedis()
    redis.down = True
    spend_guard.use_ledger(spend_guard.RedisSpendLedger(redis))
    assert spend_guard.main(["status"]) == 2
    assert "unavailable" in capsys.readouterr().err
