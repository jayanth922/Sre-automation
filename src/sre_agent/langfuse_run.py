"""Read one incident's run back from its organization's Langfuse project.

Every trace of an incident carries ``session_id = incident id`` (tracing.py),
so the session is the whole run: the investigation, and each resume after an
approval. The session only *finds* those traces: Langfuse puts the id on a
trace's outermost observations and not on the model and tool calls inside, so
the figures are read trace by trace. This gives them and the links to open.

API shapes are from https://cloud.langfuse.com/generated/api/openapi.yml:
``/projects`` names the project a key pair belongs to, and
``/v2/observations`` is the read path without the ten-minute delay. A
self-hosted Langfuse may not serve v2; the links still work there, so that is
reported as "no figures" and not as a failure of the connection.

Nothing here writes, and nothing raises: the page shows ``detail`` instead.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import httpx

from .tenant_http import tenant_client
from .tenant_url import UnsafeTenantURLError, check_tenant_url

logger = logging.getLogger(__name__)

DEFAULT_HOST = "https://cloud.langfuse.com"
TIMEOUT_SECONDS = 15.0
PAGE_SIZE = 1000
MAX_PAGES = 5
MAX_TRACES = 40
TRACES_AT_ONCE = 5


def _parse(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _tokens(row: Dict[str, Any]) -> int:
    usage = row.get("usageDetails")
    if not isinstance(usage, dict):
        return 0
    if "total" in usage:
        return int(_number(usage["total"]))
    return int(sum(_number(v) for v in usage.values()))


def summarize(rows: List[Dict[str, Any]], project_url: str) -> Dict[str, Any]:
    """Observations of one session, added up per trace and per model."""
    traces: Dict[str, Dict[str, Any]] = {}
    models: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        trace_id = str(row.get("traceId") or "")
        if not trace_id:
            continue
        trace = traces.setdefault(
            trace_id,
            {
                "id": trace_id,
                "name": None,
                "url": f"{project_url}/traces/{quote(trace_id, safe='')}",
                "started_at": None,
                "ended_at": None,
                "observations": 0,
                "model_calls": 0,
                "tool_calls": 0,
                "errors": 0,
                "tokens": 0,
                "cost_usd": 0.0,
            },
        )
        trace["name"] = trace["name"] or row.get("traceName")
        start = _parse(row.get("startTime"))
        end = _parse(row.get("endTime")) or start
        if start and (trace["started_at"] is None or start < trace["started_at"]):
            trace["started_at"] = start
        if end and (trace["ended_at"] is None or end > trace["ended_at"]):
            trace["ended_at"] = end
        trace["observations"] += 1
        if row.get("level") == "ERROR":
            trace["errors"] += 1
        if row.get("type") == "TOOL":
            trace["tool_calls"] += 1
        if row.get("type") != "GENERATION":
            continue
        cost, tokens = _number(row.get("totalCost")), _tokens(row)
        trace["model_calls"] += 1
        trace["tokens"] += tokens
        trace["cost_usd"] += cost
        name = str(row.get("model") or "model not named")
        model = models.setdefault(name, {"name": name, "calls": 0, "tokens": 0, "cost_usd": 0.0})
        model["calls"] += 1
        model["tokens"] += tokens
        model["cost_usd"] += cost

    ordered = sorted(traces.values(), key=lambda t: (t["started_at"] is None, str(t["started_at"])))
    for trace in ordered:
        for key in ("started_at", "ended_at"):
            trace[key] = trace[key].isoformat() if trace[key] else None
    return {
        "traces": ordered,
        "models": sorted(models.values(), key=lambda m: -m["cost_usd"]),
    }


def _result(state: str, detail: Optional[str] = None, **extra: Any) -> Dict[str, Any]:
    return {
        "state": state,
        "detail": detail,
        "project_name": None,
        "session_url": None,
        "traces": [],
        "models": [],
        "partial": False,
        **extra,
    }


class LangfuseKeysError(ValueError):
    """The keys do not work; the message is ready to show to the admin."""


async def check_keys(
    public_key: str, secret_key: str, host: Optional[str]
) -> Tuple[Optional[str], str]:
    """(address to save, project name) once Langfuse accepts the keys.

    Tracing swallows its own failures, so a wrong key saved without a check
    reads "connected" while every run goes untraced.
    """
    # A self-hosted server may use keys of any shape, so only a swap is refused.
    if public_key.startswith("sk-lf-") or secret_key.startswith("pk-lf-"):
        raise LangfuseKeysError("The two keys are swapped. The public key starts with pk-lf-.")
    host = (host or "").strip().rstrip("/") or None
    if host and "://" not in host:
        host = f"https://{host}"
    try:
        base = check_tenant_url(host or DEFAULT_HOST, "Langfuse address")
        async with tenant_client(TIMEOUT_SECONDS) as client:
            answer = await client.get(
                f"{base}/api/public/projects", auth=httpx.BasicAuth(public_key, secret_key)
            )
            if answer.status_code in (401, 403):
                raise LangfuseKeysError(
                    "Langfuse did not accept these keys. Check both, and that the region is the one your project is in."
                )
            answer.raise_for_status()
            project = (answer.json().get("data") or [None])[0]
    except UnsafeTenantURLError as exc:
        raise LangfuseKeysError(str(exc)) from exc
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        if isinstance(exc, LangfuseKeysError):
            raise
        raise LangfuseKeysError("Langfuse could not be reached at this address. Nothing was saved.") from exc
    if not isinstance(project, dict) or not project.get("id"):
        raise LangfuseKeysError("These keys belong to no project. Create them in a project's settings.")
    return host, str(project.get("name") or project["id"])


async def _observations(
    client: httpx.AsyncClient, url: str, auth: httpx.BasicAuth, params: Dict[str, Any]
) -> Optional[Tuple[List[Dict[str, Any]], bool]]:
    """(rows, whether more were left unread), or None where v2 is not served."""
    rows: List[Dict[str, Any]] = []
    cursor: Optional[str] = None
    for _ in range(MAX_PAGES):
        page = await client.get(
            url,
            params={**params, "limit": PAGE_SIZE, **({"cursor": cursor} if cursor else {})},
            auth=auth,
        )
        if page.status_code == 404:
            return None
        page.raise_for_status()
        body = page.json()
        rows.extend(r for r in body.get("data") or [] if isinstance(r, dict))
        cursor = (body.get("meta") or {}).get("cursor")
        if not cursor:
            break
    return rows, bool(cursor)


async def read_run(
    *,
    public_key: Optional[str],
    secret_key: Optional[str],
    host: Optional[str],
    incident_id: str,
    since: Optional[datetime] = None,
) -> Dict[str, Any]:
    """``state`` is ``not_connected``, ``error``, ``empty`` or ``ready``."""
    if not (public_key and secret_key):
        return _result("not_connected")
    try:
        base = check_tenant_url(host or DEFAULT_HOST, "Langfuse address")
    except UnsafeTenantURLError as exc:
        return _result("error", str(exc))

    auth = httpx.BasicAuth(public_key, secret_key)
    try:
        async with tenant_client(TIMEOUT_SECONDS) as client:
            answer = await client.get(f"{base}/api/public/projects", auth=auth)
            if answer.status_code in (401, 403):
                return _result("error", "Langfuse did not accept the saved keys.")
            answer.raise_for_status()
            project = (answer.json().get("data") or [None])[0]
            if not isinstance(project, dict) or not project.get("id"):
                return _result("error", "Langfuse named no project for the saved keys.")
            project_url = f"{base}/project/{quote(str(project['id']), safe='')}"
            links = {
                "project_name": project.get("name"),
                "session_url": f"{project_url}/sessions/{quote(incident_id, safe='')}",
            }

            window: Dict[str, Any] = {}
            if since is not None:
                window["fromStartTime"] = (since - timedelta(minutes=5)).isoformat()
            url = f"{base}/api/public/v2/observations"
            found = await _observations(
                client, url, auth, {"sessionId": incident_id, "fields": "core,basic", **window}
            )
            if found is None:
                return _result(
                    "error",
                    "This Langfuse version does not serve run figures. The link still opens the run.",
                    **links,
                )
            heads, partial = found
            trace_ids = list(dict.fromkeys(str(r["traceId"]) for r in heads if r.get("traceId")))
            partial = partial or len(trace_ids) > MAX_TRACES
            gate = asyncio.Semaphore(TRACES_AT_ONCE)

            async def one_trace(trace_id: str) -> Tuple[List[Dict[str, Any]], bool]:
                async with gate:
                    read = await _observations(
                        client,
                        url,
                        auth,
                        {
                            "traceId": trace_id,
                            "fields": "core,basic,model,usage,trace_context",
                            **window,
                        },
                    )
                return read if read is not None else ([], True)

            read = await asyncio.gather(*(one_trace(t) for t in trace_ids[:MAX_TRACES]))
            rows = [row for trace_rows, _ in read for row in trace_rows]
            partial = partial or any(cut for _, cut in read)
    except Exception as exc:
        # The message can carry the address; the type is enough to act on.
        logger.warning("Langfuse run not read for incident %s: %s", incident_id, type(exc).__name__)
        return _result("error", "Langfuse could not be read just now.")

    if not rows:
        # No link: a session that was never recorded opens on an error page.
        return _result("empty", project_name=links["project_name"], partial=partial)
    return _result("ready", partial=partial, **links, **summarize(rows, project_url))
