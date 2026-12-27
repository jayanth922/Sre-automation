"""A store that finds no Qdrant leaves nothing running behind it.

qdrant-client checks the server version on a thread of its own. The thread
outlived the test that opened the store and connected during a later one, which
then failed for a connection it never made.
"""

from __future__ import annotations

import pytest

from sre_agent.memory_store import MemoryStore
from sre_agent.runbook_index import RunbookIndex
from sre_agent.skill_store import SemanticSkillStore

NOTHING_LISTENS = "http://127.0.0.1:1"


@pytest.mark.parametrize("store", ["memory", "runbooks", "skills"])
def test_opening_a_store_starts_no_background_connection(store, monkeypatch, tmp_path):
    qdrant_remote = pytest.importorskip("qdrant_client.qdrant_remote")
    started = []

    class Recorded:
        def __init__(self, *args, **kwargs):
            started.append(kwargs.get("target"))

        def start(self):
            pass

    monkeypatch.setattr(qdrant_remote, "Thread", Recorded)
    if store == "memory":
        opened = MemoryStore(qdrant_url=NOTHING_LISTENS)
        assert not opened.embedding_available
    elif store == "runbooks":
        opened = RunbookIndex(qdrant_url=NOTHING_LISTENS)
        assert not opened.embedding_available
    else:
        opened = SemanticSkillStore(str(tmp_path / "skills.json"), qdrant_url=NOTHING_LISTENS)
        assert not opened._semantic_available
    assert started == []
