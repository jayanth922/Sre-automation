"""Notion settings are checked before they are saved.

A browser can autofill the login password into the Notion token field and the
login email into the database ID field. Once saved, the connection check would
send that password to Notion as a bearer token.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from backend import schemas
from sre_agent.api.v1 import clusters

DATABASE_ID = "0123abcd-0123-4abc-8def-0123456789ab"


@pytest.fixture
def saved(monkeypatch):
    """Route every save into a list, so a refusal shows as nothing saved."""
    calls = []

    async def update(_db, cluster_id, _org_id, body):
        calls.append(body)
        return SimpleNamespace(id=cluster_id)

    async def create(_db, body, org_id):
        calls.append(body)
        return SimpleNamespace(id=org_id, name=body.name), "cl_token"

    async def allow(_user):
        return None

    monkeypatch.setattr(clusters.crud, "update_cluster", update)
    monkeypatch.setattr(clusters.crud, "create_cluster", create)
    monkeypatch.setattr(clusters, "require_admin", allow)
    return calls


def _patch(**fields):
    user = SimpleNamespace(org_id=uuid.uuid4())
    return asyncio.run(
        clusters.update_cluster_endpoint(
            uuid.uuid4(), schemas.ClusterUpdate(**fields), user, None, None
        )
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"notion_api_key": "ntn_abc"},
        {"notion_api_key": "secret_abc"},
        {"notion_database_id": DATABASE_ID},
        {"notion_database_id": DATABASE_ID.replace("-", "").upper()},
        {"notion_api_key": "", "notion_database_id": ""},
        {"notion_api_key": None, "notion_database_id": None},
        {"name": "no notion fields at all"},
    ],
)
def test_real_values_blanks_and_absent_fields_are_saved(saved, fields):
    _patch(**fields)
    assert len(saved) == 1


@pytest.mark.parametrize(
    "fields",
    [
        {"notion_api_key": "correct-horse-battery"},
        {"notion_database_id": "operator@example.com"},
        {"notion_database_id": DATABASE_ID + "0"},
        {"notion_api_key": "ntn_abc", "notion_database_id": "operator@example.com"},
    ],
)
def test_an_autofilled_value_is_refused_and_not_repeated(saved, fields):
    with pytest.raises(HTTPException) as refused:
        _patch(**fields)
    assert refused.value.status_code == 422
    assert saved == []
    # A string, because the settings form renders `detail` as it comes; and
    # never the value, because it may be a password.
    assert isinstance(refused.value.detail, str)
    for value in fields.values():
        assert value not in refused.value.detail


def test_creating_a_cluster_is_checked_the_same_way(saved):
    body = schemas.ClusterCreate(name="c", notion_api_key="correct-horse-battery")
    user = SimpleNamespace(org_id=uuid.uuid4())
    with pytest.raises(HTTPException):
        asyncio.run(clusters.create_cluster(body, user, None))
    assert saved == []


@pytest.mark.parametrize(
    "was, sent, recorded",
    [(False, True, "Turned on"), (True, False, "Turned off"), (True, True, None), (True, None, None)],
)
def test_switching_live_fixes_is_recorded_with_who_did_it(saved, monkeypatch, was, sent, recorded):
    events = []

    async def audit(**event):
        events.append(event)

    monkeypatch.setattr(clusters.crud, "create_audit_event", audit)
    user = SimpleNamespace(org_id=uuid.uuid4(), email="admin@example.com")
    body = schemas.ClusterUpdate(**({} if sent is None else {"live_fixes_enabled": sent}))
    owned = SimpleNamespace(live_fixes_enabled=was)
    asyncio.run(clusters.update_cluster_endpoint(uuid.uuid4(), body, user, None, owned))

    assert [(e["actor_id"], e["details"]) for e in events] == (
        [("admin@example.com", recorded)] if recorded else []
    )
