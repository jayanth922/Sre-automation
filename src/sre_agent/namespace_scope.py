#!/usr/bin/env python3
"""R03 cluster-namespace scope helpers for execution and mutations."""

from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, MutableMapping, Set

from .execution_context import ExecutionContext, is_production_runtime
from .metrics_profile import service_label as cluster_service_label


_NAMESPACE_ARG_TOOLS = frozenset(
    {
        "get_pod_status",
        "list_pods",
        "list_services",
        "list_deployments",
        "list_events",
        "get_service_endpoints",
        "get_pod_logs",
        "get_deployment_status",
        "get_deployment_spec",
        "get_rollout_history",
        "restart_deployment",
        "scale_deployment",
        "rollback_deployment",
        "get_rollout_state",
        "patch_resource_limits",
        "query_logs",
        "get_error_logs",
        "analyze_log_patterns",
        "get_metric",
        "get_metric_range",
        "get_golden_signals",
        "sandbox_provision",
        "sandbox_status",
        "sandbox_logs",
        "sandbox_teardown",
    }
)
_QUERY_TOOLS = frozenset(
    {
        "query_logs",
        "get_error_logs",
        "analyze_log_patterns",
        "get_metric",
        "get_metric_range",
        "get_golden_signals",
    }
)
_QUERY_ONLY_TOOLS = frozenset(
    {"query_logs", "analyze_log_patterns", "get_metric", "get_metric_range"}
)
_SCOPED_READ_TOOLS = frozenset(
    {*_NAMESPACE_ARG_TOOLS, "list_commits", "list_pull_requests", "search_runbooks"}
)
_POSITIVE_NAMESPACE_SELECTOR = re.compile(
    r'namespace\s*(?:=|=~)\s*"([^"]*)"', re.IGNORECASE
)
_SELECTOR_LABEL = re.compile(
    r'([a-zA-Z_][a-zA-Z0-9_]*)\s*(?:=|=~)\s*"[^"]+"'
)
_TARGET_LABELS = frozenset(
    {
        "app",
        "app_kubernetes_io_name",
        "container",
        "deployment",
        "instance",
        "job",
        "pod",
        "service",
        "service_name",
    }
)
_RELATIVE_TIME = re.compile(r"^(\d+)([smhd])$")

MAX_INVESTIGATION_WINDOW = timedelta(minutes=30)
MAX_CODE_CHANGE_WINDOW = timedelta(hours=3)


class InvestigationQueryScopeError(ValueError):
    """A read was too broad to be useful or economical for one incident."""


# The time arguments `_enforce_investigation_query_scope` refuses a call
# without. The tool wrapper marks them required in the schema the model is
# given, so the model learns this from the tool definition rather than from a
# refusal that costs one of its few turns: rehearsal 4 (2026-12-19) spent a
# metrics turn on `get_metric` without `time` and a GitHub turn on
# `list_commits` without `since`.
SCOPED_TIME_ARGUMENTS: Mapping[str, tuple[str, ...]] = {
    "query_logs": ("start_time", "end_time"),
    "analyze_log_patterns": ("start_time", "end_time"),
    "get_error_logs": ("start_time", "end_time"),
    "get_metric": ("time",),
    "get_metric_range": ("start_time", "end_time"),
    "get_golden_signals": ("time",),
    "list_commits": ("since",),
}

_MISSING_TIME = (
    "an explicit time value is required: pass the alert's start time "
    '(RFC3339 or unix seconds), a relative offset such as "10m", or '
    '"now" for the current value'
)
_MISSING_COMMIT_SINCE = (
    "list_commits requires `since`: the start of a window of at most three "
    "hours that ends at the alert (RFC3339, unix seconds, or a relative "
    'offset such as "2h"). If a window you already read held no commits, '
    "that is your finding: report it rather than searching again."
)


def _parse_query_time(
    value: Any, *, now: datetime, missing: str = _MISSING_TIME
) -> datetime:
    text = str(value or "").strip()
    if not text:
        raise InvestigationQueryScopeError(missing)
    if text.lower() == "now":
        return now
    relative = _RELATIVE_TIME.fullmatch(text.lower())
    if relative:
        amount = int(relative.group(1))
        unit = relative.group(2)
        return now - timedelta(
            seconds=amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        )
    try:
        return datetime.fromtimestamp(float(text), tz=timezone.utc)
    except (ValueError, OSError):
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvestigationQueryScopeError(
            f"invalid time value {text!r}; use RFC3339, unix time, or a relative value"
        ) from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _require_bounded_window(
    tool_name: str,
    args: MutableMapping[str, Any],
    *,
    start_key: str = "start_time",
    end_key: str = "end_time",
    max_window: timedelta = MAX_INVESTIGATION_WINDOW,
    advice: str = "Query the alert window first.",
    missing_start: str = _MISSING_TIME,
) -> None:
    now = datetime.now(timezone.utc)
    start = _parse_query_time(args.get(start_key), now=now, missing=missing_start)
    end = _parse_query_time(args.get(end_key), now=now)
    window = end - start
    if window.total_seconds() < 0:
        raise InvestigationQueryScopeError(
            f"{tool_name} end time must not precede start time"
        )
    if window > max_window:
        raise InvestigationQueryScopeError(
            f"{tool_name} window is {window}; maximum incident window is "
            f"{max_window}. {advice}"
        )


def _require_targeted_query(
    tool_name: str, query: Any, service_label: str | None = None
) -> None:
    text = str(query or "").strip()
    if not text:
        raise InvestigationQueryScopeError(f"{tool_name} requires a query")
    labels = {match.group(1).lower() for match in _SELECTOR_LABEL.finditer(text)}
    if not labels & (_TARGET_LABELS | {(service_label or "service").lower()}):
        raise InvestigationQueryScopeError(
            f"{tool_name} requires an incident target selector such as "
            'service="...", app="...", job="...", or pod="..."'
        )


def _positive_int(value: Any, default: int) -> int:
    try:
        return max(int(value), 1)
    except (TypeError, ValueError):
        return default


def _enforce_investigation_query_scope(
    tool_name: str,
    arguments: MutableMapping[str, Any],
    service_label: str | None = None,
) -> MutableMapping[str, Any]:
    """Bound high-volume reads even when the model ignores its prompt."""
    args = dict(arguments)

    if tool_name in {"query_logs", "analyze_log_patterns"}:
        _require_targeted_query(tool_name, args.get("logql"), service_label)
        _require_bounded_window(tool_name, args)
        ceiling = 100 if tool_name == "query_logs" else 1000
        args["limit"] = min(_positive_int(args.get("limit"), ceiling), ceiling)
    elif tool_name == "get_error_logs":
        if not str(args.get("app") or "").strip():
            raise InvestigationQueryScopeError(
                "get_error_logs requires the affected app/service"
            )
        _require_bounded_window(tool_name, args)
        args["limit"] = min(_positive_int(args.get("limit"), 100), 100)
    elif tool_name == "get_metric":
        _require_targeted_query(tool_name, args.get("query"), service_label)
        _parse_query_time(args.get("time"), now=datetime.now(timezone.utc))
    elif tool_name == "get_metric_range":
        _require_targeted_query(tool_name, args.get("query"), service_label)
        _require_bounded_window(tool_name, args)
    elif tool_name == "get_golden_signals":
        if not str(args.get("service") or "").strip():
            raise InvestigationQueryScopeError(
                "get_golden_signals requires the affected service"
            )
        _parse_query_time(args.get("time"), now=datetime.now(timezone.utc))
    elif tool_name == "list_commits":
        # Without an end GitHub reads up to the present, so say that rather
        # than spend one of the lane's few turns asking for it.
        args["until"] = args.get("until") or datetime.now(timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        _require_bounded_window(
            tool_name,
            args,
            start_key="since",
            end_key="until",
            max_window=MAX_CODE_CHANGE_WINDOW,
            advice=(
                "A wider window is never allowed, so do not ask for one: end it "
                "at the alert, and if it holds no commits, report that as your "
                "finding."
            ),
            missing_start=_MISSING_COMMIT_SINCE,
        )
        args["limit"] = min(_positive_int(args.get("limit"), 20), 20)
    elif tool_name == "list_pull_requests":
        args["limit"] = min(_positive_int(args.get("limit"), 10), 10)
    elif tool_name == "search_runbooks":
        alert_name = str(args.get("alert_name") or "").strip()
        runbook_id = str(args.get("runbook_id") or "").strip()
        service = str(args.get("service") or "").strip()
        incident_type = str(args.get("incident_type") or "").strip()
        if not (alert_name or runbook_id or (service and incident_type)):
            raise InvestigationQueryScopeError(
                "search_runbooks requires an exact alert name/runbook id or "
                "both affected service and incident type: pass alert_name set to "
                "the firing alert's name (a free-text query alone is too broad)"
            )
    elif tool_name == "list_pods":
        if not any(
            str(args.get(key) or "").strip() for key in ("label_selector", "pod_ip")
        ):
            raise InvestigationQueryScopeError(
                "list_pods requires the affected workload label_selector, or "
                "the pod_ip of a client address to identify"
            )
        args["limit"] = min(_positive_int(args.get("limit"), 50), 50)
    elif tool_name == "list_events":
        if not str(args.get("involved_object_name") or "").strip():
            raise InvestigationQueryScopeError(
                "list_events requires the affected pod or deployment name"
            )
        args["limit"] = min(_positive_int(args.get("limit"), 50), 50)
    elif tool_name == "get_pod_logs":
        args["tail_lines"] = min(
            _positive_int(args.get("tail_lines"), 100), 200
        )
    return args


class NamespaceScopeError(PermissionError):
    """An operation attempted to leave the authorized cluster namespace."""


def namespace_required() -> bool:
    configured = os.getenv("REQUIRE_CLUSTER_NAMESPACE", "").strip().lower()
    if configured in {"1", "true", "yes"}:
        return True
    if configured in {"0", "false", "no"}:
        return False
    return is_production_runtime() or os.getenv("AGENT_MODE", "").lower() == "api"


def allowed_namespaces(context: ExecutionContext) -> Set[str]:
    allowed = {item for item in context.allowlist if item}
    if context.namespace:
        allowed.add(context.namespace)
    return allowed


def require_cluster_namespace(context: ExecutionContext) -> str:
    """Fail closed when multi-tenant/API runtime has no configured namespace."""
    namespace = (context.namespace or "").strip()
    if namespace:
        return namespace
    if namespace_required():
        raise NamespaceScopeError(
            "Cluster namespace is required for scoped investigations and mutations"
        )
    return ""


def _selector_spans(query: str) -> list[tuple[int, int]]:
    """Locate the inside of every label-selector block in the query.

    A binary operation has one selector block per side, so anything that looks
    at `query.index("{")` alone sees half the query. Quoted strings are skipped
    so a `|= "{status}"` line filter or a `line_format "{{.pod}}"` template is
    never mistaken for a selector. A brace nested outside a string, or an
    unbalanced one, is not valid in a selector, and this fails closed on both
    rather than guessing where the block ends.
    """
    spans: list[tuple[int, int]] = []
    quote: str | None = None
    start = -1
    index = 0
    while index < len(query):
        char = query[index]
        if quote is not None:
            if char == "\\" and quote != "`":
                index += 2
                continue
            if char == quote:
                quote = None
        elif char in "\"'`":
            quote = char
        elif char == "{":
            if start >= 0:
                raise NamespaceScopeError(
                    "Scoped metric/log query has an invalid selector"
                )
            start = index + 1
        elif char == "}":
            if start < 0:
                raise NamespaceScopeError(
                    "Scoped metric/log query has an invalid selector"
                )
            spans.append((start, index))
            start = -1
        index += 1
    if start >= 0 or quote is not None:
        raise NamespaceScopeError("Scoped metric/log query has an invalid selector")
    return spans


def _scope_query(query: str, namespace: str) -> str:
    """Require one exact positive namespace selector in PromQL/LogQL.

    Every selector block is scoped, not just the first. `rate(a{job="x"}[5m]) /
    rate(b{job="y"}[5m])` used to come back with the namespace on the left side
    only, and the right side read whatever the neighbouring tenant was
    emitting; so did the second half of a query that named the namespace once.
    """
    matches = _POSITIVE_NAMESPACE_SELECTOR.findall(query)
    if any(value != namespace for value in matches):
        raise NamespaceScopeError(
            f"Query namespace selector is outside configured namespace '{namespace}'"
        )
    spans = _selector_spans(query)
    if not spans:
        raise NamespaceScopeError(
            "Scoped metric/log query must include a label selector"
        )
    scoped = query
    # Right to left: rewriting a block shifts everything after it, and nothing
    # before it.
    for start, end in reversed(spans):
        block = scoped[start:end]
        if _POSITIVE_NAMESPACE_SELECTOR.search(block):
            # Already namespaced, and checked equal above — pin `=~` to `=`.
            block = _POSITIVE_NAMESPACE_SELECTOR.sub(
                f'namespace="{namespace}"', block
            )
        else:
            separator = "," if block.strip() else ""
            block = f'namespace="{namespace}"{separator}{block}'
        scoped = scoped[:start] + block + scoped[end:]
    return scoped


def enforce_tool_arguments(
    tool_name: str,
    arguments: Any,
    context: ExecutionContext,
    *,
    investigation_scope: bool | None = None,
) -> Any:
    """Apply tenant scope globally and bounded-read policy to investigators.

    Deterministic runtime callers (for example post-remediation verification)
    share the same MCP tools but are not model-directed searches. They retain
    namespace isolation without inheriting the specialists' time/limit gate.
    """
    if investigation_scope is None:
        from .audit_context import investigation_scope_active

        investigation_scope = investigation_scope_active()
    name = (tool_name or "").strip()
    if name == "list_namespaces":
        raise NamespaceScopeError(
            "Listing cluster namespaces is unavailable in a tenant-scoped runtime"
        )
    if not isinstance(arguments, Mapping):
        if name not in _SCOPED_READ_TOOLS:
            return arguments
        raise NamespaceScopeError(
            f"Tool '{name}' requires mapping arguments for namespace enforcement"
        )

    args = dict(arguments)
    # The cluster's own label for a service names a target like any other.
    own_label = cluster_service_label(context.credentials.get("metrics_config"))
    if name not in _NAMESPACE_ARG_TOOLS:
        return (
            _enforce_investigation_query_scope(name, args, own_label)
            if investigation_scope
            else args
        )
    allowed = allowed_namespaces(context)
    configured = require_cluster_namespace(context)
    supplied = str(args.get("namespace") or "").strip()
    if supplied and supplied not in allowed:
        raise NamespaceScopeError(
            f"Namespace '{supplied}' is outside cluster scope {sorted(allowed)}"
        )
    effective = configured or supplied
    if not effective:
        raise NamespaceScopeError(
            f"Tool '{name}' requires an explicit authorized namespace"
        )
    if name in _QUERY_ONLY_TOOLS:
        args.pop("namespace", None)
    else:
        args["namespace"] = effective

    if name in _QUERY_TOOLS:
        for key in ("query", "promql", "logql", "expr"):
            value = args.get(key)
            if isinstance(value, str) and value.strip():
                args[key] = _scope_query(value, effective)
    return (
        _enforce_investigation_query_scope(name, args, own_label)
        if investigation_scope
        else args
    )


def assert_action_namespace(action: Any, context: ExecutionContext) -> None:
    """Reject remediation actions that omit or leave the configured namespace."""
    allowed = allowed_namespaces(context)
    required = require_cluster_namespace(context)
    params = getattr(action, "parameters", None) or {}
    if not isinstance(params, MutableMapping) and not isinstance(params, dict):
        raise NamespaceScopeError("Action parameters must be a mapping")
    params = dict(params)
    supplied = str(params.get("namespace") or "").strip()
    if not allowed and namespace_required():
        raise NamespaceScopeError("No mutation namespace is configured")
    if supplied and allowed and supplied not in allowed:
        raise NamespaceScopeError(
            f"Namespace '{supplied}' is outside cluster scope {sorted(allowed)}"
        )
    if required and not supplied:
        params["namespace"] = required
        if hasattr(action, "parameters"):
            try:
                action.parameters = params
            except Exception:
                pass
