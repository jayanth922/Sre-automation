"""A rejected refresh must expire the cookie it was handed.

The console's route guard treats the httpOnly refresh cookie as a session
hint: with it, /login redirects to /, and a failed refresh on / sends the
browser back to /login. A cookie the API refuses but never expires keeps
that pair bouncing. FastAPI drops headers set on the injected Response when
a handler raises, so these tests read the Set-Cookie header off the wire.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from backend import auth as backend_auth
from backend import crud, database, rate_limit
from backend.routers import auth as auth_router


class _StubDb:
    async def get(self, _model, _key):
        return SimpleNamespace(is_active=False)

    async def refresh(self, _session):
        return None


async def _stub_db():
    yield _StubDb()


def _refresh(session, *, live):
    async def lookup(_db, _token_hash):
        return session

    async def no_op(*_args, **_kwargs):
        return None

    async def is_live(*_args):
        return live

    app = FastAPI()
    app.include_router(auth_router.router)
    app.dependency_overrides[database.get_db] = _stub_db

    async def call():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://refresh-test"
        ) as client:
            client.cookies.set(backend_auth.REFRESH_COOKIE_NAME, "presented-token")
            return await client.post("/auth/refresh")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(crud, "get_refresh_session_by_hash", lookup)
        mp.setattr(crud, "revoke_refresh_family", no_op)
        mp.setattr(crud, "revoke_refresh_session", no_op)
        mp.setattr(crud, "lock_user_sessions", no_op)
        mp.setattr(crud, "last_rotated_session", no_op)
        mp.setattr(crud, "session_is_live", is_live)
        return asyncio.run(call())


@pytest.fixture(autouse=True)
def _fresh_rate_quota():
    rate_limit._request_log.clear()
    yield
    rate_limit._request_log.clear()


def _session(**overrides):
    fields = {
        "id": uuid.uuid4(),
        "revoked": False,
        "family_id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "expires_at": datetime.now(timezone.utc) + timedelta(days=1),
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


@pytest.mark.parametrize(
    ("session", "live", "detail"),
    [
        (None, False, "Invalid refresh session"),
        (_session(revoked=True), True, "Refresh session reuse detected"),
        (_session(revoked=True), False, "This session has ended"),
        (
            _session(expires_at=datetime.now(timezone.utc) - timedelta(minutes=1)),
            False,
            "Refresh session expired",
        ),
        (_session(), True, "User inactive"),
    ],
    ids=["unknown", "reused", "ended", "expired", "inactive-user"],
)
def test_every_rejection_expires_the_presented_cookie(session, live, detail):
    response = _refresh(session, live=live)

    assert response.status_code == 401
    assert response.json() == {"detail": detail}
    cookie = response.headers.get("set-cookie", "")
    assert cookie.startswith(f"{backend_auth.REFRESH_COOKIE_NAME}=")
    assert "Max-Age=0" in cookie
    assert "Path=/" in cookie


def test_a_request_without_a_cookie_sets_none():
    app = FastAPI()
    app.include_router(auth_router.router)
    app.dependency_overrides[database.get_db] = _stub_db

    async def call():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://refresh-test"
        ) as client:
            return await client.post("/auth/refresh")

    response = asyncio.run(call())

    assert response.status_code == 401
    assert "set-cookie" not in response.headers
