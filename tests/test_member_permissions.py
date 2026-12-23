"""A member can read everything and change nothing but their own password.

Hiding a button is not a permission. Any signed-in member could once create
and delete SLOs, connect clusters, stop the agent's runs and start paid model
calls by calling the API, because those routes asked only for a sign-in.
"""

import asyncio
import inspect
import json
import types
import uuid

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from backend import crud, database, models
from backend.routers import auth as auth_router
from sre_agent.api.v1 import (
    analytics,
    clusters,
    incidents,
    invitations,
    jobs,
    members,
    mission_control,
    recommendations,
    remediation_gates,
    runbooks,
    services,
    slos,
    ws_tickets,
)
from sre_agent.api.v1.auth_deps import get_current_user_and_org, require_admin

_MODULES = (
    analytics, clusters, incidents, invitations, jobs, members, mission_control,
    recommendations, remediation_gates, runbooks, services, slos, ws_tickets,
)
_ROUTERS = {
    id(r): r for m in _MODULES for r in vars(m).values() if type(r).__name__ == "APIRouter"
}.values()

# Writes in name only, or open to people who have no account yet.
_OPEN_TO_MEMBERS = {
    "cluster_nl_query": "a read-only metrics query, no model used",
    "issue_ws_ticket": "opens the live feed a member may read",
    "accept_invitation": "the invitee has no account yet",
}


def _writes():
    for router in _ROUTERS:
        for route in router.routes:
            if set(route.methods) - {"GET", "HEAD", "OPTIONS"}:
                yield route


def _asks_for_admin(route) -> bool:
    def walk(dependant):
        return dependant.call is require_admin or any(map(walk, dependant.dependencies))

    return walk(route.dependant) or "await require_admin(user)" in inspect.getsource(route.endpoint)


def test_every_route_that_changes_something_is_admin_only():
    writes = list(_writes())
    assert len(writes) > 20
    unguarded = {r.endpoint.__name__ for r in writes if not _asks_for_admin(r)}
    assert unguarded == set(_OPEN_TO_MEMBERS)


_C = f"/clusters/{uuid.uuid4()}"


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/clusters"),
        ("POST", f"{_C}/llm-models"),
        ("POST", f"{_C}/discover-metrics"),
        ("POST", f"{_C}/trigger"),
        ("POST", f"{_C}/jobs/{uuid.uuid4()}/cancel"),
        ("POST", f"{_C}/recommendations"),
        ("POST", f"{_C}/slos"),
        ("PATCH", f"{_C}/slos/{uuid.uuid4()}"),
        ("DELETE", f"{_C}/slos/{uuid.uuid4()}"),
    ],
)
def test_a_member_is_refused(method, path):
    app = FastAPI()
    for router in _ROUTERS:
        app.include_router(router)
    app.dependency_overrides[database.get_db] = lambda: None
    app.dependency_overrides[get_current_user_and_org] = lambda: types.SimpleNamespace(
        role=models.UserRole.MEMBER, org_id=uuid.uuid4()
    )
    response = TestClient(app).request(method, path, json={})
    assert response.status_code == 403
    assert response.json()["detail"] == "Administrator privileges required"


def _person(role, **kw):
    return types.SimpleNamespace(
        id=uuid.uuid4(), org_id=uuid.uuid4(), email=f"{role.value}@acme.test", role=role, is_active=True, **kw
    )


def test_changing_what_someone_may_do_is_on_the_record(monkeypatch):
    admin, member = _person(models.UserRole.ADMIN), _person(models.UserRole.MEMBER)
    added = []
    db = types.SimpleNamespace(add=added.append)

    async def found(*_a):
        return member

    async def many_admins(*_a):
        return 2

    async def saved(_db, user, _value):
        return user

    monkeypatch.setattr(members, "_member_in_org", found)
    monkeypatch.setattr(crud, "count_active_admins", many_admins)
    monkeypatch.setattr(crud, "update_user_role", saved)
    monkeypatch.setattr(crud, "set_user_active", saved)

    def role(to):
        asyncio.run(members.update_member_role(member.id, types.SimpleNamespace(role=to), admin, db))

    role(models.UserRole.MEMBER)
    assert added == [], "nothing changed, so nothing to record"
    role(models.UserRole.ADMIN)
    asyncio.run(members.update_member_status(member.id, types.SimpleNamespace(is_active=False), admin, db))
    assert [e.action_type for e in added] == ["USER_ROLE_CHANGED", "USER_DEACTIVATED"]
    assert all(e.actor_id == str(admin.id) and e.organization_id == admin.org_id for e in added)
    assert json.loads(added[0].details) == {"email": member.email, "from": "member", "to": "admin"}


@pytest.mark.parametrize("password, status, says", [("right", 403, "deactivated"), ("wrong", 401, "Incorrect")])
def test_a_deactivated_account_cannot_sign_in(monkeypatch, password, status, says):
    """The reason is given only to someone who knows the password."""
    user = _person(models.UserRole.MEMBER, hashed_password="x")
    user.is_active = False

    async def found(*_a, **_kw):
        return user

    monkeypatch.setattr(crud, "get_user_by_email", found)
    monkeypatch.setattr(auth_router.auth, "verify_password", lambda plain, _hash: plain == "right")
    form = types.SimpleNamespace(username=user.email, password=password)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(auth_router.login_for_access_token(form, None, None))
    assert refused.value.status_code == status
    assert says in refused.value.detail
