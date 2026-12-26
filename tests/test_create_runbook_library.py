"""Rebuilding the runbook database from the repo, against an in-memory Notion.

The database was deleted once, and nothing in the repo could recreate it. These
tests hold the two things a rebuild has to get right: the properties search
ranks on, and bodies that come back whole.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List

import httpx
import pytest

from sre_agent.runbook_authority import applicable_runbooks, parse_runbook

REPO = Path(__file__).resolve().parent.parent
TOOL = REPO / "examples" / "meridian" / "tools" / "create_runbook_library.py"
spec = importlib.util.spec_from_file_location("create_runbook_library", TOOL)
library = importlib.util.module_from_spec(spec)
sys.modules["create_runbook_library"] = library
spec.loader.exec_module(library)

ENTRIES = library.load_library(library.DEFAULT_DRAFTS)
# Longer than one Notion request, so the paging and the append are exercised.
ENTRIES[-1] = replace(ENTRIES[-1], body="\n\n".join(f"line {i}" for i in range(150)))
PARENT = {
    "object": "page",
    "id": "parent-1",
    "parent": {"type": "workspace", "workspace": True},
    "properties": {"title": {"type": "title", "title": [{"plain_text": "Sentinel"}]}},
}


def _echo(value: Any) -> Any:
    """Notion returns rich text with `plain_text` filled in."""
    if isinstance(value, list):
        return [_echo(v) for v in value]
    if isinstance(value, dict):
        out = {k: _echo(v) for k, v in value.items()}
        if "text" in out and "content" in (out["text"] or {}):
            out["plain_text"] = out["text"]["content"]
            out["href"] = (out["text"].get("link") or {}).get("url")
        return out
    return value


class FakeNotion:
    """The few endpoints the tool uses, with Notion's 100-item limits."""

    def __init__(self, pages: List[Dict[str, Any]], fail_append: bool = False) -> None:
        self.shared = pages
        self.databases: Dict[str, Dict[str, Any]] = {}
        self.pages: Dict[str, Dict[str, Any]] = {}
        self.blocks: Dict[str, List[Dict[str, Any]]] = {}
        self.writes: List[str] = []
        self.fail_append = fail_append

    def _page_of(self, items: List[Any], start: int) -> httpx.Response:
        end = start + 100
        more = end < len(items)
        return httpx.Response(
            200,
            json={
                "results": items[start:end],
                "has_more": more,
                "next_cursor": str(end) if more else None,
            },
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        body = json.loads(request.content or b"{}")
        parts = path.strip("/").split("/")
        if path == "/search":
            kind = body["filter"]["value"]
            items = self.shared if kind == "page" else list(self.databases.values())
            return self._page_of(items, int(body.get("start_cursor", 0)))
        if parts[0] == "databases" and parts[-1] == "query":
            live = [p for p in self.pages.values() if not p.get("archived")]
            return self._page_of(live, int(body.get("start_cursor", 0)))
        if parts[0] == "blocks" and request.method == "GET":
            start = int(request.url.params.get("start_cursor", 0))
            return self._page_of(self.blocks[parts[1]], start)

        self.writes.append(f"{request.method} {path}")
        if len(body.get("children", [])) > 100:
            return httpx.Response(400, json={"code": "validation_error"})
        if parts[0] == "databases":
            database = self.databases.setdefault(
                parts[1] if len(parts) > 1 else "db-1",
                {"object": "database", "id": "db-1", "title": _echo(body.get("title")), "properties": {}},
            )
            for name, config in body["properties"].items():
                database["properties"][name] = {"type": next(iter(config))}
            return httpx.Response(200, json=database)
        if parts[0] == "blocks":
            if self.fail_append:
                return httpx.Response(500, json={})
            self.blocks[parts[1]].extend(_echo(body["children"]))
            return httpx.Response(200, json={})
        if len(parts) > 1:
            self.pages[parts[1]].update(body)
            return httpx.Response(200, json=self.pages[parts[1]])
        page_id = f"page-{len(self.pages) + 1}"
        schema = self.databases["db-1"]["properties"]
        self.pages[page_id] = {
            "object": "page",
            "id": page_id,
            "properties": {
                k: {"type": schema[k]["type"], **_echo(v)} for k, v in body["properties"].items()
            },
        }
        self.blocks[page_id] = _echo(body["children"])
        return httpx.Response(200, json=self.pages[page_id])


def _run(notion: FakeNotion, **kwargs: Any) -> int:
    async def go() -> int:
        async with httpx.AsyncClient(transport=httpx.MockTransport(notion)) as client:
            return await library.run(client, "ntn_test", ENTRIES, **kwargs)

    return asyncio.run(go())


def test_the_library_is_every_runbook_in_the_folder():
    assert len(ENTRIES) == 19
    by_title = {e.title: e for e in ENTRIES}
    error_rate = by_title["Checkout is failing orders"]
    assert error_rate.source == "checkout-failing-orders.md"
    assert "CheckoutHighErrorRate" in error_rate.properties["Alert Name"]
    assert not any(e.title.startswith("RB-AUTO") for e in ENTRIES)


def test_no_page_is_created_with_an_empty_property():
    for entry in ENTRIES:
        assert set(entry.properties) == set(library.PROPERTY_TYPES), entry.title
        assert all(entry.properties.values()), entry.title


def test_a_runbook_with_a_property_missing_is_refused(tmp_path):
    (tmp_path / "page.md").write_text("# A page\n\n**Service:** checkout-service\n\n## Summary\n")
    with pytest.raises(SystemExit, match="page.md leaves these properties empty: .*Alert Name"):
        library.load_library(tmp_path)


def test_an_empty_folder_is_refused(tmp_path):
    with pytest.raises(SystemExit, match="no runbooks in"):
        library.load_library(tmp_path)


def test_a_checkout_error_rate_alert_may_be_rolled_back():
    runbooks = [
        parse_runbook(e.title, e.body, alert_names=[e.properties.get("Alert Name", "")])
        for e in ENTRIES
    ]
    applicable = applicable_runbooks(runbooks, "CheckoutHighErrorRate")
    assert [r.title for r in applicable] == ["Checkout is failing orders"]
    assert any(b.covers("rollback_deployment", "checkout-service") for b in applicable[0].branches)


def test_a_dry_run_writes_nothing(capsys):
    notion = FakeNotion([PARENT])
    assert _run(notion) == 0
    assert notion.writes == []
    assert "Dry run" in capsys.readouterr().out


def test_it_creates_every_page_whole_and_a_second_run_writes_nothing(capsys):
    notion = FakeNotion([PARENT])
    assert _run(notion, confirm=True) == 0
    assert len(notion.pages) == 19
    assert max(len(b) for b in notion.blocks.values()) > 100
    assert "all 19 pages match" in capsys.readouterr().out

    notion.writes.clear()
    assert _run(notion, confirm=True) == 0
    assert notion.writes == []


def test_a_page_someone_edited_is_reported_and_left_alone(capsys):
    notion = FakeNotion([PARENT])
    _run(notion, confirm=True)
    notion.writes.clear()
    notion.blocks["page-1"].pop()
    assert _run(notion, confirm=True) == 1
    assert "body reads back differently" in capsys.readouterr().out
    assert notion.writes == []


def test_missing_columns_are_added_to_an_existing_database():
    notion = FakeNotion([PARENT])
    _run(notion, confirm=True)
    del notion.databases["db-1"]["properties"]["Area"]
    notion.writes.clear()
    _run(notion, confirm=True)
    assert notion.writes == ["PATCH /databases/db-1"]
    assert notion.databases["db-1"]["properties"]["Area"] == {"type": "select"}


def test_a_half_written_page_is_archived():
    notion = FakeNotion([PARENT], fail_append=True)
    with pytest.raises(httpx.HTTPStatusError):
        _run(notion, confirm=True)
    last = list(notion.pages.values())[-1]
    assert last["archived"] is True


@pytest.mark.parametrize(
    "pages, message", [([], "share one"), ([PARENT, {**PARENT, "id": "p2"}], "--parent-page-id")]
)
def test_it_will_not_guess_where_the_database_goes(pages, message):
    with pytest.raises(SystemExit, match=message):
        _run(FakeNotion(pages), confirm=True)


def test_a_value_that_is_not_a_notion_token_is_never_used(monkeypatch):
    monkeypatch.setenv("NOTION_API_KEY", "some-autofilled-password")
    args = type("Args", (), {"cluster_id": None})()
    with pytest.raises(SystemExit, match="no Notion token"):
        library._api_key(args)
