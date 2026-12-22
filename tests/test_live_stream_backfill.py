"""The live stream marks history it backfills to a fresh connection.

Producer side of the dashboard's `LiveEvent.replay` field. A console page
connects without a cursor right after fetching its current state, and the
server replays recent history to it. Unmarked, that history was
indistinguishable from news: every page load toasted past incidents and
refetched its data once per replayed frame. A reconnect that presents a
cursor is owed what it missed, so that replay goes out unmarked.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import WebSocketDisconnect

from sre_agent import agent_runtime, live_events


class _Socket:
    """Records frames; hangs up on the frame numbered `hang_up_after`."""

    def __init__(self, hang_up_after: int) -> None:
        self.frames: list[dict] = []
        self._hang_up_after = hang_up_after

    async def accept(self) -> None:
        return None

    async def send_json(self, frame: dict) -> None:
        self.frames.append(frame)
        if len(self.frames) == self._hang_up_after:
            raise WebSocketDisconnect()

    async def receive(self) -> dict:
        return await asyncio.Event().wait()  # the console sends nothing

    async def close(self, code: int, reason: str) -> None:
        raise AssertionError(f"the server hung up: {code} {reason}")


_CLAIMS = {"org_id": "org-a", "user_id": "user-a", "sid": "session-a"}


@pytest.fixture(autouse=True)
def _signed_in(monkeypatch):
    async def live(_claims):
        return True

    monkeypatch.setattr(agent_runtime, "_session_live", live)


def _run(monkeypatch, *, history: int, cursor_after: int | None):
    bus = live_events.InMemoryEventBus()
    monkeypatch.setattr(live_events, "get_event_bus", lambda: bus)

    async def scenario():
        published = [
            await bus.publish(
                "incidents",
                live_events.LiveEvent("opened", {"n": n}, org_id="org-a").to_dict(),
            )
            for n in range(history)
        ]
        cursor = None if cursor_after is None else published[cursor_after]["cursor"]
        backlog = history if cursor_after is None else history - cursor_after - 1
        socket = _Socket(hang_up_after=backlog + 1)
        stream = asyncio.create_task(
            agent_runtime._stream(socket, "incidents", cursor=cursor, claims=_CLAIMS)
        )
        while len(socket.frames) < backlog:
            await asyncio.sleep(0)
        await bus.publish(
            "incidents",
            live_events.LiveEvent("resolved", {"n": "live"}, org_id="org-a").to_dict(),
        )
        await asyncio.wait_for(stream, timeout=5)
        return socket.frames

    return asyncio.run(scenario())


def test_a_fresh_connection_gets_its_history_marked_and_live_events_unmarked(monkeypatch):
    frames = _run(monkeypatch, history=3, cursor_after=None)

    assert [frame["payload"]["n"] for frame in frames] == [0, 1, 2, "live"]
    assert [frame.get("replay") for frame in frames] == [True, True, True, None]


def test_a_resumed_connection_gets_what_it_missed_unmarked(monkeypatch):
    frames = _run(monkeypatch, history=3, cursor_after=0)

    assert [frame["payload"]["n"] for frame in frames] == [1, 2, "live"]
    assert all("replay" not in frame for frame in frames)


def test_marking_backfill_leaves_the_bus_history_untouched(monkeypatch):
    bus = live_events.InMemoryEventBus()
    monkeypatch.setattr(live_events, "get_event_bus", lambda: bus)

    async def scenario():
        await bus.publish(
            "incidents",
            live_events.LiveEvent("opened", {"n": 0}, org_id="org-a").to_dict(),
        )
        socket = _Socket(hang_up_after=1)
        try:
            await agent_runtime._stream(socket, "incidents", claims=_CLAIMS)
        except WebSocketDisconnect:
            pass
        return await bus.replay("incidents")

    history = asyncio.run(scenario())

    assert "replay" not in history[0]
