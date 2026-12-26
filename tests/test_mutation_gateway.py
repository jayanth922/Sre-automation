"""Guardrails for the sole live-mutation entrypoint."""

import asyncio
import json
import sys
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest

from sre_agent.execution_context import ExecutionContext
from sre_agent.mutation_gateway import (
    MutationAuditError,
    MutationGateContext,
    MutationPreDispatchError,
    MutationRejected,
    MutationRetryUnsafe,
    _persist_audit_event,
    authorize_and_execute,
)
from sre_agent.policy_gate import (
    AutonomyDecision,
    GateDecision,
    Reversibility,
)
from sre_agent.severity_engine import Severity
from tests.write_bindings import bound


@dataclass
class FakeAction:
    """A write as the graph's binding node leaves it: bound to observed state."""

    action_type: str = "restart"
    target: str = "checkout-service"
    parameters: Dict[str, Any] = field(
        default_factory=lambda: {"namespace": "demo-app"}
    )
    rollback_plan: str = "roll back"

    def __post_init__(self) -> None:
        self.parameters = bound(self.action_type, self.target, self.parameters)


class FakeStore:
    def __init__(self, *, locked: bool = False):
        self.locked = locked
        self.claims = set()
        self.lock_reads = 0

    def is_available(self):
        return True

    def is_cluster_locked(self, cluster_id):
        self.lock_reads += 1
        return self.locked

    def set_idempotency(self, key, ttl):
        if key in self.claims:
            return False
        self.claims.add(key)
        return True


CONTEXT = ExecutionContext(
    organization_id="11111111-1111-1111-1111-111111111111",
    cluster_id="22222222-2222-2222-2222-222222222222",
    namespace="demo-app",
    allowlist=("demo-app",),
    credentials={
        "k8s_api_server": "https://k8s.example:6443",
        "k8s_token": "k8s-token",
        "github_repo": "acme/shop",
        "github_token": "github-token",
    },
)


def _planned(decision=AutonomyDecision.AUTONOMOUS):
    return GateDecision(
        decision=decision,
        severity=Severity.SEV3,
        reversibility=Reversibility.REVERSIBLE,
        allowed_by_policy=True,
        reason="planned decision",
    )


def _fresh(decision=AutonomyDecision.AUTONOMOUS):
    return GateDecision(
        decision=decision,
        severity=Severity.SEV3,
        reversibility=Reversibility.REVERSIBLE,
        allowed_by_policy=decision is not AutonomyDecision.BLOCKED,
        reason="fresh decision",
    )


async def _no_audit(*args, **kwargs):
    return None


def test_gateway_does_not_trust_prior_self_confidence(monkeypatch):
    import sre_agent.mutation_gateway as gateway

    store = FakeStore()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.delenv(
        "REMEDIATION_CONFIDENCE_CALIBRATION_PATH", raising=False
    )
    observed = {}

    def fresh_decision(*args, **kwargs):
        observed.update(kwargs)
        return _fresh(AutonomyDecision.REQUIRES_APPROVAL)

    monkeypatch.setattr(gateway, "decide", fresh_decision)
    planned = MutationGateContext(
        decision="autonomous",
        severity=Severity.SEV3,
        raw_action_confidence=1.0,
    )

    with pytest.raises(MutationRejected, match="approval_required"):
        asyncio.run(
            authorize_and_execute(
                FakeAction(),
                planned,
                CONTEXT,
                lambda *args: None,
                None,
                "uncalibrated-confidence",
            )
        )

    assert observed["calibrated_action_probability"] is None
    assert observed["minimum_autonomy_probability"] is None
    assert store.claims == set()


def test_lock_between_plan_and_execute_hard_blocks(monkeypatch):
    import sre_agent.mutation_gateway as gateway

    store = FakeStore(locked=True)
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "_persist_audit_event", _no_audit)

    calls = []

    async def caller(tool, args):
        calls.append((tool, args))

    with pytest.raises(MutationRejected, match="cluster_locked"):
        asyncio.run(
            authorize_and_execute(
                FakeAction(), _planned(), CONTEXT, caller, None, "lock-race"
            )
        )
    assert store.lock_reads == 1
    assert calls == []


def test_resolved_incident_blocks_before_idempotency_or_tool_call(monkeypatch):
    from backend import database, models
    import sre_agent.mutation_gateway as gateway

    store = FakeStore()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "decide", lambda *_a, **_kw: _fresh())
    calls = []
    incident_id = uuid.uuid4()
    incident = SimpleNamespace(
        id=incident_id,
        cluster_id=CONTEXT.cluster_id,
        status=models.IncidentStatus.RESOLVED,
    )

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def execute(self, _stmt):
            class _Result:
                @staticmethod
                def scalar_one_or_none():
                    return incident

                @staticmethod
                def scalars():
                    return ()

            return _Result()

    monkeypatch.setattr(database, "AsyncSessionLocal", _Session)

    async def caller(tool, args):
        calls.append((tool, args))

    gate = MutationGateContext(
        decision="autonomous",
        severity=Severity.SEV3,
        incident_id=str(incident_id),
    )
    with pytest.raises(MutationRejected, match="incident_resolved"):
        asyncio.run(
            authorize_and_execute(
                FakeAction(), gate, CONTEXT, caller, None, "resolved-race"
            )
        )

    assert calls == []
    assert store.claims == set()


def test_incident_lock_is_held_through_the_external_write(monkeypatch):
    from backend import database, models
    import sre_agent.mutation_gateway as gateway

    store = FakeStore()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "decide", lambda *_a, **_kw: _fresh())
    monkeypatch.setattr(gateway, "_persist_audit_event", _no_audit)
    incident_id = uuid.uuid4()
    incident = SimpleNamespace(
        id=incident_id,
        cluster_id=CONTEXT.cluster_id,
        status=models.IncidentStatus.INVESTIGATING,
    )

    class _Session:
        active = False

        async def __aenter__(self):
            self.active = True
            return self

        async def __aexit__(self, *_exc):
            self.active = False
            return False

        async def execute(self, _stmt):
            class _Result:
                @staticmethod
                def scalar_one_or_none():
                    return incident

                @staticmethod
                def scalars():
                    return ()

            return _Result()

    session = _Session()
    monkeypatch.setattr(database, "AsyncSessionLocal", lambda: session)

    async def caller(_tool, _args):
        assert session.active is True
        return {"status": "OK", "applied": True}

    gate = MutationGateContext(
        decision="autonomous",
        severity=Severity.SEV3,
        incident_id=str(incident_id),
    )
    result = asyncio.run(
        authorize_and_execute(
            FakeAction(), gate, CONTEXT, caller, None, "ordered-against-clear"
        )
    )

    assert result.status == "EXECUTED"
    assert session.active is False


class _InFlightSession:
    """An incident lock that records the status write the gateway makes."""

    def __init__(self, incident, order, *, fail_update=False):
        self.incident = incident
        self.order = order
        self.fail_update = fail_update
        self.active = False
        self.updates = []
        self.commits = 0
        self.rollbacks = 0

    async def __aenter__(self):
        self.active = True
        return self

    async def __aexit__(self, *_exc):
        self.active = False
        return False

    async def execute(self, stmt):
        if type(stmt).__name__ == "Update":
            assert self.active, "the status must move while the lock is held"
            self.order.append("status")
            if self.fail_update:
                raise RuntimeError("database went away")
            self.updates.append(stmt.compile().params)
            return SimpleNamespace(rowcount=1)
        incident = self.incident

        class _Result:
            @staticmethod
            def scalar_one_or_none():
                return incident

            @staticmethod
            def scalars():
                return ()

        return _Result()

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1


def _in_flight_run(monkeypatch, status, caller, *, fail_update=False):
    from backend import database
    import sre_agent.mutation_gateway as gateway

    monkeypatch.setattr(gateway, "get_state_store", lambda: FakeStore())
    monkeypatch.setattr(gateway, "decide", lambda *_a, **_kw: _fresh())
    monkeypatch.setattr(gateway, "_persist_audit_event", _no_audit)
    incident_id = uuid.uuid4()
    incident = SimpleNamespace(
        id=incident_id, cluster_id=CONTEXT.cluster_id, status=status
    )
    order = []
    session = _InFlightSession(incident, order, fail_update=fail_update)
    monkeypatch.setattr(database, "AsyncSessionLocal", lambda: session)

    async def recorded_caller(tool, args):
        order.append("write")
        return await caller(tool, args)

    gate = MutationGateContext(
        decision="autonomous", severity=Severity.SEV3, incident_id=str(incident_id)
    )
    result = asyncio.run(
        authorize_and_execute(
            FakeAction(), gate, CONTEXT, recorded_caller, None, f"in-flight-{status}"
        )
    )
    return result, session, order


async def _applied(_tool, _args):
    return {"status": "OK", "applied": True}


def test_an_applied_write_moves_the_incident_in_progress_inside_its_lock(
    monkeypatch,
):
    """Rehearsal 4 (2026-12-19): the approved rollback cleared the alert while
    the incident still read `awaiting_approval`, so the webhook closed it as an
    external clear. The status now moves with the write, under the same lock
    the clear has to wait for."""
    from backend import models

    result, session, order = _in_flight_run(
        monkeypatch, models.IncidentStatus.AWAITING_APPROVAL, _applied
    )

    assert result.status == "EXECUTED"
    assert order == ["write", "status"]
    (params,) = session.updates
    assert params["status"] == models.IncidentStatus.REMEDIATION_IN_PROGRESS
    # Compare-and-set on the status the lock read, never a blind overwrite.
    assert models.IncidentStatus.AWAITING_APPROVAL in params.values()
    assert session.commits == 1
    assert session.active is False


def test_a_write_that_errored_leaves_the_incident_status_alone(monkeypatch):
    from backend import models

    async def lost(_tool, _args):
        raise RuntimeError("connection lost after dispatch")

    result, session, order = _in_flight_run(
        monkeypatch, models.IncidentStatus.AWAITING_APPROVAL, lost
    )

    assert result.status == "ERROR"
    assert order == ["write"]
    assert session.updates == []


def test_a_failed_remediation_is_not_moved_back_in_progress(monkeypatch):
    from backend import models

    result, session, order = _in_flight_run(
        monkeypatch, models.IncidentStatus.REMEDIATION_FAILED, _applied
    )

    assert result.status == "EXECUTED"
    assert order == ["write"]
    assert session.updates == []


def test_a_lost_status_write_never_fails_the_applied_mutation(monkeypatch):
    """The write already happened; failing here would make it look failed and
    retry-unsafe. The cost of a lost status write is the old behaviour."""
    from backend import models

    result, session, order = _in_flight_run(
        monkeypatch,
        models.IncidentStatus.INVESTIGATING,
        _applied,
        fail_update=True,
    )

    assert result.status == "EXECUTED"
    assert order == ["write", "status"]
    assert session.commits == 0
    assert session.rollbacks == 1


def test_policy_mutation_between_plan_and_execute_hard_blocks(monkeypatch):
    import sre_agent.mutation_gateway as gateway

    store = FakeStore()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "decide", lambda *args, **kwargs: _fresh(AutonomyDecision.BLOCKED))
    monkeypatch.setattr(gateway, "_persist_audit_event", _no_audit)

    calls = []

    async def caller(tool, args):
        calls.append((tool, args))

    with pytest.raises(MutationRejected, match="policy_blocked"):
        asyncio.run(
            authorize_and_execute(
                FakeAction(), _planned(), CONTEXT, caller, None, "policy-race"
            )
        )
    assert calls == []
    assert store.claims == set()


def test_fresh_policy_ignores_alert_or_stale_gate_environment(monkeypatch):
    import sre_agent.mutation_gateway as gateway

    store = FakeStore()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    calls = []

    async def caller(tool, args):
        calls.append((tool, args))

    stale = MutationGateContext(
        decision="autonomous",
        severity=Severity.SEV3,
        environment="development",
        risk_score=5.0,
    )
    # scale-to-0 is refused on PROD and allowed off it, so "policy_blocked"
    # here can only mean the gateway resolved production from the operator-owned
    # execution context and ignored the stale gate's "development". This was a
    # medium-risk restart until `policy_engine` Rule 1 stopped hard-blocking
    # those; a restart now reaches REQUIRES_APPROVAL in either environment and
    # would make this assertion pass without discriminating anything.
    outage = FakeAction(
        action_type="scale", parameters={"namespace": "demo-app", "replicas": 0}
    )
    with pytest.raises(MutationRejected, match="policy_blocked"):
        asyncio.run(
            authorize_and_execute(
                outage, stale, CONTEXT, caller, None, "spoofed-environment"
            )
        )
    assert calls == []
    assert store.claims == set()


def test_idempotency_short_circuits_second_mutation(monkeypatch):
    import sre_agent.mutation_gateway as gateway

    store = FakeStore()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "decide", lambda *args, **kwargs: _fresh())

    audits = []

    async def persist(context, result, *, approved):
        audits.append(result.audit)

    monkeypatch.setattr(gateway, "_persist_audit_event", persist)
    calls = []

    async def caller(tool, args):
        calls.append((tool, args))
        return {"status": "OK", "applied": True}

    first = asyncio.run(
        authorize_and_execute(
            FakeAction(), _planned(), CONTEXT, caller, None, "same-action"
        )
    )
    assert first.status == "EXECUTED"
    assert len(first.audit["content_hash"]) == 64

    duplicate = asyncio.run(
        authorize_and_execute(
            FakeAction(), _planned(), CONTEXT, caller, None, "same-action"
        )
    )
    assert duplicate.status == "SKIPPED"
    assert "idempotency" in duplicate.detail
    assert len(calls) == 1
    assert len(audits) == 1


def test_failure_before_claim_is_explicitly_retryable(monkeypatch):
    import sre_agent.mutation_gateway as gateway

    monkeypatch.setattr(
        gateway,
        "get_state_store",
        lambda: (_ for _ in ()).throw(RuntimeError("redis client construction failed")),
    )
    calls = []

    async def caller(tool, args):
        calls.append((tool, args))

    with pytest.raises(MutationPreDispatchError, match="bounded retry is safe"):
        asyncio.run(
            authorize_and_execute(
                FakeAction(), _planned(), CONTEXT, caller, None, "pre-claim"
            )
        )

    assert calls == []


def test_claim_attempt_failure_is_retry_unsafe(monkeypatch):
    import sre_agent.mutation_gateway as gateway

    class FailingClaimStore(FakeStore):
        def set_idempotency(self, key, ttl):
            raise RuntimeError("claim response lost")

    store = FailingClaimStore()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "decide", lambda *args, **kwargs: _fresh())
    calls = []

    async def caller(tool, args):
        calls.append((tool, args))

    with pytest.raises(MutationRetryUnsafe, match="automatic retry is unsafe"):
        asyncio.run(
            authorize_and_execute(
                FakeAction(), _planned(), CONTEXT, caller, None, "uncertain-claim"
            )
        )

    assert calls == []


def test_tool_failure_is_terminal_and_keeps_idempotency_claim(monkeypatch):
    import sre_agent.mutation_gateway as gateway

    store = FakeStore()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "decide", lambda *args, **kwargs: _fresh())
    monkeypatch.setattr(gateway, "_persist_audit_event", _no_audit)
    calls = []

    async def caller(tool, args):
        calls.append((tool, args))
        raise RuntimeError("connection lost after dispatch")

    result = asyncio.run(
        authorize_and_execute(
            FakeAction(), _planned(), CONTEXT, caller, None, "dispatched-once"
        )
    )

    assert result.status == "ERROR"
    assert len(calls) == 1
    assert store.claims == {"dispatched-once"}


def test_audit_failure_is_retry_unsafe_after_external_success(monkeypatch):
    import sre_agent.mutation_gateway as gateway

    store = FakeStore()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "decide", lambda *args, **kwargs: _fresh())
    calls = []

    async def caller(tool, args):
        calls.append((tool, args))
        return {"status": "OK", "applied": True}

    async def fail_audit(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(gateway, "_persist_audit_event", fail_audit)

    with pytest.raises(MutationAuditError, match="Live execution completed") as exc:
        asyncio.run(
            authorize_and_execute(
                FakeAction(), _planned(), CONTEXT, caller, None, "audit-failed"
            )
        )

    assert isinstance(exc.value, MutationRetryUnsafe)
    assert len(calls) == 1
    assert store.claims == {"audit-failed"}


def test_namespace_mismatch_blocks_before_idempotency_or_tool_call(monkeypatch):
    import sre_agent.mutation_gateway as gateway

    store = FakeStore()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "decide", lambda *args, **kwargs: _fresh())
    action = FakeAction(parameters={"namespace": "other-tenant"})

    with pytest.raises(MutationRejected, match="scope_mismatch"):
        asyncio.run(
            authorize_and_execute(
                action,
                _planned(),
                CONTEXT,
                lambda *args: None,
                None,
                "wrong-scope",
            )
        )
    assert store.claims == set()


def test_redis_idempotency_claim_uses_one_set_nx_ex(monkeypatch):
    from sre_agent.redis_state_store import RedisStateStore

    calls = []

    class Client:
        def set(self, *args, **kwargs):
            calls.append((args, kwargs))
            return True

    store = object.__new__(RedisStateStore)
    store.redis_client = Client()
    monkeypatch.setattr(store, "is_available", lambda: True)

    assert store.set_idempotency("mutation-1", 60) is True
    assert calls == [
        (
            ("sre_agent:idempotency:mutation-1", "CLAIMED"),
            {"nx": True, "ex": 60},
        )
    ]


def test_audit_event_persists_executor_content_hash(monkeypatch):
    from backend import models
    from sre_agent.executor import Executor

    captured = []

    class Session:
        def add(self, event):
            captured.append(event)

        async def commit(self):
            return None

    @asynccontextmanager
    async def session_local():
        yield Session()

    fake_database = SimpleNamespace(AsyncSessionLocal=session_local)
    fake_backend = __import__("backend")
    monkeypatch.setattr(fake_backend, "database", fake_database, raising=False)
    monkeypatch.setattr(fake_backend, "models", models, raising=False)
    monkeypatch.setitem(sys.modules, "backend.database", fake_database)

    result = Executor(actor="sre-agent", incident_id="incident-1").execute(
        FakeAction(), "autonomous", dry_run=True
    )
    result.status = "EXECUTED"
    asyncio.run(_persist_audit_event(CONTEXT, result, approved=False))

    assert isinstance(captured[0], models.AuditEvent)
    assert json.loads(captured[0].details)["content_hash"] == result.audit["content_hash"]


def test_live_executor_has_no_direct_application_bypass():
    source_root = Path(__file__).resolve().parents[1] / "src" / "sre_agent"
    offenders = []
    for path in source_root.rglob("*.py"):
        if path.name == "mutation_gateway.py":
            continue
        if "._aexecute_unchecked(" in path.read_text(encoding="utf-8"):
            offenders.append(str(path.relative_to(source_root)))
    assert offenders == []


def test_config_change_without_a_resource_limit_is_rejected_as_unsupported(monkeypatch):
    """The authorization boundary names the capability gap, not a parameter gap.

    `config_change` maps to `patch_resource_limits`, the only config surface
    Sentinel has. An env-var or feature-flag change reaches no tool at all, so
    it must be rejected here — never dispatched to the resource tool, which
    would refuse it with a message blaming the planner for missing memory/cpu.
    """
    import sre_agent.mutation_gateway as gateway

    store = FakeStore()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "decide", lambda *args, **kwargs: _fresh())
    action = FakeAction(
        action_type="config_change",
        parameters={"namespace": "demo-app", "intent": "disable SLOW_QUERY_RATE"},
    )

    def fail_caller(*args, **kwargs):
        raise AssertionError("no tool should be called for an unsupported action")

    with pytest.raises(MutationRejected, match="unsupported_action") as exc:
        asyncio.run(
            authorize_and_execute(
                action, _planned(), CONTEXT, fail_caller, None, "no-capability"
            )
        )
    assert "no automation capability" in exc.value.detail
    assert store.claims == set()


def test_config_change_with_a_resource_limit_is_authorized_normally(monkeypatch):
    import sre_agent.mutation_gateway as gateway

    store = FakeStore()
    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "decide", lambda *args, **kwargs: _fresh())
    monkeypatch.setattr(gateway, "_persist_audit_event", _no_audit)
    calls = []

    async def caller(tool_name, args):
        calls.append((tool_name, args))
        return {"status": "OK", "applied": True}

    action = FakeAction(
        action_type="config_change",
        parameters={"namespace": "demo-app", "memory": "1Gi"},
    )
    result = asyncio.run(
        authorize_and_execute(action, _planned(), CONTEXT, caller, None, "capable")
    )
    assert result.status == "EXECUTED"
    assert calls[0][0] == "patch_resource_limits"
