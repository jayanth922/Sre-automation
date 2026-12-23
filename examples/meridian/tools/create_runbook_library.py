#!/usr/bin/env python3
"""Create the Meridian runbook database in Notion and fill it.

`publish_meridian_runbooks.py` replaces the bodies of pages that already exist.
This is for when there is nothing to replace: a new workspace, or a deleted
database. It creates the "SRE Runbooks" database under a page shared with the
connection, then adds the curated runbooks with every property set.

**This writes to Notion and is outward-facing.** It is a dry run unless
`--confirm` is passed.

Where the pages come from
-------------------------
Each page is a file in `examples/meridian/runbooks/`: a title, its properties
and its body. The v3 corpus snapshot decides which titles belong to the library
and supplies the properties a file leaves out (Tags, Environment). `RB-AUTO`
pages are left out: they are unreviewed drafts and authorize nothing.

Re-running is safe. An existing "SRE Runbooks" database is reused, missing
properties and pages are added, and a page that is already there is never
changed. Every page is then read back and compared, so a page that differs is
reported rather than overwritten.

Usage (on a host with the platform database and CREDENTIAL_ENCRYPTION_KEY):
    python examples/meridian/tools/create_runbook_library.py --cluster-id <uuid>
    python examples/meridian/tools/create_runbook_library.py --cluster-id <uuid> --confirm
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "examples" / "meridian" / "tools"))

from publish_meridian_runbooks import _round_trips, _title_of, split_draft  # noqa: E402

from sre_agent.notion_runbooks import (  # noqa: E402
    _BASE,
    NOTION_PAGE_SIZE,
    _all_block_children,
    _all_database_pages,
    _append_children,
    _blocks_to_display_markdown,
    _find,
    _headers,
    _markdown_to_blocks,
    _page_to_runbook,
    _prop_text,
    _property_value,
)

DATABASE_TITLE = "SRE Runbooks"
DEFAULT_DRAFTS = REPO / "examples" / "meridian" / "runbooks"
DEFAULT_SNAPSHOT = (
    REPO / "evals" / "benchmarks" / "datasets" / "v3" / "runbook_corpus_snapshot.json"
)

# Every column besides the title, and the type it gets in a new database.
PROPERTY_TYPES = {
    "Alert Name": "rich_text",
    "Service": "rich_text",
    "Incident Type": "select",
    "Severity": "select",
    "Owner Team": "select",
    "Tags": "multi_select",
    "Environment": "select",
    "Escalation Channel": "rich_text",
}


@dataclass(frozen=True)
class Entry:
    title: str
    properties: Dict[str, str]
    body: str
    source: str


def load_library(snapshot: Path, drafts: Path) -> List[Entry]:
    """The curated runbooks, each with its properties and newest body."""
    bodies = {}
    for path in sorted(drafts.glob("*.md")):
        text = path.read_text()
        bodies[_title_of(text)] = (*split_draft(text), path.name)

    entries = []
    for page in json.loads(snapshot.read_text())["pages"]:
        title = page["properties"]["Name"]
        if title.startswith("RB-AUTO"):
            continue
        if title not in bodies:
            raise SystemExit(f"no draft for {title!r} in {drafts}")
        written, body, source = bodies.pop(title)
        properties = {
            name: value
            for name in PROPERTY_TYPES
            if (value := written.get(name) or page["properties"].get(name))
        }
        empty = [name for name in PROPERTY_TYPES if name not in properties]
        if empty:
            raise SystemExit(f"{source} leaves these properties empty: {empty}")
        entries.append(Entry(title, properties, body, source))

    if bodies:
        raise SystemExit(f"drafts with no page in the snapshot: {sorted(bodies)}")
    broken = [e.title for e in entries if not _round_trips(e.body)]
    if broken:
        raise SystemExit(f"these do not survive the Notion block round trip: {broken}")
    return entries


def _text(parts: List[Dict[str, Any]]) -> str:
    return "".join(x.get("plain_text", "") for x in parts)


async def _visible(client: httpx.AsyncClient, api_key: str, kind: str) -> List[Dict[str, Any]]:
    """Every page or database that has been shared with the connection."""
    found: List[Dict[str, Any]] = []
    cursor: Optional[str] = None
    while True:
        body: Dict[str, Any] = {
            "page_size": NOTION_PAGE_SIZE,
            "filter": {"property": "object", "value": kind},
        }
        if cursor:
            body["start_cursor"] = cursor
        resp = await client.post(f"{_BASE}/search", headers=_headers(api_key), json=body)
        resp.raise_for_status()
        payload = resp.json()
        found.extend(payload["results"])
        cursor = payload.get("next_cursor")
        if not payload.get("has_more") or not cursor:
            return found


async def _find_database(client: httpx.AsyncClient, api_key: str) -> Optional[Dict[str, Any]]:
    matches = [
        d
        for d in await _visible(client, api_key, "database")
        if _text(d.get("title", [])) == DATABASE_TITLE and not d.get("archived")
    ]
    if len(matches) > 1:
        raise SystemExit(f"{len(matches)} databases are titled {DATABASE_TITLE!r}; keep one")
    return matches[0] if matches else None


async def _find_parent(
    client: httpx.AsyncClient, api_key: str, wanted: Optional[str]
) -> Dict[str, Any]:
    pages = [
        p
        for p in await _visible(client, api_key, "page")
        if p["parent"].get("type") != "database_id" and not p.get("archived")
    ]
    if wanted:
        pages = [p for p in pages if p["id"].replace("-", "") == wanted.replace("-", "")]
    if len(pages) == 1:
        return pages[0]
    if not pages:
        raise SystemExit("the connection can't see a page to put the database in; share one with it")
    listing = "\n".join(f"  {p['id']}  {_page_to_runbook(p)['title']}" for p in pages)
    raise SystemExit(f"several pages are shared; choose one with --parent-page-id:\n{listing}")


async def _create_database(client: httpx.AsyncClient, api_key: str, parent_id: str) -> Dict[str, Any]:
    resp = await client.post(
        f"{_BASE}/databases",
        headers=_headers(api_key),
        json={
            "parent": {"type": "page_id", "page_id": parent_id},
            "title": [{"type": "text", "text": {"content": DATABASE_TITLE}}],
            "properties": {
                "Name": {"title": {}},
                **{name: {kind: {}} for name, kind in PROPERTY_TYPES.items()},
            },
        },
    )
    resp.raise_for_status()
    return resp.json()


async def _add_properties(
    client: httpx.AsyncClient, api_key: str, database: Dict[str, Any], missing: List[str]
) -> Dict[str, Any]:
    resp = await client.patch(
        f"{_BASE}/databases/{database['id']}",
        headers=_headers(api_key),
        json={"properties": {name: {PROPERTY_TYPES[name]: {}} for name in missing}},
    )
    resp.raise_for_status()
    return resp.json()


async def _create_page(
    client: httpx.AsyncClient, api_key: str, database: Dict[str, Any], entry: Entry
) -> None:
    schema = database["properties"]
    by_lower = {name.lower(): name for name in schema}
    title_key = next(name for name, prop in schema.items() if prop["type"] == "title")
    properties: Dict[str, Any] = {
        title_key: {"title": [{"type": "text", "text": {"content": entry.title}}]}
    }
    for name, value in entry.properties.items():
        key = by_lower[name.lower()]
        properties[key] = _property_value(schema[key]["type"], value)

    blocks = _markdown_to_blocks(entry.body)
    resp = await client.post(
        f"{_BASE}/pages",
        headers=_headers(api_key),
        json={
            "parent": {"database_id": database["id"]},
            "properties": properties,
            "children": blocks[:NOTION_PAGE_SIZE],
        },
    )
    resp.raise_for_status()
    page_id = resp.json()["id"]
    try:
        await _append_children(client, api_key, page_id, blocks[NOTION_PAGE_SIZE:])
    except Exception:
        # A runbook missing its tail must not be left looking published.
        undo = await client.patch(
            f"{_BASE}/pages/{page_id}", headers=_headers(api_key), json={"archived": True}
        )
        undo.raise_for_status()
        raise


async def verify(
    client: httpx.AsyncClient, api_key: str, database_id: str, entries: List[Entry]
) -> List[str]:
    """What Notion serves back, compared with what was meant to be written."""
    problems = []
    pages: Dict[str, List[Dict[str, Any]]] = {}
    for page in await _all_database_pages(client, api_key, database_id):
        pages.setdefault(_page_to_runbook(page)["title"], []).append(page)
    for entry in entries:
        found = pages.get(entry.title, [])
        if len(found) != 1:
            problems.append(f"{entry.title}: {len(found)} pages with this title, expected 1")
            continue
        page = found[0]
        for name in PROPERTY_TYPES:
            served = _prop_text(_find(page["properties"], name))
            if served != entry.properties.get(name, ""):
                problems.append(f"{entry.title}: {name} reads back as {served!r}")
        blocks = await _all_block_children(client, api_key, page["id"])
        if _blocks_to_display_markdown(blocks).strip() != entry.body.strip():
            problems.append(f"{entry.title}: the body reads back differently")
    return problems


async def run(
    client: httpx.AsyncClient,
    api_key: str,
    entries: List[Entry],
    *,
    parent_page_id: Optional[str] = None,
    confirm: bool = False,
) -> int:
    database = await _find_database(client, api_key)
    missing: List[str] = []
    present: set = set()
    parent: Optional[Dict[str, Any]] = None
    if database:
        have = {name.lower() for name in database["properties"]}
        missing = [name for name in PROPERTY_TYPES if name.lower() not in have]
        present = {
            _page_to_runbook(p)["title"]
            for p in await _all_database_pages(client, api_key, database["id"])
        }
        print(f"using the existing {DATABASE_TITLE!r} database")
        if missing:
            print(f"  to add: {', '.join(missing)}")
    else:
        parent = await _find_parent(client, api_key, parent_page_id)
        print(f"to create: {DATABASE_TITLE!r} under the page {_page_to_runbook(parent)['title']!r}")

    for entry in entries:
        state = "already there" if entry.title in present else "to create"
        print(f"  {state:13} {entry.title}  [{entry.source}]")

    if not confirm:
        print("\nDry run. Nothing was written. Re-run with --confirm to write.")
        return 0

    if parent:
        database = await _create_database(client, api_key, parent["id"])
    elif missing:
        database = await _add_properties(client, api_key, database, missing)
    print(f"\ndatabase id: {database['id']}")

    for entry in entries:
        if entry.title not in present:
            await _create_page(client, api_key, database, entry)
            print(f"  created {entry.title}")

    problems = await verify(client, api_key, database["id"], entries)
    if problems:
        print("\nNOTION DOES NOT MATCH:")
        for problem in problems:
            print(f"  - {problem}")
        return 1
    print(f"\nRead back from Notion: all {len(entries)} pages match, properties and bodies.")
    return 0


def _api_key(args: argparse.Namespace) -> str:
    """The token, from the environment or the cluster's encrypted column."""
    if args.cluster_id:
        from backend.database import SessionLocal  # noqa: PLC0415
        from backend.models import Cluster  # noqa: PLC0415

        with SessionLocal() as session:
            cluster = session.get(Cluster, args.cluster_id)
            key = (cluster.notion_api_key or "") if cluster else ""
    else:
        key = os.getenv("NOTION_API_KEY", "")
    key = key.strip()
    # A masked form field can be autofilled with some other password, and
    # whatever is stored here gets sent to Notion.
    if not key.startswith(("ntn_", "secret_")):
        raise SystemExit("no Notion token: pass --cluster-id for a cluster that has one")
    return key


async def _main(args: argparse.Namespace) -> int:
    entries = load_library(args.snapshot, args.drafts)
    api_key = _api_key(args)
    async with httpx.AsyncClient(timeout=30.0) as client:
        return await run(
            client,
            api_key,
            entries,
            parent_page_id=args.parent_page_id,
            confirm=args.confirm,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cluster-id", help="read the token from the platform database")
    parser.add_argument("--parent-page-id", help="needed only if several pages are shared")
    parser.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT)
    parser.add_argument("--drafts", type=Path, default=DEFAULT_DRAFTS)
    parser.add_argument(
        "--confirm", action="store_true", help="actually write to Notion (default is a dry run)"
    )
    return asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
