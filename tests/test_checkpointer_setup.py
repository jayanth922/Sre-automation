#!/usr/bin/env python3
"""The saved-run tables exist before the API takes its first request.

LangGraph builds their indexes with CREATE INDEX CONCURRENTLY, which waits for
every open transaction. On a new database the first investigation used to do
that, while status polls held transactions open and waited for the agent: the
two waited on each other, the connection pool emptied, and no incident could
be investigated.
"""

import asyncio
import contextlib

import pytest
from sqlalchemy import text
from test_first_run_claim import _DATABASE_URL, _postgres_reachable, _scratch_database

from sre_agent import checkpointer

pytestmark = pytest.mark.skipif(
    not _DATABASE_URL.startswith("postgresql"),
    reason="needs a live Postgres: the wait is on real transactions",
)


@pytest.fixture(autouse=True)
def _postgres(monkeypatch):
    if not _postgres_reachable():
        pytest.skip("no Postgres is reachable at DATABASE_URL")
    monkeypatch.setenv("CHECKPOINTER_ENABLED", "true")
    monkeypatch.setenv("CHECKPOINTER_BACKEND", "postgres")


@contextlib.asynccontextmanager
async def _new_database(monkeypatch):
    async with _scratch_database() as sessions:
        url = sessions.kw["bind"].url.render_as_string(hide_password=False)
        monkeypatch.setenv("CHECKPOINTER_POSTGRES_URI", url)
        yield sessions


async def _open_the_saver():
    """What the first investigation does; closed again so the database can go."""
    await checkpointer._postgres_saver()
    await checkpointer._OPEN_CHECKPOINTER_CONTEXTS.pop().__aexit__(None, None, None)


async def _index_states(sessions):
    async with sessions() as db:
        rows = await db.execute(
            text(
                "SELECT i.relname, x.indisvalid FROM pg_index x"
                " JOIN pg_class i ON i.oid = x.indexrelid"
                " WHERE i.relname LIKE 'checkpoint%thread_id_idx'"
            )
        )
        return dict(rows.all())


def test_an_open_request_does_not_hold_up_the_first_investigation(monkeypatch):
    async def run():
        async with _new_database(monkeypatch) as sessions:
            await checkpointer.prepare_checkpointer()
            async with sessions() as waiting_request:
                await waiting_request.execute(text("SELECT 1"))
                await asyncio.wait_for(_open_the_saver(), timeout=10)

    asyncio.run(run())


def test_without_the_startup_step_the_two_wait_on_each_other(monkeypatch):
    """The failure itself, so the test above is known to exercise it."""

    async def run():
        async with _new_database(monkeypatch) as sessions:
            async with sessions() as waiting_request:
                await waiting_request.execute(text("SELECT count(*) FROM incidents"))
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(_open_the_saver(), timeout=3)

    asyncio.run(run())


def test_an_index_left_half_built_is_finished_at_the_next_start(monkeypatch):
    async def run():
        async with _new_database(monkeypatch) as sessions:
            async with sessions() as waiting_request:
                await waiting_request.execute(text("SELECT count(*) FROM incidents"))
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(_open_the_saver(), timeout=3)
            assert False in (await _index_states(sessions)).values()

            await checkpointer.prepare_checkpointer()

            states = await _index_states(sessions)
            assert len(states) == 3 and all(states.values())

    asyncio.run(run())


def test_other_backends_have_nothing_to_prepare(monkeypatch):
    monkeypatch.setenv("CHECKPOINTER_BACKEND", "memory")
    monkeypatch.setenv("CHECKPOINTER_POSTGRES_URI", "postgresql://nobody@localhost:1/none")
    asyncio.run(checkpointer.prepare_checkpointer())
