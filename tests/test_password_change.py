"""Changing a password must end the sessions the old one opened.

A password is changed because it may be known to someone else, and before
this the route only rewrote the hash: every refresh cookie issued under the
old password stayed good for its full lifetime, so whoever held one kept the
account. The route now revokes them all, re-issues one for this browser, so
the person changing it stays signed in, and audits the change. It is also
rate limited: a stolen access token could otherwise guess the current
password here without limit.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from backend import auth as backend_auth
from backend import crud, database, models, rate_limit
from backend.routers import auth as auth_router
from sre_agent.api.v1.auth_deps import get_current_user_and_org

_CURRENT = "correct horse battery"


class _Db:
    def __init__(self):
        self.added = []
        self.commits = 0

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.commits += 1


@pytest.fixture(autouse=True)
def _fresh_rate_quota():
    rate_limit._request_log.clear()
    yield
    rate_limit._request_log.clear()


def _change(body, *, user=None, db=None, attempts=1):
    user = user or SimpleNamespace(
        id=uuid.uuid4(), org_id=uuid.uuid4(), hashed_password=backend_auth.get_password_hash(_CURRENT)
    )
    db = db or _Db()
    revoked, issued = [], []

    async def revoke_all(_db, user_id):
        revoked.append(user_id)

    async def create_session(_db, user_id, token_hash, family_id, expires_at):
        issued.append(user_id)

    async def stub_db():
        yield db

    app = FastAPI()
    app.include_router(auth_router.router)
    app.dependency_overrides[database.get_db] = stub_db
    app.dependency_overrides[get_current_user_and_org] = lambda: user

    async def call():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://pw-test") as client:
            responses = [await client.post("/auth/password", json=body) for _ in range(attempts)]
            return responses[-1]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(crud, "revoke_all_user_refresh_sessions", revoke_all)
        mp.setattr(crud, "create_refresh_session", create_session)
        response = asyncio.run(call())
    return SimpleNamespace(response=response, user=user, db=db, revoked=revoked, issued=issued)


def test_a_change_revokes_every_session_and_keeps_this_browser_signed_in():
    out = _change({"current_password": _CURRENT, "new_password": "a brand new secret"})
    assert out.response.status_code == 200
    assert backend_auth.verify_password("a brand new secret", out.user.hashed_password)
    assert out.revoked == [out.user.id]
    assert out.issued == [out.user.id]
    assert backend_auth.REFRESH_COOKIE_NAME in out.response.headers.get("set-cookie", "")
    events = [o for o in out.db.added if isinstance(o, models.AuditEvent)]
    assert [e.action_type for e in events] == ["USER_PASSWORD_CHANGED"]
    assert events[0].organization_id == out.user.org_id
    # Access tokens are not bound to a session, so the others end at their next
    # refresh: the message says so, with the configured lifetime, not "at once".
    message = out.response.json()["message"]
    assert "next refresh" in message
    assert f"within {backend_auth.ACCESS_TOKEN_EXPIRE_MINUTES} minutes" in message


def test_a_wrong_current_password_changes_nothing():
    out = _change({"current_password": "guess", "new_password": "a brand new secret"})
    assert out.response.status_code == 400
    assert backend_auth.verify_password(_CURRENT, out.user.hashed_password)
    assert out.revoked == [] and out.issued == [] and out.db.commits == 0


def test_the_new_password_must_differ():
    out = _change({"current_password": _CURRENT, "new_password": _CURRENT})
    assert out.response.status_code == 400
    assert "differ" in out.response.json()["detail"]
    assert out.revoked == []


def test_a_short_new_password_is_refused_by_the_schema():
    assert _change({"current_password": _CURRENT, "new_password": "short"}).response.status_code == 422


def test_guessing_the_current_password_is_rate_limited():
    out = _change({"current_password": "guess", "new_password": "a brand new secret"}, attempts=6)
    assert out.response.status_code == 429
