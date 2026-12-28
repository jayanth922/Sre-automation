#!/usr/bin/env python3
"""Unit tests for Temporal client bootstrap (local dev server vs Cloud auth)."""

import pytest

import sre_agent.temporal_client as tc


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("TEMPORAL_ENABLED", "TEMPORAL_API_KEY", "TEMPORAL_TLS", "TEMPORAL_HOST"):
        monkeypatch.delenv(k, raising=False)
    tc._CLIENT = None
    yield
    tc._CLIENT = None


def test_api_key_unset_returns_none():
    assert tc.temporal_api_key() is None


def test_api_key_set_returns_value(monkeypatch):
    monkeypatch.setenv("TEMPORAL_API_KEY", "tc-key-123")
    assert tc.temporal_api_key() == "tc-key-123"


def test_tls_defaults_false_for_local_dev_server():
    assert tc.temporal_tls() is False


def test_tls_auto_enabled_when_api_key_present(monkeypatch):
    # Temporal Cloud requires TLS on the wire regardless of auth style, so
    # TEMPORAL_HOST + TEMPORAL_API_KEY alone must be enough to reach it.
    monkeypatch.setenv("TEMPORAL_API_KEY", "tc-key-123")
    assert tc.temporal_tls() is True


def test_explicit_tls_env_overrides_api_key_default(monkeypatch):
    monkeypatch.setenv("TEMPORAL_API_KEY", "tc-key-123")
    monkeypatch.setenv("TEMPORAL_TLS", "false")
    assert tc.temporal_tls() is False

    monkeypatch.delenv("TEMPORAL_API_KEY", raising=False)
    monkeypatch.setenv("TEMPORAL_TLS", "true")
    assert tc.temporal_tls() is True


def test_get_client_returns_none_when_disabled():
    assert tc.temporal_enabled() is False
    import asyncio

    assert asyncio.run(tc.get_temporal_client()) is None


@pytest.mark.asyncio
async def test_get_client_passes_api_key_and_tls_to_connect(monkeypatch):
    monkeypatch.setenv("TEMPORAL_ENABLED", "true")
    monkeypatch.setenv("TEMPORAL_HOST", "my-ns.my-acct.tmprl.cloud:7233")
    monkeypatch.setenv("TEMPORAL_API_KEY", "tc-key-123")

    calls = {}

    class FakeClient:
        pass

    async def fake_connect(host, *, namespace, api_key, tls):
        calls["host"] = host
        calls["namespace"] = namespace
        calls["api_key"] = api_key
        calls["tls"] = tls
        return FakeClient()

    fake_temporalio_client = type(
        "FakeModule", (), {"Client": type("Client", (), {"connect": staticmethod(fake_connect)})}
    )
    monkeypatch.setitem(
        __import__("sys").modules, "temporalio.client", fake_temporalio_client
    )

    client = await tc.get_temporal_client()
    assert isinstance(client, FakeClient)
    assert calls == {
        "host": "my-ns.my-acct.tmprl.cloud:7233",
        "namespace": "default",
        "api_key": "tc-key-123",
        "tls": True,
    }


@pytest.mark.asyncio
async def test_execute_or_join_attaches_to_existing_workflow(monkeypatch):
    exceptions = pytest.importorskip("temporalio.exceptions")
    calls = []

    class Handle:
        async def result(self):
            return {"status": "COMPLETED"}

    class Client:
        async def start_workflow(self, *args, **kwargs):
            calls.append(("start", kwargs["id"]))
            raise exceptions.WorkflowAlreadyStartedError(
                kwargs["id"], "test"
            )

        def get_workflow_handle(self, workflow_id):
            calls.append(("join", workflow_id))
            return Handle()

    async def fake_get_client():
        return Client()

    monkeypatch.setattr(tc, "get_temporal_client", fake_get_client)

    result = await tc.execute_or_join_workflow(
        object(), [object()], workflow_id="incident-live-remediation-1"
    )

    assert result == {"status": "COMPLETED"}
    assert calls == [
        ("start", "incident-live-remediation-1"),
        ("join", "incident-live-remediation-1"),
    ]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


class _Handle:
    def __init__(self, outcome):
        self.outcome = outcome

    async def describe(self):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return object()


def _client_with(outcome):
    class _Client:
        def get_workflow_handle(self, workflow_id):
            return _Handle(outcome)

    async def fake_get_client():
        return _Client()

    return fake_get_client


@pytest.mark.parametrize(
    "outcome, want",
    [
        ("exists", True),
        ("not_found", False),
        ("unavailable", None),
        ("other", None),
    ],
)
def test_workflow_started_is_false_only_on_not_found(monkeypatch, outcome, want):
    """The act step reads the error rate "before the write" only on False, so
    silence or an error must never read as "not started"."""
    import asyncio

    from temporalio.service import RPCError, RPCStatusCode

    raised = {
        "exists": None,
        "not_found": RPCError("no such workflow", RPCStatusCode.NOT_FOUND, b""),
        "unavailable": RPCError("down", RPCStatusCode.UNAVAILABLE, b""),
        "other": RuntimeError("boom"),
    }[outcome]
    monkeypatch.setattr(tc, "get_temporal_client", _client_with(raised))
    assert asyncio.run(tc.workflow_started("wf-1")) is want


def test_workflow_started_is_unknown_without_a_client(monkeypatch):
    import asyncio

    async def no_client():
        return None

    async def unreachable():
        raise RuntimeError("Temporal enabled in production but unreachable")

    monkeypatch.setattr(tc, "get_temporal_client", no_client)
    assert asyncio.run(tc.workflow_started("wf-1")) is None
    monkeypatch.setattr(tc, "get_temporal_client", unreachable)
    assert asyncio.run(tc.workflow_started("wf-1")) is None


@pytest.mark.asyncio
async def test_signal_workflow_delivers_every_argument(monkeypatch):
    """A gate answer carries two values: the decision and who made it.

    This uses Temporal's own handle class, because the bug it guards against
    was calling that class the wrong way: the approval was recorded, the
    signal raised TypeError, and the workflow expired as unanswered.
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from temporalio.client import WorkflowHandle

    impl = SimpleNamespace(signal_workflow=AsyncMock())
    client = SimpleNamespace(_impl=impl)
    client.get_workflow_handle = lambda workflow_id: WorkflowHandle(client, workflow_id)

    async def fake_client():
        return client

    monkeypatch.setattr(tc, "get_temporal_client", fake_client)

    assert await tc.signal_workflow("wf-1", "decide_start_fix", args=[True, "alice"]) is True

    sent = impl.signal_workflow.await_args.args[0]
    assert (sent.id, sent.signal, list(sent.args)) == ("wf-1", "decide_start_fix", [True, "alice"])
