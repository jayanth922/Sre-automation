"""The incident page reads its run back from the organization's Langfuse."""

import asyncio
from datetime import datetime, timezone

import httpx
import pytest

from sre_agent import langfuse_run

INCIDENT = "11111111-1111-1111-1111-111111111111"
KEYS = {"public_key": "pk", "secret_key": "sk", "host": "https://langfuse.example.com"}


def _read(monkeypatch, handler, **overrides):
    def client(timeout):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(langfuse_run, "tenant_client", client)
    monkeypatch.setattr(langfuse_run, "check_tenant_url", lambda url, label: url.rstrip("/"))
    return asyncio.run(
        langfuse_run.read_run(**{**KEYS, "incident_id": INCIDENT, **overrides})
    )


def _project(request):
    return httpx.Response(200, json={"data": [{"id": "proj", "name": "Sentinel"}]})


def _row(**fields):
    return {
        "traceId": "t1",
        "traceName": "investigation",
        "type": "SPAN",
        "level": "DEFAULT",
        "startTime": "2026-12-22T10:00:00Z",
        "endTime": "2026-12-22T10:00:05Z",
        **fields,
    }


def test_no_keys_is_not_an_error_and_makes_no_call(monkeypatch):
    def handler(request):  # pragma: no cover - must never run
        raise AssertionError("no keys, no request")

    out = _read(monkeypatch, handler, public_key=None)
    assert out["state"] == "not_connected"


def test_a_run_is_added_up_trace_by_trace_and_linked(monkeypatch):
    """As the real server answers: the session names only outermost steps."""
    seen = []
    generation = _row(
        type="GENERATION", model="claude-x", totalCost=0.25,
        usageDetails={"input": 90, "output": 10, "total": 100},
    )
    failed_tool = _row(
        traceId="t2", type="TOOL", level="ERROR",
        startTime="2026-12-22T11:00:00Z", endTime=None,
    )

    def handler(request):
        assert request.headers["authorization"].startswith("Basic ")
        if request.url.path.endswith("/projects"):
            return _project(request)
        query = dict(request.url.params)
        seen.append(query)
        if "sessionId" in query:
            heads = [_row(type="AGENT"), _row(type="CHAIN"), _row(type="AGENT", traceId="t2")]
            return httpx.Response(200, json={"data": heads, "meta": {}})
        if query["traceId"] == "t2":
            return httpx.Response(200, json={"data": [failed_tool], "meta": {}})
        if "cursor" not in query:
            return httpx.Response(
                200, json={"data": [_row(type="AGENT"), generation], "meta": {"cursor": "next"}}
            )
        return httpx.Response(200, json={"data": [generation], "meta": {}})

    out = _read(monkeypatch, handler, since=datetime(2026, 12, 22, 10, tzinfo=timezone.utc))
    assert out["state"] == "ready" and out["partial"] is False
    assert out["session_url"] == f"https://langfuse.example.com/project/proj/sessions/{INCIDENT}"
    first, second = out["traces"]
    assert (first["id"], first["model_calls"], first["tokens"], first["cost_usd"]) == ("t1", 2, 200, 0.5)
    assert first["url"].endswith("/project/proj/traces/t1")
    assert (second["tool_calls"], second["errors"]) == (1, 1)
    assert out["models"] == [{"name": "claude-x", "calls": 2, "tokens": 200, "cost_usd": 0.5}]
    assert [q["sessionId"] for q in seen if "sessionId" in q] == [INCIDENT]
    assert sorted(q["traceId"] for q in seen if "traceId" in q) == ["t1", "t1", "t2"]
    assert all(q["fromStartTime"].startswith("2026-12-22T09:55:00") for q in seen)


def test_more_traces_than_are_read_is_said_to_be_partial(monkeypatch):
    monkeypatch.setattr(langfuse_run, "MAX_TRACES", 1)

    def handler(request):
        if request.url.path.endswith("/projects"):
            return _project(request)
        return httpx.Response(200, json={"data": [_row(), _row(traceId="t2")], "meta": {}})

    out = _read(monkeypatch, handler)
    assert out["state"] == "ready" and out["partial"] is True


def test_a_run_that_was_never_recorded_gets_no_link(monkeypatch):
    def handler(request):
        if request.url.path.endswith("/projects"):
            return _project(request)
        return httpx.Response(200, json={"data": [], "meta": {}})

    out = _read(monkeypatch, handler)
    assert out["state"] == "empty" and out["session_url"] is None


def test_refused_keys_and_an_old_server_are_told_apart(monkeypatch):
    refused = _read(monkeypatch, lambda request: httpx.Response(401))
    assert refused["state"] == "error" and "keys" in refused["detail"]

    def old(request):
        return _project(request) if request.url.path.endswith("/projects") else httpx.Response(404)

    out = _read(monkeypatch, old)
    assert out["state"] == "error" and out["session_url"].endswith(INCIDENT)


def test_an_unreachable_langfuse_never_leaks_its_address_or_keys(monkeypatch):
    def handler(request):
        raise httpx.ConnectError("https://pk:sk@langfuse.example.com refused")

    out = _read(monkeypatch, handler)
    assert out["state"] == "error"
    assert "sk" not in out["detail"] and "example" not in out["detail"]


def test_an_internal_address_is_refused():
    out = asyncio.run(
        langfuse_run.read_run(
            public_key="pk", secret_key="sk", host="http://169.254.169.254", incident_id=INCIDENT
        )
    )
    assert out["state"] == "error" and out["traces"] == []


def _check(monkeypatch, handler, public="pk-lf-1", secret="sk-lf-1", host="langfuse.example.com/"):
    def client(timeout):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=timeout)

    monkeypatch.setattr(langfuse_run, "tenant_client", client)
    monkeypatch.setattr(langfuse_run, "check_tenant_url", lambda url, label: url.rstrip("/"))
    return asyncio.run(langfuse_run.check_keys(public, secret, host))


def test_working_keys_name_their_project(monkeypatch):
    assert _check(monkeypatch, _project) == ("https://langfuse.example.com", "Sentinel")
    assert _check(monkeypatch, _project, host=None) == (None, "Sentinel")
    # A self-hosted server may hand out keys without the usual prefixes.
    assert _check(monkeypatch, _project, public="lf_pk_1", secret="lf_sk_1")[1] == "Sentinel"


@pytest.mark.parametrize(
    "handler, keys, expected",
    [
        (lambda r: httpx.Response(401), {}, "did not accept"),
        (lambda r: httpx.Response(500), {}, "could not be reached"),
        (lambda r: httpx.Response(200, text="<html>"), {}, "could not be reached"),
        (lambda r: httpx.Response(200, json={"data": []}), {}, "no project"),
        (_project, {"public": "sk-lf-1", "secret": "pk-lf-1"}, "swapped"),
    ],
)
def test_keys_that_do_not_work_are_refused(monkeypatch, handler, keys, expected):
    with pytest.raises(langfuse_run.LangfuseKeysError, match=expected) as caught:
        _check(monkeypatch, handler, **keys)
    assert "sk-lf-1" not in str(caught.value)


def test_refused_keys_are_not_saved(monkeypatch):
    from types import SimpleNamespace

    from fastapi import HTTPException

    from backend import crud, schemas
    from sre_agent.api.v1 import members

    async def refuse(*_):
        raise langfuse_run.LangfuseKeysError("Langfuse did not accept these keys.")

    async def save(*_, **__):  # pragma: no cover - must never run
        raise AssertionError("saved refused keys")

    monkeypatch.setattr(members, "check_keys", refuse)
    monkeypatch.setattr(crud, "set_org_langfuse_config", save)
    db = SimpleNamespace(add=save)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(
            members.set_langfuse_config(
                schemas.LangfuseConfigSet(public_key="pk-lf-1", secret_key="sk-lf-1"),
                admin=SimpleNamespace(org_id="o", id="a"),
                db=db,
            )
        )
    assert caught.value.status_code == 400
