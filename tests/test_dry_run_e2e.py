#!/usr/bin/env python3
"""The $0 dry run: one incident through the real graph, offline and unbilled.

A bad deploy's alert goes in. The real graph investigates it, the real runbook
authority licenses a rollback, and the approval interrupt holds it. A resume
mirrors ``decide_action_approval``. The real Temporal workflow code then runs
the action through the real mutation gateway into the real executor MCP tools,
and the incident's own alert is re-read until it clears.

Only the system's edges are replaced, each at the narrowest seam:

- The model: a fake Anthropic Messages API behind the HTTP transports. The
  router, the model catalog, the spend guard, LiteLLM or the anthropic SDK,
  and accounting all run unchanged, and the test runs once per backend. The
  fake enforces the API's request contract and simulates prompt caching.
- The cluster: the executor MCP server over ``FakeApps``.
- Prometheus, Loki and the runbook store: one ``World``. Its readings follow
  the deployment's live template, so the probe clears only if the rollback
  really landed.
- Postgres (approvals, checkpoints, evidence artifacts, the timeline), Redis
  (spend ledger, idempotency), Qdrant (incident memory) and the Temporal
  server: in-memory stand-ins with the same contracts. Workflow inputs and
  results cross Temporal's real data converter.
- Time: verification runs at its production defaults on a virtual clock.

Every socket connect and DNS lookup is refused and recorded, and the test
requires none. Every model request is recorded and asserted, so a change in
which model a node gets, what it may send or what it costs fails here first.

Usage is the real cl100k count scaled by the catalog's tokenizer ratio. That
makes this a check of reservation, settlement and accounting arithmetic, not
of the ratio itself.
"""

import asyncio
import contextlib
import copy
import gzip
import hashlib
import json
import math
import os
import re
import socket
import subprocess
import sys
import traceback
import types
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest
from langchain_core.messages import HumanMessage
from langchain_core.tools import StructuredTool
from test_executor_rollout import BAD, GOOD, FakeApps, _deployment, _rs
from test_safe_rollback import Edge, FakeStore

import sre_agent.mutation_gateway as gateway
from sre_agent import model_catalog
from sre_agent.execution_context import ExecutionContext

ROOT = Path(__file__).resolve().parents[1]
RUNBOOK = ROOT / "examples" / "meridian" / "runbooks" / "checkout-failing-orders.md"
RUNBOOK_TITLE = "Checkout is failing orders"

ORG = "11111111-1111-1111-1111-111111111111"
CLUSTER = "22222222-2222-2222-2222-222222222222"
INCIDENT = "33333333-3333-3333-3333-333333333333"
FOLDED_ALERT = "CheckoutHighLatency"
OWN_CHANGE = "restart of payments, made by Sentinel 40 minutes ago"
JOB = "44444444-4444-4444-4444-444444444444"
APPROVER = "55555555-5555-5555-5555-555555555555"
ROOT_TRACE = uuid.uuid5(uuid.NAMESPACE_URL, f"dry-run/{INCIDENT}").hex
ANCHOR = "claude-sonnet-5"
ALERT = "CheckoutHighErrorRate"
SERVICE = "checkout-service"
NAMESPACE = "meridian"
ONSET = datetime(2026, 12, 18, 10, 1, tzinfo=timezone.utc)

API_KEY = "sk-ant-dry-run-not-a-key"

CONTEXT = ExecutionContext(
    organization_id=ORG,
    cluster_id=CLUSTER,
    namespace=NAMESPACE,
    allowlist=(NAMESPACE,),
    llm_provider="anthropic",
    llm_model=ANCHOR,
    llm_router_enabled=True,
    environment="production",
    live_fixes=True,
    credentials={
        "llm_api_key": API_KEY,
        # Where a verified recovery's generated runbook is published.
        "notion_api_key": "secret_dry_run_not_a_key",
        "notion_database_id": "dry-run-runbooks",
        # What an approved write needs.
        "k8s_api_server": "https://k8s.dry-run:6443",
        "k8s_token": "dry-run-k8s-token",
        "github_repo": "dry-run/shop",
        "github_token": "dry-run-github-token",
    },
)

# The runbook's step-1 query, which is also its verification probe.
ERROR_RATIO = (
    'sum(rate(http_errors_total{service="checkout-service"}[5m])) / '
    'clamp_min(sum(rate(http_requests_total{service="checkout-service"}[5m])), 1)'
)
# What severity telemetry asks with the example metrics profile.
_SCOPE = 'namespace="meridian",service="checkout-service"'
REQUESTS = f"sum(rate(http_requests_total{{{_SCOPE}}}[5m]))"
ERRORS = f'sum(rate(http_requests_total{{{_SCOPE},status=~"5.."}}[5m]))'
REQUESTS_PREV = f"sum(rate(http_requests_total{{{_SCOPE}}}[5m] offset 5m))"
ERRORS_PREV = f'sum(rate(http_requests_total{{{_SCOPE},status=~"5.."}}[5m] offset 5m))'
# What verification polls: the alert that opened the incident.
ALERT_STATE = (
    'ALERTS{alertname="CheckoutHighErrorRate",alertstate="firing",service="checkout-service"}'
)
DB_ERRORS = ("db_pool_exhausted", "db_connection_refused", "db_timeout")

# After a fix lands, the alert keeps firing through its rate window and `for:`.
ALERT_HOLD_SECONDS = 150


# ── The world the agent observes ─────────────────────────────────────────────


class Clock:
    """Virtual seconds since onset. Verification sleeps on it, nothing else."""

    def __init__(self):
        self.now = 0.0
        self.sleeps: List[float] = []

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def stamp(self) -> float:
        return ONSET.timestamp() + self.now

    def iso(self) -> str:
        return datetime.fromtimestamp(self.stamp(), timezone.utc).isoformat()


class Cluster(FakeApps):
    """The bad-deploy history, named as meridian names it, with a change clock."""

    def __init__(self, clock: Clock):
        deployment = _deployment(BAD)
        deployment["metadata"]["name"] = SERVICE
        super().__init__(
            deployment,
            [_rs("aaa111", 1, GOOD, owner=SERVICE), _rs("bbb222", 2, BAD, owner=SERVICE)],
        )
        self.clock = clock
        self.changed_at: Optional[float] = None

    def patch_namespaced_deployment(self, name, namespace, body, **kwargs):
        before = copy.deepcopy(self.deployment["spec"]["template"])
        result = super().patch_namespaced_deployment(name, namespace, body, **kwargs)
        if self.deployment["spec"]["template"] != before:
            self.changed_at = self.clock.now
        return result

    @property
    def image(self) -> str:
        return self.deployment["spec"]["template"]["spec"]["containers"][0]["image"]


class World:
    """Prometheus, Loki and the runbook store, all reading the one cluster."""

    def __init__(self, cluster: Cluster, clock: Clock):
        self.cluster, self.clock = cluster, clock
        self.queries: List[str] = []
        self.unanswered: List[str] = []
        self.runbook_reads: List[str] = []

    def broken(self) -> bool:
        return self.cluster.image == BAD

    def alert_firing(self) -> bool:
        if self.broken():
            return True
        changed = self.cluster.changed_at
        return changed is not None and self.clock.now - changed < ALERT_HOLD_SECONDS

    def series(self, promql: str) -> List[Dict[str, Any]]:
        self.queries.append(promql)
        if promql == ALERT_STATE:
            if not self.alert_firing():
                return []
            labels = {"alertname": ALERT, "alertstate": "firing", "service": SERVICE}
            return [{"metric": labels, "value": [self.clock.stamp(), "1"]}]
        requests, errors = 100.0, 60.0 if self.broken() else 0.0
        values = {
            REQUESTS: requests,
            REQUESTS_PREV: requests,
            ERRORS: errors,
            ERRORS_PREV: errors,
            ERROR_RATIO: errors / requests,
        }
        if promql not in values:
            self.unanswered.append(promql)
            return []
        return [{"metric": {"service": SERVICE}, "value": [self.clock.stamp(), f"{values[promql]:g}"]}]

    # Prometheus's HTTP API, as severity telemetry reads it.
    def prometheus_http(self, request: httpx.Request, body: bytes) -> httpx.Response:
        if request.url.path != "/api/v1/query":
            self.unanswered.append(str(request.url))
            return httpx.Response(404, json={"status": "error", "error": "unknown endpoint"}, request=request)
        result = self.series(request.url.params["query"])
        return httpx.Response(
            200,
            json={"status": "success", "data": {"resultType": "vector", "result": result}},
            request=request,
        )

    # The Prometheus MCP's shape, as the metrics tool and verification read it.
    def mcp_metric(self, promql: str) -> str:
        result = self.series(promql)
        return json.dumps({"result": result, "series_total": len(result)})

    def error_lines(self) -> List[Dict[str, str]]:
        if not self.broken():
            return []
        return [
            {
                "timestamp": self.clock.iso(),
                "service": SERVICE,
                "line": (
                    'level=error msg="order total failed" version=v2 '
                    'err="nil pointer dereference in cart.Total" status=500'
                ),
            }
        ] * 3

    def deployment_status(self) -> Dict[str, Any]:
        broken = self.broken()
        return {
            "name": SERVICE,
            "namespace": NAMESPACE,
            "image": self.cluster.image,
            "revision": 2 if broken else 3,
            "replicas": 3,
            "ready_replicas": 3,
            "last_rollout": "2026-12-18T09:58:40+00:00",
            "conditions": [{"type": "Available", "status": "True"}],
        }


def world_tools(world: World) -> List[StructuredTool]:
    """The specialist tools this incident needs, served from the world."""

    async def get_metric(query: str, time: str = "") -> str:
        """Run an instant PromQL query."""
        return world.mcp_metric(query)

    async def get_deployment_status(name: str, namespace: str = NAMESPACE) -> str:
        """Read a deployment's rollout status."""
        if name != SERVICE or namespace != NAMESPACE:
            return json.dumps({"error": f"deployment {namespace}/{name} not found"})
        return json.dumps(world.deployment_status())

    async def get_error_logs(
        app: str, start_time: str = "", end_time: str = "", limit: int = 20
    ) -> str:
        """Recent error-level log lines for a service."""
        lines = world.error_lines() if app == SERVICE else []
        return json.dumps({"app": app, "lines": lines[:limit], "selector_valid": True})

    async def query_logs(
        logql: str, limit: int = 20, start_time: str = "", end_time: str = ""
    ) -> str:
        """Run a LogQL query."""
        valid = logql.startswith('{service="')
        lines = [] if any(e in logql for e in DB_ERRORS) else world.error_lines()
        return json.dumps({"lines": lines[:limit] if valid else [], "selector_valid": valid})

    async def search_runbooks(query: str, alert_name: str = "", service: str = "") -> str:
        """Search reviewed runbooks."""
        world.runbook_reads.append(f"search:{alert_name or query}")
        if ALERT not in (query, alert_name):
            return json.dumps({"results": []})
        hit = {
            "runbook_id": "checkout-failing-orders",
            "title": RUNBOOK_TITLE,
            "path": "runbooks/checkout-failing-orders.md",
            "alert_name": ALERT,
            "excerpt": "Work the decision procedure below in order",
        }
        return json.dumps({"results": [hit]})

    async def get_runbook_content(page_id: str) -> str:
        """Read one runbook in full."""
        world.runbook_reads.append(f"read:{page_id}")
        if page_id != "checkout-failing-orders":
            return json.dumps({"error": "not found"})
        return json.dumps(
            {
                "title": RUNBOOK_TITLE,
                "content": RUNBOOK.read_text(),
                "path": "runbooks/checkout-failing-orders.md",
                "alert_name": ALERT,
            }
        )

    functions = [
        get_metric,
        get_deployment_status,
        get_error_logs,
        query_logs,
        search_runbooks,
        get_runbook_content,
    ]
    return [StructuredTool.from_function(coroutine=fn, name=fn.__name__) for fn in functions]


# ── The script ───────────────────────────────────────────────────────────────

HYPOTHESIS = (
    "The checkout-service v2 deploy (revision 2) is a service-side regression: "
    "the error ratio rose to 0.60, above the runbook's 0.45 threshold, right "
    "after it rolled out, with no database errors in the logs."
)

STRUCTURED: Dict[str, Dict[str, Any]] = {
    "InvestigationPlan": {
        "steps": [
            "Measure checkout-service's error ratio against the runbook threshold",
            "Check checkout-service's logs for database-side errors",
            "Read the runbook for CheckoutHighErrorRate",
        ],
        "agents_sequence": ["metrics_agent", "logs_agent", "runbooks_agent"],
        "complexity": "simple",
        "auto_execute": True,
        "reasoning": "An error-ratio alert right after a rollout: measure, rule out the DB, follow the runbook.",
    },
    "ReflectorAnalysis": {
        "discrepancies": [],
        "hypothesis": HYPOTHESIS,
        "affected_service": SERVICE,
        "fault_mode": "bad_deploy",
        "causal_chain": [
            {
                "cause": "checkout-service rolled out revision 2 (image checkout:v2)",
                "effect": "checkout-service's 5xx ratio rose to 0.60",
            }
        ],
        "evidence": [
            {
                "source": "prometheus",
                "reference": ERROR_RATIO,
                "claim": "checkout-service's error ratio is 0.60, above the 0.45 threshold",
                "observed_at": ONSET.isoformat(),
            },
            {
                "source": "kubernetes",
                "reference": "deployment/checkout-service -n meridian",
                "claim": "revision 2 (checkout:v2) rolled out shortly before onset",
            },
            {
                "source": "loki",
                "reference": '{service="checkout-service"} |= "db_pool_exhausted"',
                "claim": "no database-side errors, so the runbook's Branch E does not apply",
            },
        ],
        "unknowns": [],
        "confidence": 0.9,
        "requires_deeper_investigation": False,
        "recommended_agents": [],
        "reasoning": "The ratio crossed the threshold right after revision 2 rolled out and the DB is clean: runbook Branch F.",
    },
    "RemediationPlan": {
        "plan_id": "dry-run-rollback",
        "hypothesis": HYPOTHESIS,
        "actions": [
            {
                "action_type": "rollback",
                "target": SERVICE,
                "parameters": {"namespace": NAMESPACE},
                "safety_check": "Revision 1 (checkout:v1) served this traffic healthily before the deploy",
                "rollback_plan": "Roll forward to revision 2 if v1 misbehaves",
            }
        ],
        "estimated_duration": "5m",
        "risk_level": "medium",
        "confidence": 0.85,
        "requires_approval": True,
        "runbook_reference": RUNBOOK_TITLE,
        "verification_metrics": [ERROR_RATIO],
        "slo_impact": "Checkout's availability SLO is burning while the ratio stays above 0.45",
    },
}

# A specialist is known by the tools it was offered; each step is one turn.
LANES = (
    ("kubernetes", "get_deployment_status"),
    ("metrics", "get_metric"),
    ("logs", "get_error_logs"),
    ("runbooks", "search_runbooks"),
)
# The tools refuse a read that names no time.
WINDOW = {"start_time": "10m", "end_time": "now"}
LANE_STEPS: Dict[str, List[List[tuple]]] = {
    "kubernetes": [[("get_deployment_status", {"name": SERVICE, "namespace": NAMESPACE})]],
    "metrics": [[("get_metric", {"query": ERROR_RATIO, "time": "now"})]],
    "logs": [
        [("get_error_logs", {"app": SERVICE, **WINDOW})]
        + [
            ("query_logs", {"logql": f'{{service="checkout-service"}} |= "{e}"', "limit": 5, **WINDOW})
            for e in DB_ERRORS
        ]
    ],
    "runbooks": [
        [("search_runbooks", {"query": ALERT, "alert_name": ALERT, "service": SERVICE})],
        [("get_runbook_content", {"page_id": "checkout-failing-orders"})],
    ],
}
RUNBOOK_WRITER = "You write concise SRE runbooks."
GENERATED_RUNBOOK = """## Summary
checkout-service's v2 deploy raised its 5xx ratio to 0.60; rolling back to revision 1 cleared CheckoutHighErrorRate.

## Symptoms
- CheckoutHighErrorRate firing; error ratio 0.60 against a 0.45 threshold.
- nil-pointer 500s from version v2 in checkout-service's logs; no database errors.

## Root cause
A service-side regression shipped in revision 2 (checkout:v2).

## Remediation
1. Confirm no db_pool_exhausted, db_connection_refused or db_timeout lines.
2. rollback_deployment checkout-service in meridian to the previous revision.

## Verification
CheckoutHighErrorRate stops firing; the error ratio returns below 0.45.

## Prevention
Gate checkout rollouts on the error ratio with an automated canary.
"""

LANE_FINDINGS = {
    "kubernetes": "checkout-service runs revision 2 (checkout:v2), rolled out at 09:58:40Z; 3/3 replicas ready.",
    "metrics": "checkout-service's error ratio is 0.60, above the runbook's 0.45 act threshold.",
    "logs": "checkout-service logs nil-pointer 500s from version v2; no db_pool_exhausted, db_connection_refused or db_timeout lines.",
    "runbooks": "Checkout is failing orders, Branch F: a service-side regression after a deploy; rollback_deployment is the primary action.",
}


# ── The Anthropic Messages API, at the wire ──────────────────────────────────

API_HOST = "api.anthropic.com"
TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
MAX_CACHE_BREAKPOINTS = 4
SAMPLING = ("temperature", "top_p", "top_k")


class Rejected(Exception):
    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status, self.kind = status, kind


def _blocks(message: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    content = (message or {}).get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return list(content or [])


def _tool_uses(message: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not message or message.get("role") != "assistant":
        return []
    return [block for block in _blocks(message) if block.get("type") == "tool_use"]


def _prompt_parts(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Tools, then system, then messages: the order a cache prefix covers."""
    system = payload.get("system") or []
    if isinstance(system, str):
        system = [{"type": "text", "text": system}]
    parts = list(payload.get("tools") or []) + list(system)
    for message in payload.get("messages") or []:
        parts += [{"role": message.get("role"), **block} for block in _blocks(message)]
    return parts


def _cl100k(value: Any) -> int:
    from sre_agent.context_compaction import _tokenizer

    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True)
    return len(_tokenizer().encode(text, disallowed_special=()))


def _tool_use(name: str, args: Dict[str, Any], call_id: str) -> Dict[str, Any]:
    return {"type": "tool_use", "id": call_id, "name": name, "input": copy.deepcopy(args)}


class MessagesAPI:
    """``POST /v1/messages``: its request contract enforced, its replies scripted.

    It rejects what the API rejects, taking model-specific rules from the
    model catalog: a wrong key, an unknown or retired model id, a non-default
    temperature, top_p or top_k on Claude 4.7+, a malformed or duplicate tool,
    a forced tool that was not offered, more than four cache breakpoints, and a
    tool_use without its tool_result (or the reverse). Each rejection gets the
    API's error response and is also recorded, so a fallback that papers over
    it still fails the test.

    Every scripted tool call is checked against the ``input_schema`` the
    client sent for that tool, so a schema change shows up as a script error
    here, not as a validation failure inside some node.

    Prompt caching is simulated per breakpoint and reported with the 5m/1h
    breakdown the API returns. The minimum cacheable length is not modeled.
    """

    def __init__(self):
        self.calls: List[Dict[str, Any]] = []
        self.rejections: List[Dict[str, Any]] = []
        self.script_errors: List[str] = []
        self._cached: Dict[str, str] = {}

    def __call__(self, request: httpx.Request, body: bytes) -> httpx.Response:
        if request.method != "POST" or request.url.path != "/v1/messages":
            rejection = Rejected(404, "not_found_error", f"{request.method} {request.url.path}")
            self.rejections.append({"model": None, "status": 404, "message": str(rejection)})
            return self._error(request, rejection)
        payload = json.loads(body)
        try:
            self._check(request, payload)
        except Rejected as rejection:
            self.rejections.append(
                {"model": payload.get("model"), "status": rejection.status, "message": str(rejection)}
            )
            return self._error(request, rejection)

        asked_for, content, stop_reason = self._reply(payload)
        self._check_script(payload, content)
        usage = self._usage(payload, content)
        n = len(self.calls)
        self.calls.append(
            {
                "asked_for": asked_for,
                "model": payload["model"],
                "client": request.headers.get("user-agent", ""),
                "max_tokens": payload["max_tokens"],
                "sampling": {k: payload[k] for k in SAMPLING if k in payload},
                "tool_choice": (payload.get("tool_choice") or {}).get("type"),
                "breakpoints": sum(1 for part in _prompt_parts(payload) if part.get("cache_control")),
                "stop_reason": stop_reason,
                "usage": usage,
                "names_folded_alert": FOLDED_ALERT in json.dumps(payload["messages"]),
                "names_own_change": OWN_CHANGE in json.dumps(payload["messages"]),
            }
        )
        message = {
            "id": f"msg_dryrun_{n:03d}",
            "type": "message",
            "role": "assistant",
            "model": payload["model"],
            "content": content,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": usage,
        }
        return httpx.Response(
            200, json=message, headers={"request-id": f"req_dryrun_{n:03d}"}, request=request
        )

    def _check(self, request: httpx.Request, payload: Dict[str, Any]) -> None:
        invalid = lambda message: Rejected(400, "invalid_request_error", message)  # noqa: E731
        if request.headers.get("x-api-key") != API_KEY:
            raise Rejected(401, "authentication_error", "invalid x-api-key")
        if not request.headers.get("anthropic-version"):
            raise invalid("anthropic-version: header is required")
        if payload.get("stream"):
            raise invalid("stream: the dry run scripts whole messages only")
        model = payload.get("model")
        spec = model_catalog.lookup(model)
        if spec is None or spec.api_id != model or spec.status(date.today()) == model_catalog.RETIRED:
            raise Rejected(404, "not_found_error", f"model: {model}")
        if not isinstance(payload.get("max_tokens"), int) or payload["max_tokens"] < 1:
            raise invalid("max_tokens: a positive integer is required")
        sent = {k: payload[k] for k in SAMPLING if k in payload}
        if sent and sent != {"temperature": 1} and not spec.accepts_sampling_params:
            raise invalid(f"{model} does not accept non-default {', '.join(sorted(sent))}")

        names = []
        for tool in payload.get("tools") or []:
            name = tool.get("name", "")
            if not TOOL_NAME.match(name) or (tool.get("input_schema") or {}).get("type") != "object":
                raise invalid(f"tools: {name!r} is malformed")
            names.append(name)
        if len(set(names)) != len(names):
            raise invalid("tools: tool names must be unique")
        choice = payload.get("tool_choice")
        if choice:
            kind = choice.get("type")
            if kind not in ("auto", "any", "tool", "none"):
                raise invalid(f"tool_choice: unknown type {kind!r}")
            if kind in ("any", "tool") and not names:
                raise invalid(f"tool_choice: {kind!r} requires tools")
            if kind == "tool" and choice.get("name") not in names:
                raise invalid(f"tool_choice: {choice.get('name')!r} is not among the tools")
        breakpoints = sum(1 for part in _prompt_parts(payload) if part.get("cache_control"))
        if breakpoints > MAX_CACHE_BREAKPOINTS:
            raise invalid(
                f"A maximum of {MAX_CACHE_BREAKPOINTS} blocks with cache_control may be provided. Found {breakpoints}."
            )

        messages = payload.get("messages") or []
        if not messages:
            raise invalid("messages: at least one message is required")
        for previous, message in zip([None] + messages, messages):
            offered = {block.get("id") for block in _tool_uses(previous)}
            answered = {
                block.get("tool_use_id")
                for block in _blocks(message)
                if message.get("role") == "user" and block.get("type") == "tool_result"
            }
            if offered - answered:
                raise invalid(
                    "tool_use ids were found without tool_result blocks immediately after: "
                    + ", ".join(sorted(offered - answered))
                )
            if answered - offered:
                raise invalid(
                    "unexpected tool_use_id found in tool_result blocks: "
                    + ", ".join(sorted(answered - offered))
                )
        if _tool_uses(messages[-1]):
            raise invalid("the final assistant message has tool_use blocks without results")

    def _reply(self, payload: Dict[str, Any]):
        tools = [tool["name"] for tool in payload.get("tools") or []]
        choice = payload.get("tool_choice") or {}
        forced = choice.get("name") if choice.get("type") == "tool" else None
        schema = forced if forced in STRUCTURED else next((n for n in tools if n in STRUCTURED), None)
        if schema:
            n = sum(1 for call in self.calls if call["asked_for"] == schema)
            return schema, [_tool_use(schema, STRUCTURED[schema], f"toolu_{schema}_{n}")], "tool_use"

        lane = next((lane for lane, tool in LANES if tool in tools), None)
        if lane:
            steps = LANE_STEPS[lane]
            lane_tools = {name for step in steps for name, _ in step}
            turn = sum(
                1
                for message in payload["messages"]
                if any(block.get("name") in lane_tools for block in _tool_uses(message))
            )
            if turn < len(steps):
                return (
                    f"lane:{lane}",
                    [
                        _tool_use(name, args, f"toolu_{lane}_{turn}_{i}")
                        for i, (name, args) in enumerate(steps[turn])
                    ],
                    "tool_use",
                )
            return f"lane:{lane}", [{"type": "text", "text": LANE_FINDINGS[lane]}], "end_turn"
        if tools:
            text = "Nothing in my lane bears on this alert."
            return "unscripted:" + ",".join(sorted(tools)), [{"type": "text", "text": text}], "end_turn"
        system = " ".join(block.get("text", "") for block in _prompt_parts({"system": payload.get("system")}))
        if system.startswith(RUNBOOK_WRITER):
            return "runbook_writer", [{"type": "text", "text": GENERATED_RUNBOOK}], "end_turn"
        from sre_agent.prompt_guard import UNTRUSTED_EVIDENCE_POLICY

        role = system.replace(UNTRUSTED_EVIDENCE_POLICY, "").strip()
        return "text:" + role[:60], [{"type": "text", "text": f"Dry-run narration: {HYPOTHESIS}"}], "end_turn"

    def _check_script(self, payload: Dict[str, Any], content: List[Dict[str, Any]]) -> None:
        import jsonschema

        schemas = {tool["name"]: tool["input_schema"] for tool in payload.get("tools") or []}
        for block in content:
            if block["type"] != "tool_use":
                continue
            if block["name"] not in schemas:
                self.script_errors.append(f"{block['name']}: not offered")
                continue
            for error in jsonschema.Draft202012Validator(schemas[block["name"]]).iter_errors(block["input"]):
                path = "/".join(str(p) for p in error.absolute_path) or "(root)"
                self.script_errors.append(f"{block['name']}.{path}: {error.message}")

    def _usage(self, payload: Dict[str, Any], content: List[Dict[str, Any]]) -> Dict[str, Any]:
        ratio = model_catalog.input_token_ratio(payload["model"])
        tokens = lambda value: math.ceil(_cl100k(value) * ratio)  # noqa: E731

        total, prefix, breakpoints = 0, [], []
        for part in _prompt_parts(payload):
            stripped = {k: v for k, v in part.items() if k != "cache_control"}
            prefix.append(stripped)
            total += tokens(stripped)
            if part.get("cache_control"):
                digest = hashlib.sha256(
                    json.dumps([payload["model"], prefix], sort_keys=True).encode()
                ).hexdigest()
                breakpoints.append((total, digest, part["cache_control"].get("ttl", "5m")))

        read = max((end for end, digest, _ in breakpoints if digest in self._cached), default=0)
        written = {"5m": 0, "1h": 0}
        cached_to = read
        for end, digest, ttl in breakpoints:
            if end > cached_to:
                written[ttl] += end - cached_to
                cached_to = end
            self._cached.setdefault(digest, ttl)

        output = sum(tokens({k: v for k, v in block.items() if k != "id"}) for block in content)
        if output > payload["max_tokens"]:
            self.rejections.append(
                {"model": payload["model"], "status": 200, "message": f"output {output} > max_tokens"}
            )
        return {
            "input_tokens": total - cached_to,
            "cache_creation_input_tokens": cached_to - read,
            "cache_read_input_tokens": read,
            "cache_creation": {
                "ephemeral_5m_input_tokens": written["5m"],
                "ephemeral_1h_input_tokens": written["1h"],
            },
            "output_tokens": output,
            "service_tier": "standard",
        }

    @staticmethod
    def _error(request: httpx.Request, rejection: Rejected) -> httpx.Response:
        body = {"type": "error", "error": {"type": rejection.kind, "message": str(rejection)}}
        return httpx.Response(rejection.status, json=body, request=request)


class Wire:
    """Every HTTP request any client makes, answered in process by host."""

    def __init__(self, routes):
        self.routes = routes
        self.refused: List[str] = []

    def answer(self, request: httpx.Request, body: bytes) -> httpx.Response:
        route = self.routes.get(request.url.host)
        if route is None:
            self.refused.append(f"{request.method} {request.url}")
            raise httpx.ConnectError(f"dry run: no route to {request.url.host}", request=request)
        return route(request, body)

    def answer_httpx2(self, request, body: bytes):
        """The anthropic SDK ships its own fork, ``httpx2``; same seam, its types."""
        import httpx2

        try:
            response = self.answer(request, body)
        except httpx.ConnectError as exc:
            raise httpx2.ConnectError(str(exc), request=request) from None
        return httpx2.Response(
            response.status_code,
            headers=list(response.headers.raw),
            content=response.content,
            request=request,
        )

    def install(self, monkeypatch):
        import httpx2
        from litellm.llms.custom_httpx.aiohttp_transport import LiteLLMAiohttpTransport

        async def send_async(transport, request):
            return self.answer(request, await request.aread())

        def send(transport, request):
            return self.answer(request, request.read())

        async def send_async2(transport, request):
            return self.answer_httpx2(request, await request.aread())

        def send2(transport, request):
            return self.answer_httpx2(request, request.read())

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send_async)
        monkeypatch.setattr(httpx.HTTPTransport, "handle_request", send)
        monkeypatch.setattr(LiteLLMAiohttpTransport, "handle_async_request", send_async)
        monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", send_async2)
        monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", send2)


# ── Durable infrastructure, in memory ────────────────────────────────────────


class Approvals:
    """The approval_requests table: one pending row per incident and action hash."""

    def __init__(self):
        self.rows: Dict[str, Dict[str, Any]] = {}

    async def create_or_reuse(self, *, incident_id, thread_id, organization_id, cluster_id, action_hash):
        from sre_agent.approval_flow import PendingApproval

        assert (organization_id, cluster_id) == (ORG, CLUSTER)
        approval_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{incident_id}/{action_hash}"))
        row = self.rows.get(approval_id)
        created = row is None
        if created:
            row = self.rows[approval_id] = {
                "incident_id": incident_id,
                "thread_id": thread_id,
                "action_hash": action_hash,
                "status": "pending",
                "expires_at": datetime.now(timezone.utc) + timedelta(minutes=30),
            }
        return PendingApproval(
            id=approval_id,
            incident_id=row["incident_id"],
            thread_id=row["thread_id"],
            action_hash=row["action_hash"],
            expires_at=row["expires_at"],
            created=created,
        )

    def compare_and_set(self, approval_id, expected, new) -> bool:
        row = self.rows[approval_id]
        if row["status"] != expected:
            return False
        row["status"] = new
        return True


class Incidents:
    """The incident row the gateway locks around a write, and its status."""

    def __init__(self, cluster: Cluster):
        self.cluster = cluster
        self.status = "INVESTIGATING"
        self.guard_entries = 0
        self.guarded_writes = 0
        self.applied_reports: List[bool] = []
        self._lock: Optional[asyncio.Lock] = None

    @contextlib.asynccontextmanager
    async def mutation_guard(self, incident_id, context, workload=None):
        """``_incident_mutation_guard``: the row stays locked through the write,
        and the gateway reports back whether the write was applied, which is
        what moves the incident in-progress before the lock is let go."""
        from sre_agent.mutation_gateway import MutationRejected, _WriteOutcome

        if not incident_id:
            yield _WriteOutcome()
            return
        self._lock = self._lock or asyncio.Lock()
        async with self._lock:
            self.guard_entries += 1
            if (str(incident_id), str(context.cluster_id)) != (INCIDENT, CLUSTER):
                raise MutationRejected("scope_mismatch", "Incident does not belong to this cluster")
            if self.status == "RESOLVED":
                raise MutationRejected(
                    "incident_resolved", "The source alert cleared before this write could start"
                )
            before = len(self.cluster.patches)
            outcome = _WriteOutcome()
            yield outcome
            self.guarded_writes += len(self.cluster.patches) - before
            self.applied_reports.append(outcome.applied)
            if outcome.applied and self.status in {"INVESTIGATING", "AWAITING_APPROVAL"}:
                self.status = "REMEDIATION_IN_PROGRESS"

    async def is_resolved(self, *, incident_id, cluster_id):
        assert (str(incident_id), str(cluster_id)) == (INCIDENT, CLUSTER)
        return self.status == "RESOLVED"


class EvidenceStore:
    """The evidence_artifacts table: content-addressed transcripts per incident."""

    def __init__(self):
        self.rows: Dict[tuple, Any] = {}

    async def persist(self, *, incident_id, root_trace_id, agent_name, messages, raw_response, tool_failures):
        from sre_agent import evidence_artifacts as ea

        if not incident_id:
            return None
        canonical, compressed, digest, count = ea.encode_specialist_trace(
            agent_name=agent_name,
            messages=messages,
            raw_response=raw_response,
            tool_failures=tool_failures,
        )
        key = (str(incident_id), agent_name, digest)
        if key not in self.rows:
            self.rows[key] = ea.models.EvidenceArtifact(
                id=uuid.uuid5(uuid.NAMESPACE_URL, "/".join(key)),
                incident_id=uuid.UUID(str(incident_id)),
                root_trace_id=str(root_trace_id or "") or None,
                kind=ea.SPECIALIST_TRACE_KIND,
                source=agent_name,
                schema_version=ea.SCHEMA_VERSION,
                content_sha256=digest,
                byte_count=len(canonical),
                stored_byte_count=len(compressed),
                content_encoding=ea.CONTENT_ENCODING,
                payload=compressed,
            )
        return ea._reference(
            self.rows[key], message_count=count, raw_response_chars=len(str(raw_response or ""))
        )

    async def load(self, *, incident_id, artifact_id):
        (row,) = [r for r in self.rows.values() if str(r.id) == str(artifact_id)]
        assert str(row.incident_id) == str(incident_id)
        return json.loads(gzip.decompress(row.payload))

    def transcripts(self) -> Dict[str, Dict[str, Any]]:
        """Each stored transcript, decoded and checked against its digest."""
        out = {}
        for (_, agent, digest), row in self.rows.items():
            canonical = gzip.decompress(row.payload)
            assert hashlib.sha256(canonical).hexdigest() == digest == row.content_sha256
            out[agent] = json.loads(canonical)
        return out


class Timeline:
    """The incident_timeline table: events as the dashboard would show them."""

    def __init__(self):
        self.events: List[Dict[str, Any]] = []
        self.trace_steps: List[tuple] = []

    async def emit(self, incident_id, event_type, speaker_role, title, content, payload=None):
        assert str(incident_id) == INCIDENT
        self.events.append({"type": event_type, "role": speaker_role, "title": title, "payload": payload})

    async def trace_step(self, incident_id, workflow_id, source, step, status, detail="", **extra):
        self.trace_steps.append((source, step, status))

    async def chat_context(self, incident_id):
        return {
            "objective": "",
            "incident_status": "INVESTIGATING",
            "alert_context": {},
            "agent_results": {},
            "tool_failures": {},
            "prior_summary": "",
            "recent_turns": [],
        }

    async def folded_alerts(self, incident_id):
        """A second alert the webhook folded into this incident."""
        assert str(incident_id) == INCIDENT
        return [{"alertname": FOLDED_ALERT, "description": "p95 latency is 4.31s"}]

    async def history_block(self, incident_id, **_kwargs):
        """What Sentinel changed for the incident before this one."""
        assert str(incident_id) == INCIDENT
        return OWN_CHANGE

    async def pending_human_events(self, incident_id, limit=1):
        return []

    async def mark_handled(self, incident_id, event_id):
        raise AssertionError("no human event was pending")

    def types(self) -> List[str]:
        return [event["type"] for event in self.events]


class RunbookDrafts:
    """Auto-generated runbooks: the Notion database they are published to, and
    the Qdrant index they are retrieved from. Both empty for a first incident."""

    def __init__(self):
        self.searches: List[Dict[str, Any]] = []
        self.published: List[Dict[str, Any]] = []
        self.indexed: List[Dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def search(self, query_text, limit=5, score_threshold=0.5, *, organization_id=None, cluster_id=None):
        self.searches.append({"organization_id": organization_id, "cluster_id": cluster_id})
        return []

    async def upsert_notion(self, api_key, database_id, *, title, markdown_body, **fields):
        """``notion_runbooks.upsert_notion_runbook``."""
        assert (api_key, database_id) == (
            CONTEXT.credentials["notion_api_key"],
            CONTEXT.credentials["notion_database_id"],
        )
        page_id = uuid.uuid5(uuid.NAMESPACE_URL, f"notion/{title}").hex
        self.published.append({"title": title, "body": markdown_body, **fields})
        return {"id": page_id, "path": f"https://www.notion.so/{page_id}"}

    def index_runbook(self, runbook_id, *, organization_id=None, cluster_id=None, **fields):
        assert (organization_id, cluster_id) == (ORG, CLUSTER)
        self.indexed.append({"runbook_id": runbook_id, **fields})
        return True


class IncidentMemory:
    """Qdrant incident memory: empty at onset, written once a fix is verified."""

    def __init__(self):
        self.searches: List[Dict[str, Any]] = []
        self.stored: List[Dict[str, Any]] = []

    def is_available(self) -> bool:
        return True

    def search_similar_incidents(
        self, query_text, limit=5, score_threshold=0.7, *, organization_id=None, cluster_id=None
    ):
        self.searches.append({"organization_id": organization_id, "cluster_id": cluster_id})
        return []

    def format_similar_incidents_for_prompt(self, similar_incidents):
        return "No similar past incidents found."

    def store_incident(self, incident_id, **fields):
        self.stored.append({"incident_id": incident_id, **fields})
        return True


class TemporalStandIn:
    """Start-or-join by workflow id, running the real workflow and activity code.

    Arguments and results cross Temporal's default data converter both ways,
    so anything the real server could not serialize fails here.
    """

    def __init__(self):
        self.runs: Dict[str, Any] = {}
        self.starts: List[str] = []
        self.activities: List[str] = []

    @staticmethod
    async def _round_trip(values, type_hints):
        from temporalio.converter import DataConverter

        converter = DataConverter.default
        return await converter.decode(await converter.encode(list(values)), type_hints)

    async def execute_or_join(self, workflow, args, *, workflow_id, task_queue_name=None):
        from sre_agent.incident_remediation_workflow import (
            LiveRemediationInput,
            LiveRemediationResult,
            LiveRemediationWorkflow,
        )

        assert workflow is LiveRemediationWorkflow.run
        self.starts.append(workflow_id)
        if workflow_id not in self.runs:
            (params,) = await self._round_trip(args, [LiveRemediationInput])
            result = await LiveRemediationWorkflow().run(params)
            (self.runs[workflow_id],) = await self._round_trip([result], [LiveRemediationResult])
        return self.runs[workflow_id]

    async def execute_activity(self, activity, *, args, **options):
        from temporalio.testing import ActivityEnvironment

        from sre_agent.incident_remediation_workflow import LiveRemediationInput

        self.activities.append(activity.__name__)
        args = await self._round_trip(args, [LiveRemediationInput, dict])
        result = await ActivityEnvironment().run(activity, *args)
        (result,) = await self._round_trip([result], [dict])
        return result


class AuditedLedger:
    """An ``InMemorySpendLedger`` that keeps every reservation and settlement."""

    @staticmethod
    def build():
        from sre_agent.spend_guard import InMemorySpendLedger

        class Ledger(InMemorySpendLedger):
            def __init__(self):
                super().__init__()
                self.reservations: List[Dict[str, Any]] = []
                self.settlements: Dict[str, tuple] = {}

            def reserve(self, *, micros, day, incident_id, caps):
                outcome = super().reserve(micros=micros, day=day, incident_id=incident_id, caps=caps)
                self.reservations.append(
                    {"micros": micros, "incident_id": incident_id, "refused": outcome.refused}
                )
                return outcome

            def settle(self, reservation, actual_micros):
                self.settlements[reservation.call_id] = (reservation.micros, int(actual_micros))
                super().settle(reservation, actual_micros)

        return Ledger()


class NetworkGuard:
    """Refuse and record every outbound connection and name lookup."""

    def __init__(self):
        self.attempts: List[str] = []

    def install(self, monkeypatch):
        def refuse(kind):
            def blocked(*args, **kwargs):
                self.attempts.append(f"{kind} {args[-1] if args else ''!r} from {_project_frame()}")
                raise OSError(f"dry run: {kind} refused")

            return blocked

        monkeypatch.setattr(socket.socket, "connect", refuse("connect"))
        monkeypatch.setattr(socket.socket, "connect_ex", refuse("connect_ex"))
        monkeypatch.setattr(socket, "getaddrinfo", refuse("getaddrinfo"))


def _project_frame() -> str:
    for frame in reversed(traceback.extract_stack()[:-2]):
        if "/src/sre_agent/" in frame.filename or "/src/backend/" in frame.filename:
            return f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
    return "outside the project"


# ── The harness ──────────────────────────────────────────────────────────────


@pytest.fixture(params=["litellm", "provider"], ids=["litellm", "anthropic-sdk"])
def dry_run(request, monkeypatch, tmp_path, server):
    from langgraph.checkpoint.serde.event_hooks import register_serde_event_listener

    h = types.SimpleNamespace(backend=request.param)
    h.network = NetworkGuard()
    h.network.install(monkeypatch)

    import relay_credentials
    from temporalio import workflow as temporal_workflow

    from sre_agent import (
        act_phase,
        agent_nodes,
        approval_flow,
        context_compaction,
        evidence_grounding,
        executor,
        graph_builder,
        incident_remediation_workflow,
        incident_timeline,
        memory_store,
        notion_runbooks,
        runbook_index,
        severity_telemetry,
        spend_guard,
        supervisor,
        temporal_client,
    )
    from sre_agent.multitenant import relay_auth
    from sre_agent import metrics_profile as mp
    from sre_agent.model_accounting import get_model_accounting_recorder
    from sre_agent.verification import verify_alert_cleared

    h.clock = Clock()
    h.cluster = Cluster(h.clock)
    h.world = World(h.cluster, h.clock)
    h.api = MessagesAPI()
    h.wire = Wire({API_HOST: h.api, "prometheus.dry-run": h.world.prometheus_http})
    h.edge = Edge(server, h.cluster)
    h.approvals = Approvals()
    h.incidents = Incidents(h.cluster)
    h.evidence = EvidenceStore()
    h.memory = IncidentMemory()
    h.runbook_drafts = RunbookDrafts()
    h.timeline = Timeline()
    h.temporal = TemporalStandIn()
    h.notified, h.audits, h.metric_calls = [], [], []

    # Configuration comes from here alone: no developer .env, no base-URL
    # override, no tracing exporters.
    for name in (
        "MODEL_ROUTER_BACKEND",
        "LITELLM_ENABLED",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_API_URL",
        "ANTHROPIC_API_BASE",
        "LANGFUSE_PUBLIC_KEY",
        "LANGFUSE_SECRET_KEY",
        "LANGFUSE_HOST",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
    ):
        monkeypatch.delenv(name, raising=False)
    env = {
        "PYTHON_DOTENV_DISABLED": "1",
        "LLM_PROVIDER": "anthropic",
        "TEMPORAL_ENABLED": "true",
        "CHECKPOINTER_ENABLED": "true",
        "CHECKPOINTER_BACKEND": "postgres",
        "MODEL_ACCOUNTING_PATH": str(tmp_path / "model-accounting.jsonl"),
        "TRACE_EVIDENCE_PATH": str(tmp_path / "run-trace.jsonl"),
    }
    if h.backend == "litellm":
        env["MODEL_ROUTER_BACKEND"] = "litellm"
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    # HTTP: the model API and Prometheus answer in process; anything else is refused.
    h.wire.install(monkeypatch)

    # Token counts must come from cl100k, offline, or the ratio checks mean nothing.
    monkeypatch.setenv("MCP_SERVICE_TOKEN", "svc-token")
    monkeypatch.setattr(context_compaction, "_tokenizer_cache", context_compaction._TOKENIZER_UNSET)
    assert context_compaction._tokenizer() is not None, "cl100k_base is not available offline"

    # The cluster and Prometheus, as the ACT path reaches them.
    async def executor_caller(context):
        assert (str(context.organization_id), str(context.cluster_id)) == (ORG, CLUSTER)
        headers = relay_auth.relay_headers("executor", context)

        async def call(tool, args):
            # Read per request, as the server does, whichever thread is calling.
            relay_credentials.capture_relay_credentials(
                (name.lower().encode(), value.encode()) for name, value in headers.items()
            )
            return await h.edge(tool, args)

        return call

    async def metrics_caller(tool, args):
        h.metric_calls.append(tool)
        assert tool == "get_metric", tool
        return h.world.mcp_metric(args["query"])

    async def build_metrics_caller(context):
        assert str(context.cluster_id) == CLUSTER
        return metrics_caller

    async def execution_context_for(organization_id, cluster_id):
        assert (organization_id, cluster_id) == (ORG, CLUSTER)
        return CONTEXT

    monkeypatch.setattr(executor, "build_executor_tool_caller", executor_caller)
    monkeypatch.setattr(executor, "build_metrics_tool_caller", build_metrics_caller)
    monkeypatch.setattr(incident_remediation_workflow, "_execution_context_for", execution_context_for)

    # Severity telemetry: the real measurement over Prometheus's HTTP API.
    async def measure_for_incident(*, cluster_id, service):
        assert str(cluster_id) == CLUSTER
        return await severity_telemetry.measure_severity_signals(
            prometheus_url="http://prometheus.dry-run",
            metrics_config=json.dumps({**mp.EXAMPLES, "slo_target": "0.99"}),
            service=service,
            namespace=NAMESPACE,
        )

    monkeypatch.setattr(severity_telemetry, "measure_for_incident", measure_for_incident)

    # Postgres: approvals, the incident row, evidence and the timeline.
    async def deliver_notifications(state, act_report, *, context):
        h.notified.append(act_report)
        return []

    monkeypatch.setattr(approval_flow, "create_or_reuse_pending_approval", h.approvals.create_or_reuse)
    monkeypatch.setattr(approval_flow, "incident_is_resolved", h.incidents.is_resolved)
    monkeypatch.setattr(gateway, "_incident_mutation_guard", h.incidents.mutation_guard)
    monkeypatch.setattr(agent_nodes, "persist_specialist_trace", h.evidence.persist)
    monkeypatch.setattr(evidence_grounding, "load_evidence_artifact", h.evidence.load)
    monkeypatch.setattr(act_phase, "deliver_notifications_ahead_of_approval", deliver_notifications)
    # Timeline functions are imported by name, so each importer is patched.
    for module in (incident_timeline, supervisor, agent_nodes):
        monkeypatch.setattr(module, "emit_timeline_event", h.timeline.emit)
    for module in (incident_timeline, supervisor):
        monkeypatch.setattr(module, "load_incident_chat_context", h.timeline.chat_context)
        monkeypatch.setattr(module, "load_pending_human_events", h.timeline.pending_human_events)
        monkeypatch.setattr(module, "mark_human_event_handled", h.timeline.mark_handled)
    monkeypatch.setattr(incident_timeline, "emit_trace_step_event", h.timeline.trace_step)
    for module in (agent_nodes, graph_builder):
        monkeypatch.setattr(module, "read_folded_alerts", h.timeline.folded_alerts)
    monkeypatch.setattr(graph_builder, "incident_history_block", h.timeline.history_block)

    # Qdrant and Notion: incident memory, and the auto-generated runbooks.
    monkeypatch.setattr(memory_store, "get_memory_store", lambda: h.memory)
    monkeypatch.setattr(runbook_index, "get_runbook_index", lambda: h.runbook_drafts)
    monkeypatch.setattr(notion_runbooks, "upsert_notion_runbook", h.runbook_drafts.upsert_notion)

    # Redis: idempotency claims, the audit trail and the spend ledger.
    store = FakeStore()

    async def persist_audit(context, result, *, approved):
        h.audits.append((result.status, approved))

    monkeypatch.setattr(gateway, "get_state_store", lambda: store)
    monkeypatch.setattr(gateway, "_persist_audit_event", persist_audit)
    h.ledger = AuditedLedger.build()
    previous_ledger = spend_guard.use_ledger(h.ledger)

    # Temporal and time.
    monkeypatch.setattr(temporal_workflow, "execute_activity", h.temporal.execute_activity)
    monkeypatch.setattr(temporal_client, "execute_or_join_workflow", h.temporal.execute_or_join)
    monkeypatch.setitem(verify_alert_cleared.__kwdefaults__, "sleep", h.clock.sleep)

    from sre_agent.trace_evidence import get_run_trace_recorder

    h.recorder = get_model_accounting_recorder()
    h.recorder.reset()
    get_run_trace_recorder().reset()
    try:
        # Any type the checkpoint serializer was not told of: one it refuses
        # comes back as a plain dict when the approved run resumes.
        h.unregistered_types = []
        unregister = register_serde_event_listener(h.unregistered_types.append)
        try:
            yield h
        finally:
            unregister()
    finally:
        spend_guard.use_ledger(previous_ledger)
        h.recorder.reset()
        get_run_trace_recorder().reset()


LABELS = {"alertname": ALERT, "service": SERVICE, "namespace": NAMESPACE, "severity": "critical"}
ANNOTATIONS = {"summary": "checkout-service 5xx ratio above 0.45"}


def _initial_state(manifest, manifest_id: str) -> Dict[str, Any]:
    """The state ``agent_runtime._run_graph_impl`` builds for an alert."""
    from sre_agent.agent_state import AlertContext

    return {
        "messages": [HumanMessage(content=f"Investigate alert: {ALERT}")],
        "ooda_phase": "OBSERVE",
        "alert_context": AlertContext(
            alert_name=ALERT,
            severity="critical",
            labels=LABELS,
            annotations=ANNOTATIONS,
            starts_at=ONSET.isoformat(),
        ),
        "next": "supervisor",
        "agent_results": {},
        "current_query": f"Investigate alert: {ALERT} (service={SERVICE}; namespace={NAMESPACE})",
        "metadata": {
            "llm_provider": CONTEXT.llm_provider,
            "llm_router_enabled": CONTEXT.llm_router_enabled,
            "llm": CONTEXT.llm_manifest(),
            "organization_id": ORG,
            "cluster_id": CLUSTER,
            "incident_id": INCIDENT,
            "run_id": JOB,
            "job_id": JOB,
            "cluster_namespace": NAMESPACE,
            "cluster_environment": CONTEXT.environment,
            "run_manifest_id": manifest_id,
            "run_manifest_sha256": manifest.sha256,
            "root_trace_id": manifest.root_trace_id,
        },
        "requires_collaboration": True,
        "agents_invoked": [],
        "final_response": None,
        "auto_approve_plan": True,
        "session_id": INCIDENT,
        "user_id": "alertmanager",
    }


async def _stream(graph, graph_input, config, trajectory):
    output: Dict[str, Any] = {}
    async for event in graph.astream(graph_input, config=config):
        for node, node_output in event.items():
            if node == "__interrupt__":
                continue
            trajectory.append(node)
            if isinstance(node_output, dict):
                output = {**output, **node_output}
    return output


async def _incident(h):
    """Investigate to the approval interrupt, approve, resume; return everything."""
    from langgraph.types import Command

    from sre_agent import tracing
    from sre_agent.approval_flow import (
        compute_action_hash,
        current_approval_interrupt,
        finish_resumed_run,
        fold_resumed_run,
        resume_remediation_config,
        validate_pending_approval,
    )
    from sre_agent.audit_context import set_audit_context
    from sre_agent.checkpointer import _memory_saver, thread_config, thread_id_from_state
    from sre_agent.graph_builder import build_multi_agent_graph
    from sre_agent.incident_status import compute_incident_status
    from sre_agent.model_accounting import get_model_accounting_recorder
    from sre_agent.model_router import bind_anchor_model, bind_api_key
    from sre_agent.multi_agent_langgraph import get_current_time
    from sre_agent.run_manifest import build_run_manifest
    from sre_agent.trace_evidence import get_run_trace_recorder

    tools = [get_current_time, *world_tools(h.world)]
    # Provenance before any model or tool call, as the alert path builds it.
    manifest = build_run_manifest(
        execution_context=CONTEXT,
        tools=tools,
        incident_id=INCIDENT,
        job_id=JOB,
        input_payload={
            "alert_name": ALERT,
            "labels": LABELS,
            "annotations": ANNOTATIONS,
            "starts_at": ONSET.isoformat(),
            "severity": "critical",
        },
        root_trace_id=ROOT_TRACE,
        created_at=ONSET,
    )
    manifest_id = str(uuid.uuid5(uuid.NAMESPACE_URL, manifest.sha256))
    get_run_trace_recorder().start_run(
        root_trace_id=ROOT_TRACE, run_manifest_id=manifest_id, incident_id=INCIDENT, job_id=JOB
    )

    bind_api_key(API_KEY)
    bind_anchor_model(CONTEXT.llm_model)
    set_audit_context(
        incident_id=INCIDENT,
        agent_name="SRE Agent",
        organization_id=ORG,
        cluster_id=CLUSTER,
        run_id=INCIDENT,
    )
    graph = build_multi_agent_graph(
        tools=tools,
        llm_provider="anthropic",
        checkpointer=_memory_saver(),
        execution_context=CONTEXT,
    )
    state = _initial_state(manifest, manifest_id)
    thread_id = thread_id_from_state(state)
    # The alert path's run config (agent_runtime._run_graph_impl).
    config = thread_config(
        thread_id,
        {
            "metadata": tracing.trace_attributes(
                "investigate-incident",
                context=CONTEXT,
                session_id=INCIDENT,
                trigger="alert",
                tags=[f"service:{SERVICE}"],
                metadata={
                    "run_manifest_id": manifest_id,
                    "root_trace_id": ROOT_TRACE,
                    "incident_id": INCIDENT,
                    "job_id": JOB,
                    "alert_name": ALERT,
                    "alert_severity": "critical",
                },
            ),
        },
    )
    run = types.SimpleNamespace(
        investigation=[], remediation=[], manifest=manifest, manifest_id=manifest_id
    )

    run.investigation_output = await _stream(graph, state, config, run.investigation)
    # The alert path closes its run at the interrupt; the resume appends to it.
    get_model_accounting_recorder().finalize_trace(ROOT_TRACE, status="success")
    get_run_trace_recorder().finish_run(ROOT_TRACE, status="success")
    # The job result the alert path persists at the pause.
    paused_accounting = get_model_accounting_recorder().summary(root_trace_id=ROOT_TRACE)
    run.paused_result = {
        "model_accounting": paused_accounting,
        "trace_completeness": get_run_trace_recorder().summary(
            root_trace_id=ROOT_TRACE, model_accounting=paused_accounting
        ),
    }
    snapshot = await graph.aget_state(config)
    run.interrupt = current_approval_interrupt(snapshot)
    run.writes_before_approval = list(h.cluster.patches)
    run.calls_before_approval = len(h.api.calls)

    # decide_action_approval, minus Slack and its database transaction.
    payload = run.interrupt
    row = h.approvals.rows[payload["approval_request_id"]]
    assert payload["thread_id"] == row["thread_id"]
    assert compute_action_hash(payload["report"]) == row["action_hash"] == payload["action_hash"]
    validate_pending_approval(
        status=row["status"],
        stored_action_hash=row["action_hash"],
        submitted_action_hash=payload["action_hash"],
        expires_at=row["expires_at"],
    )
    assert h.approvals.compare_and_set(payload["approval_request_id"], "pending", "approved")
    assert not h.approvals.compare_and_set(payload["approval_request_id"], "pending", "approved")

    resume = Command(
        resume={
            "approved": True,
            "approval_request_id": payload["approval_request_id"],
            "action_hash": payload["action_hash"],
        }
    )
    # The run config decide_action_approval resumes under, from the checkpoint.
    resume_config = resume_remediation_config(
        thread_id=row["thread_id"],
        context=CONTEXT,
        incident_id=INCIDENT,
        approver_user_id=APPROVER,
        approval_request_id=payload["approval_request_id"],
        action_hash=row["action_hash"],
        state_values=snapshot.values,
    )
    assert resume_config["configurable"]["thread_id"] == thread_id
    run.resume_metadata = resume_config["metadata"]
    run.output = await _stream(graph, resume, resume_config, run.remediation)
    run.act_report = (run.output.get("metadata") or {}).get("act_report") or {}
    run.verification = run.act_report.get("verification")
    run.status = compute_incident_status(run.output, run.act_report, run.verification)
    run.final = (await graph.aget_state(resume_config)).values
    # What decide_action_approval folds into the job the investigation paused.
    finish_resumed_run(ROOT_TRACE, status="success")
    run.record = fold_resumed_run(
        run.paused_result,
        root_trace_id=ROOT_TRACE,
        approval_request_id=payload["approval_request_id"],
        status="success",
    )
    run.accounting = run.record["model_accounting"]
    run.trace = run.record["trace_completeness"]
    return run


# ── The dry run ──────────────────────────────────────────────────────────────


STRUCTURED_SITES = ("InvestigationPlan", "ReflectorAnalysis", "RemediationPlan")
# Which model line each call site is routed to. The anchor's line is the anchor
# itself; any other line is the catalog's pinned model for it.
ROUTES = {
    "specialist": "sonnet",
    "specialist_report": "sonnet",
    "supervisor": "haiku",
    "InvestigationPlan": "opus",
    "ReflectorAnalysis": "opus",
    "RemediationPlan": "opus",
    "runbook_writer": "haiku",
}
PROVENANCE_ONLY = {
    "missing provenance.code_sha",
    "provenance working tree has uncommitted changes",
}


def _call_site(asked_for: str) -> str:
    if asked_for.startswith("lane:"):
        return "specialist"
    if asked_for.startswith("text:You are the Supervisor"):
        return "supervisor"
    if re.match(r"text:You are the \w+ Specialist", asked_for):
        return "specialist_report"
    return asked_for


def _report(h, run) -> None:
    """Printed on every run; pytest shows it when an assertion fails."""
    print("network:", h.network.attempts, "refused:", h.wire.refused)
    print("rejections:", h.api.rejections, "script errors:", h.api.script_errors)
    print("unanswered:", h.world.unanswered)
    print("timeline:", h.timeline.types())
    for call in h.api.calls:
        u = call["usage"]
        print(
            f"call: {call['asked_for'][:48]:48} {call['model']:28} choice={call['tool_choice']} "
            f"sampling={call['sampling']} bp={call['breakpoints']} in={u['input_tokens']} "
            f"read={u['cache_read_input_tokens']} write={sum(u['cache_creation'].values())} "
            f"out={u['output_tokens']}"
        )
    if run is not None:
        print("trajectory:", run.investigation, run.remediation, "status:", run.status)
        print("verification:", run.verification)
        print("accounting:", run.accounting["completeness_reasons"], run.accounting["cost_usd"])
        print("trace:", run.trace["completeness_reasons"], run.trace["span_counts"])


def test_dry_run_alert_to_verified_rollback(dry_run):
    from sre_agent import model_catalog
    from sre_agent.incident_status import IncidentStatus

    h = dry_run
    run = None
    try:
        run = asyncio.run(_incident(h))
    finally:
        _report(h, run)

    # Nothing left the process, and every edge was asked only what it answers.
    assert h.network.attempts == []
    assert h.wire.refused == []
    assert h.world.unanswered == []
    # The paused run came back from its checkpoint with every type intact.
    assert h.unregistered_types == []
    assert h.api.rejections == [], "a request the Messages API would refuse"
    assert h.api.script_errors == [], "a scripted reply the client's own schema refuses"

    # The investigation reaches the approval interrupt holding the bound rollback.
    assert run.investigation == [
        "prepare", "infra_prescan",
        "supervisor", "evidence_team", "supervisor", "runbooks_agent",
        "supervisor", "reflector", "planner", "aggregate", "severity_telemetry",
        "rollback_binding", "approval_prepare",
    ]  # fmt: skip
    report = run.interrupt["report"]
    assert report["aggregate_decision"] == "requires_approval"
    [action] = report["action_reports"]
    binding = action["parameters"]["rollback_binding"]
    assert (action["action_type"], action["target"], action["decision"]) == (
        "rollback", SERVICE, "requires_approval"
    )
    assert (binding["to_revision"], binding["to_images"]) == (1, {"checkout": GOOD})
    assert (binding["expected_revision"], binding["expected_images"]) == (2, {"checkout": BAD})
    assert run.writes_before_approval == []
    assert len(h.notified) == 1

    # Approved, it runs once: one workflow, one gateway write under the
    # incident lock, audited, and the probe sees the alert clear.
    assert run.remediation == ["approval_gate", "act_gate"]
    assert len(h.temporal.starts) == 1
    assert h.temporal.activities == ["execute_live_action_activity"]
    assert (h.incidents.guard_entries, h.incidents.guarded_writes) == (1, 1)
    # The applied rollback is reported as applied, so an alert that clears
    # while it is verified reads as evidence, not an external close.
    assert h.incidents.applied_reports == [True]
    assert h.incidents.status == "REMEDIATION_IN_PROGRESS"
    assert len(h.cluster.patches) == 1 and h.cluster.image == GOOD
    assert h.audits == [("EXECUTED", True)]
    [live] = run.act_report["live_results"]
    assert (live["action_type"], live["status"]) == ("rollback", "EXECUTED")
    assert run.verification["status"] == "RESOLVED"
    assert run.verification["signal"] == "alert_state"
    # The probe's "before" reaches the act report (the dashboard's probe row).
    assert (run.verification["original_value"], run.verification["current_value"]) == (1.0, 0.0)
    # …and survives the checkpoint, which keeps the report under `metadata`
    # (what /incidents/{id}/status returns as `values`), not at the top level.
    assert run.final["metadata"]["act_report"]["verification"]["original_value"] == 1.0
    assert "act_report" not in run.final
    assert sum(h.clock.sleeps) >= ALERT_HOLD_SECONDS
    # A verified fix still waits for a human to acknowledge it.
    assert run.status == IncidentStatus.PENDING_ACKNOWLEDGMENT

    # Every call site gets its model line, and every request is one the
    # current API accepts: no retired model, no sampling where it is refused,
    # structured output forced through its tool.
    calls = h.api.calls
    sites = [_call_site(call["asked_for"]) for call in calls]
    assert set(sites) <= set(ROUTES), sorted(set(sites) - set(ROUTES))
    anchor_line = model_catalog.line_of(ANCHOR)
    for site, call in zip(sites, calls):
        line = ROUTES[site]
        assert call["model"] == (ANCHOR if line == anchor_line else model_catalog.routed_model(line)), site
        assert model_catalog.status(call["model"]) != model_catalog.RETIRED, call["model"]
        if not model_catalog.accepts_sampling_params(call["model"]):
            assert call["sampling"] == {}, (site, call["sampling"])
        forced = call["tool_choice"] in ("any", "tool")
        assert forced == (site in STRUCTURED_SITES), (site, call["tool_choice"])
    # After approval, the only model call writes the verified runbook.
    assert run.calls_before_approval == len(calls) - 1
    # The job record paused before that call and now covers it.
    assert run.paused_result["model_accounting"]["calls"] == run.calls_before_approval
    assert run.paused_result["trace_completeness"]["complete"] is False
    assert run.record["accounting_scope"] == "whole_run"
    assert sites[run.calls_before_approval:] == ["runbook_writer"]

    # A second alert folded into this incident gets no investigation of its
    # own, so every lane and the diagnosis have to be shown it.
    for site, call in zip(sites, calls):
        if call["asked_for"].startswith("lane:") or site == "ReflectorAnalysis":
            assert call["names_folded_alert"], call["asked_for"]
        # Its own restart must not read as an unexplained rollout.
        if site in ("ReflectorAnalysis", "RemediationPlan"):
            assert call["names_own_change"], call["asked_for"]

    # A specialist's second turn reads its first turn's cached prefix.
    lanes: Dict[str, List[Dict[str, Any]]] = {}
    for call in calls:
        if call["asked_for"].startswith("lane:"):
            lanes.setdefault(call["asked_for"], []).append(call)
    assert sorted(lanes) == ["lane:kubernetes", "lane:logs", "lane:metrics", "lane:runbooks"]
    for lane, turns in lanes.items():
        assert sum(turns[0]["usage"]["cache_creation"].values()) > 0, lane
        assert all(turn["usage"]["cache_read_input_tokens"] > 0 for turn in turns[1:]), lane
    # A one-shot call pays no cache write nothing would read: the investigation
    # plan and the remediation plan are made once per incident.
    for site, call in zip(sites, calls):
        if site in ("InvestigationPlan", "RemediationPlan"):
            assert call["breakpoints"] == 0, site
            assert sum(call["usage"]["cache_creation"].values()) == 0, site

    # Spend: every call was reserved before it was sent and settled at no more
    # than its reservation, and the ledger agrees with accounting.
    settled = list(h.ledger.settlements.values())
    assert len(h.ledger.reservations) == len(settled) == len(calls)
    assert all(r["refused"] is None and r["incident_id"] == INCIDENT for r in h.ledger.reservations)
    assert all(reserved >= actual > 0 for reserved, actual in settled)
    assert run.accounting["complete"] is True, run.accounting["completeness_reasons"]
    assert run.accounting["calls"] == len(calls)
    assert run.accounting["fallbacks"] == []
    # Priced from the bundled LiteLLM table every replay sees, not a live one.
    [table] = run.accounting["price_tables"]
    assert table.startswith("litellm==") and not table.endswith("+live")
    assert abs(sum(actual for _, actual in settled) - run.accounting["cost_usd"] * 1e6) <= len(calls)

    # Accounting counts what the API reported, cache reads and writes
    # included, prices each cache write at the TTL the API says it was written
    # at, and attributes every call -- after approval too -- to this run's
    # trace, manifest, incident and job.
    records = h.recorder.records()
    wire = sorted(
        (
            u["input_tokens"] + u["cache_read_input_tokens"] + sum(u["cache_creation"].values()),
            u["cache_read_input_tokens"],
            u["cache_creation"]["ephemeral_5m_input_tokens"],
            u["cache_creation"]["ephemeral_1h_input_tokens"],
            u["output_tokens"],
        )
        for u in (call["usage"] for call in calls)
    )
    accounted = sorted(
        (
            r["tokens"]["input"],
            r["tokens"]["cache_read"],
            (r["cache_writes"] or {}).get("5m", 0),
            (r["cache_writes"] or {}).get("1h", 0),
            r["tokens"]["output"],
        )
        for r in records
    )
    assert accounted == wire
    assert run.accounting["cache_ttl_sources"] == ["reported"]
    identity = {
        "root_trace_id": ROOT_TRACE,
        "run_manifest_id": run.manifest_id,
        "incident_id": INCIDENT,
        "job_id": JOB,
    }
    assert all(r["trace"] == identity for r in records)
    assert {k: run.resume_metadata[k] for k in identity} == identity

    # The trace holds every span kind the act path owes, and the manifest
    # fingerprints the run; only this checkout's own state can make it
    # non-comparable.
    assert run.trace["complete"] is True, run.trace["completeness_reasons"]
    assert run.trace["action_path"] == "entered"
    assert run.trace["span_counts"]["model"] == len(calls)
    assert run.trace["span_counts"]["mutation"] == 1
    assert run.trace["span_counts"]["verification"] == 1
    assert set(run.manifest.non_comparable_reasons) <= PROVENANCE_ONLY

    # Evidence: one sha-checked transcript per specialist that ran.
    assert sorted(h.evidence.transcripts()) == [
        "kubernetes_agent", "logs_agent", "metrics_agent", "runbooks_agent"
    ]  # fmt: skip
    assert not (run.final.get("metadata") or {}).get("evidence_artifact_errors")
    # Every source the diagnosis cites is one a specialist really read there.
    grounding = (run.final.get("metadata") or {})["evidence_grounding"]
    assert grounding["status"] == "checked"
    assert "unmatched" not in grounding["citations"]

    # What the run learned, scoped to its tenant: memory is searched, and the
    # verified recovery is stored once. The authored runbook licensed the plan,
    # so drafts were not consulted; the generated runbook is published and
    # indexed.
    tenant = {"organization_id": ORG, "cluster_id": CLUSTER}
    assert h.memory.searches and all(s == tenant for s in h.memory.searches)
    [stored] = h.memory.stored
    assert "Verification: RESOLVED" in stored["resolution"]
    assert h.runbook_drafts.searches == []
    [page] = h.runbook_drafts.published
    assert GENERATED_RUNBOOK.strip() in page["body"]
    [indexed] = h.runbook_drafts.indexed
    assert indexed["url"] == run.act_report["generated_runbook"]
    timeline = h.timeline.types()
    assert timeline.index("approval") < timeline.index("act")


def test_importing_the_agent_makes_no_network_call():
    """LiteLLM's price table and tiktoken's encoding are local, not fetched.

    Runs in a fresh interpreter, because by now this process has long since
    imported everything once.
    """
    probe = "\n".join(
        [
            "import socket",
            "attempts = []",
            "def refuse(*args, **kwargs):",
            "    attempts.append(args[-1:])",
            "    raise OSError('refused')",
            "socket.getaddrinfo = refuse",
            "socket.socket.connect = refuse",
            "import sre_agent.graph_builder, sre_agent.model_accounting, sre_agent.spend_guard",
            "import litellm",
            "from sre_agent.context_compaction import _tokenizer",
            "assert _tokenizer() is not None, 'cl100k_base is not available offline'",
            "print(len(attempts), len(litellm.model_cost) > 0)",
        ]
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("LITELLM_LOCAL_MODEL_COST_MAP", "TIKTOKEN_CACHE_DIR")
    }
    env.update(PYTHONPATH=str(ROOT / "src"), PYTHON_DOTENV_DISABLED="1")
    result = subprocess.run(
        [sys.executable, "-c", probe], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180
    )
    assert result.returncode == 0, result.stderr[-3000:]
    assert result.stdout.split()[-2:] == ["0", "True"], result.stdout[-2000:]
