"""Signing out ends the session on the server, not only in the browser.

An access token used to be good until it expired, whatever happened to the
sign-in it came from: a copy of one kept working for up to 15 minutes after
its owner had signed out or changed the password, and could mint WebSocket
tickets all that time. Tokens now name their sign-in, and nothing accepts one
whose sign-in has ended.

These run against a real Postgres, because the sign-out and refresh race is
settled by a row lock that SQLite does not have.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import Depends, FastAPI
from sqlalchemy import select, update
from test_first_run_claim import _DATABASE_URL, _postgres_reachable, _scratch_database

from backend import auth, crud, database, models, rate_limit
from backend.routers import auth as auth_router
from sre_agent import agent_runtime, live_events
from sre_agent.api.v1 import ws_tickets
from sre_agent.api.v1.auth_deps import get_current_user_and_org

pytestmark = pytest.mark.skipif(
    not _DATABASE_URL.startswith("postgresql"), reason="needs a live Postgres"
)

_PASSWORD = "correct horse battery"
_ENDED = {"detail": "This session has ended"}


@pytest.fixture(autouse=True)
def _isolated():
    if not _postgres_reachable():
        pytest.skip("no Postgres")
    rate_limit._request_log.clear()
    yield
    rate_limit._request_log.clear()


class _Browser:
    """One sign-in: its own cookie jar, and the token it was last given."""

    def __init__(self, client: httpx.AsyncClient, email: str) -> None:
        self.client, self.email, self.token = client, email, ""

    @property
    def cookie(self) -> str:
        return self.client.cookies.get(auth.REFRESH_COOKIE_NAME)

    async def sign_in(self) -> _Browser:
        response = await self.client.post(
            "/auth/token", data={"username": self.email, "password": _PASSWORD}
        )
        assert response.status_code == 200, response.text
        self.token = response.json()["access_token"]
        return self

    async def get_me(self) -> httpx.Response:
        return await self.client.get("/me", headers=self.bearer())

    async def ask_ticket(self) -> httpx.Response:
        return await self.client.post("/api/v1/ws-tickets", headers=self.bearer())

    async def refresh(self, cookie: str | None = None) -> httpx.Response:
        if cookie is not None:
            self.client.cookies.clear()
            self.client.cookies.set(auth.REFRESH_COOKIE_NAME, cookie)
        response = await self.client.post("/auth/refresh")
        if response.status_code == 200:
            self.token = response.json()["access_token"]
        return response

    async def sign_out(self) -> httpx.Response:
        return await self.client.post("/auth/logout", headers=self.bearer())

    def bearer(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}


class _World:
    def __init__(self, sessions, app, clients) -> None:
        self.sessions, self.app, self.clients = sessions, app, clients

    async def browser(self, email: str) -> _Browser:
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://signout-test")
        self.clients.append(client)
        return await _Browser(client, email).sign_in()


@contextlib.asynccontextmanager
async def _world(monkeypatch):
    async with _scratch_database() as sessions:
        async with sessions() as db:
            for name in ("ana", "ben"):
                org = models.Organization(id=uuid.uuid4(), name=name, api_key=f"key-{name}")
                db.add(org)
                await db.flush()
                db.add(
                    models.User(
                        email=f"{name}@example.com",
                        hashed_password=auth.get_password_hash(_PASSWORD),
                        role="admin",
                        is_active=True,
                        org_id=org.id,
                    )
                )
            await db.commit()

        async def scratch_db():
            async with sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(auth_router.router)
        app.include_router(ws_tickets.router, prefix="/api/v1")

        @app.get("/me")
        async def me(user: models.User = Depends(get_current_user_and_org)):
            return {"email": user.email}

        app.dependency_overrides[database.get_db] = scratch_db
        monkeypatch.setattr(database, "AsyncSessionLocal", sessions)
        clients: list[httpx.AsyncClient] = []
        try:
            yield _World(sessions, app, clients)
        finally:
            for client in clients:
                await client.aclose()


def _run(monkeypatch, scenario) -> None:
    async def main():
        async with _world(monkeypatch) as world:
            await scenario(world)

    asyncio.run(main())


async def _assert_signed_in(browser: _Browser) -> None:
    assert (await browser.get_me()).json() == {"email": browser.email}
    assert (await browser.ask_ticket()).status_code == 200


async def _assert_ended(browser: _Browser) -> None:
    for response in (await browser.get_me(), await browser.ask_ticket()):
        assert response.status_code == 401
        assert response.json() == _ENDED


class _Socket:
    """The server's side of a console page's live stream."""

    def __init__(self, ticket: str) -> None:
        self.query_params = {"ticket": ticket}
        self.accepted = asyncio.Event()
        self.hung_up = asyncio.Event()
        self.frames: list[dict] = []
        self.closed: int | None = None

    async def accept(self) -> None:
        self.accepted.set()

    async def send_json(self, frame: dict) -> None:
        self.frames.append(frame)

    async def receive(self) -> dict:
        await self.hung_up.wait()
        return {"type": "websocket.disconnect"}

    async def close(self, code: int, reason: str = "") -> None:
        self.closed = code


def test_signing_out_ends_that_session_and_no_other(monkeypatch):
    async def scenario(world):
        ana = await world.browser("ana@example.com")
        ana_phone = await world.browser("ana@example.com")
        ben = await world.browser("ben@example.com")
        ticket = (await ana.ask_ticket()).json()["ticket"]
        cookie = ana.cookie
        for browser in (ana, ana_phone, ben):
            await _assert_signed_in(browser)

        assert (await ana.sign_out()).status_code == 200

        await _assert_ended(ana)
        # A ticket minted before the sign-out is good for 45 more seconds by its
        # own clock.
        socket = _Socket(ticket)
        await agent_runtime.ws_incidents(socket)
        assert socket.closed == agent_runtime.WS_CLOSE_UNAUTHORIZED
        assert not socket.accepted.is_set()
        # Nor can a kept copy of the cookie bring it back.
        refused = await ana.refresh(cookie)
        assert (refused.status_code, refused.json()) == (401, _ENDED)

        for browser in (ana_phone, ben):
            await _assert_signed_in(browser)
            assert (await browser.refresh()).status_code == 200
            await _assert_signed_in(browser)

    _run(monkeypatch, scenario)


@pytest.mark.parametrize("credential", ["cookie", "bearer"])
def test_either_credential_alone_signs_out(monkeypatch, credential):
    async def scenario(world):
        ana = await world.browser("ana@example.com")
        if credential == "cookie":
            await ana.client.post("/auth/logout")
        else:
            ana.client.cookies.clear()
            await ana.sign_out()
        await _assert_ended(ana)

    _run(monkeypatch, scenario)


@pytest.mark.parametrize("quiet", [True, False], ids=["idle", "event-arrives"])
def test_signing_out_closes_an_open_stream_before_it_sends_more(monkeypatch, quiet):
    bus = live_events.InMemoryEventBus()
    monkeypatch.setattr(live_events, "get_event_bus", lambda: bus)
    # Idle: only the periodic check can notice. Otherwise: only the check made
    # before each event can, because the periodic one is an hour away.
    monkeypatch.setattr(agent_runtime, "WS_SESSION_CHECK_SECONDS", 0.02 if quiet else 3600)

    async def scenario(world):
        streams = {}
        for name in ("ana", "ben"):
            browser = await world.browser(f"{name}@example.com")
            socket = _Socket((await browser.ask_ticket()).json()["ticket"])
            task = asyncio.create_task(agent_runtime.ws_incidents(socket))
            await asyncio.wait_for(socket.accepted.wait(), 5)
            await asyncio.sleep(0.1)
            streams[name] = (browser, socket, task)
        ana, ana_socket, ana_task = streams["ana"]
        ben, ben_socket, ben_task = streams["ben"]

        await ana.sign_out()
        if not quiet:
            async with world.sessions() as db:
                orgs = (await db.execute(select(models.User.email, models.User.org_id))).all()
            for _email, org_id in orgs:
                await bus.publish(
                    "incidents", live_events.LiveEvent("opened", {}, org_id=str(org_id)).to_dict()
                )

        await asyncio.wait_for(ana_task, 5)
        assert ana_socket.closed == agent_runtime.WS_CLOSE_UNAUTHORIZED
        assert ana_socket.frames == []

        await asyncio.sleep(0.1)
        assert not ben_task.done()
        assert len(ben_socket.frames) == (0 if quiet else 1)
        ben_socket.hung_up.set()
        await asyncio.wait_for(ben_task, 5)
        assert ben_socket.closed is None

    _run(monkeypatch, scenario)


def test_a_sign_out_that_races_a_refresh_still_wins(monkeypatch):
    async def scenario(world):
        for _ in range(8):
            rate_limit._request_log.clear()
            ana = await world.browser("ana@example.com")
            cookie = ana.cookie
            headers = {"Cookie": f"{auth.REFRESH_COOKIE_NAME}={cookie}"}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=world.app), base_url="http://signout-test"
            ) as other_tab:
                refreshed, _ = await asyncio.gather(
                    other_tab.post("/auth/refresh", headers=headers), ana.sign_out()
                )
            await _assert_ended(ana)
            if refreshed.status_code == 200:
                ana.token = refreshed.json()["access_token"]
                await _assert_ended(ana)

    _run(monkeypatch, scenario)


def test_two_tabs_refreshing_together_both_stay_signed_in(monkeypatch):
    async def scenario(world):
        ana = await world.browser("ana@example.com")
        old = ana.cookie
        first = await ana.refresh()
        assert first.status_code == 200
        newest = ana.cookie

        second = await ana.refresh(old)
        assert second.status_code == 200
        # The first tab's response set the cookie both tabs share.
        assert "set-cookie" not in second.headers
        await _assert_signed_in(ana)
        assert (await ana.refresh(newest)).status_code == 200

    _run(monkeypatch, scenario)


@pytest.mark.parametrize("how", ["late", "two-rotations-old"])
def test_a_replayed_refresh_token_ends_the_session(monkeypatch, how):
    async def scenario(world):
        ana = await world.browser("ana@example.com")
        old = ana.cookie
        await ana.refresh()
        if how == "late":
            async with world.sessions() as db:
                await db.execute(
                    update(models.RefreshSession)
                    .where(models.RefreshSession.revoked.is_(False))
                    .values(created_at=datetime.now(timezone.utc) - timedelta(seconds=30))
                )
                await db.commit()
        else:
            await ana.refresh()

        replayed = await ana.refresh(old)
        assert replayed.status_code == 401
        assert replayed.json() == {"detail": "Refresh session reuse detected"}
        await _assert_ended(ana)

    _run(monkeypatch, scenario)


def test_a_password_change_ends_every_other_session_at_once(monkeypatch):
    async def scenario(world):
        ana = await world.browser("ana@example.com")
        ana_phone = await world.browser("ana@example.com")
        ben = await world.browser("ben@example.com")
        changed = await ana.client.post(
            "/auth/password",
            json={"current_password": _PASSWORD, "new_password": "a brand new secret"},
            headers=ana.bearer(),
        )
        assert changed.status_code == 200, changed.text

        await _assert_ended(ana_phone)
        await _assert_signed_in(ben)
        # This browser carries on with the cookie it was just given.
        assert (await ana.refresh()).status_code == 200
        await _assert_signed_in(ana)

    _run(monkeypatch, scenario)


def test_only_an_access_token_from_a_sign_in_is_an_api_credential(monkeypatch):
    async def scenario(world):
        ana = await world.browser("ana@example.com")
        ben = await world.browser("ben@example.com")
        # A ticket travels in a URL, so it lands in logs.
        ticket = (await ana.ask_ticket()).json()["ticket"]
        no_session = auth.create_access_token({"sub": ana.email})
        bens_session = auth.decode_access_token(ben.token)["sid"]
        borrowed = auth.create_access_token({"sub": ana.email, "sid": bens_session})
        for token in (ticket, no_session, borrowed):
            ana.token = token
            assert (await ana.get_me()).status_code == 401
            assert (await ana.ask_ticket()).status_code == 401

    _run(monkeypatch, scenario)


def test_a_session_ends_when_its_refresh_token_expires(monkeypatch):
    async def scenario(world):
        ana = await world.browser("ana@example.com")
        async with world.sessions() as db:
            user = await crud.get_user_by_email(db, ana.email)
            await db.execute(
                update(models.RefreshSession)
                .where(models.RefreshSession.user_id == user.id)
                .values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
            )
            await db.commit()
        await _assert_ended(ana)

    _run(monkeypatch, scenario)
