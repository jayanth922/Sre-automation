#!/usr/bin/env python3
"""
MCP Tool Wrapper with Retry Logic and Structured Error Handling.

This module provides reliability hardening for MCP tool calls by:
1. Adding automatic retries with exponential backoff using tenacity
2. Raising `ToolExecutionError` — a structured `ToolError` inside an exception
   — when a tool is exhausted, so that every layer above (circuit breaker,
   audit log, langgraph's ToolNode, the supervisor's caveats) can tell a
   failure from an answer. It used to *return* the error text, which read as
   success everywhere and is the defect `ToolExecutionError` documents.
3. Refusing tools that only approved remediation may call
   (`investigation_write_guard`)
4. Enabling graceful degradation when tools are unavailable
"""

import asyncio
import functools
import json
import logging
import os
import re
from collections.abc import Mapping
from typing import Any, Callable, Optional
from datetime import datetime, timezone
import uuid

from pydantic import BaseModel
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    RetryError,
    before_sleep_log,
)

from .audit_context import get_audit_context, note_audit_write_failure
from .investigation_write_guard import (
    ToolNotAuthorizedError,
    wrap_tool_with_write_guard,
)
from backend.models import AgentAuditLog
# We need a session factory here. For now, we'll do a local import to avoid circular dep
# or assume the session is handled elsewhere. But for sync logging, we need a session.
from backend.database import SessionLocal

logger = logging.getLogger(__name__)


class ToolError(BaseModel):
    """Structured error returned when a tool fails after retries.
    
    This enables graceful degradation - the ReflectorNode can check for
    ToolError in findings and proceed without the failed tool's data.
    """
    tool_name: str
    error_message: str
    retry_count: int
    is_recoverable: bool = False
    suggestion: str = "Proceed with available data from other tools."
    
    def to_agent_response(self) -> str:
        """Format error for agent consumption."""
        return (
            f"Error: Tool {self.tool_name} failed after {self.retry_count} attempts. "
            f"Proceeding without this data. (Error: {self.error_message})"
        )


class ToolExecutionError(Exception):
    """A tool failure that is still a failure by the time anyone reads it.

    The retry wrapper used to `return error.to_agent_response()` — a plain
    string. Every layer above it is built to notice an exception, so returning
    made a total outage indistinguishable from a successful call. Probed on
    2026-09-15 against a tool that raises `ConnectionError` on every attempt:

        returned type : str
        is_tool_error : False        # the module cannot parse its own output
        cb failures   : {}           # circuit breaker recorded nothing
        audit statuses: ['PENDING', 'SUCCESS']

    Four consequences, all of them silent:

    * `record_failure` is unreachable through `wrap_all_tools_with_retry`'s
      composition, so the circuit breaker can never open and a dead MCP server
      is re-dialled with full backoff forever.
    * `AgentAuditLog` — the provenance record — stores the outage as SUCCESS,
      with the error text filed as the result.
    * langgraph's `ToolNode` only sets `ToolMessage.status == "error"` when the
      bound tool *raises*. `agent_nodes.py` calls that "the ONLY reliable
      signal for 'the tool itself failed'" and keys `tool_failures` off it, so
      `agent_tool_failures` was structurally always empty and the six places in
      `supervisor.py` that caveat a conclusion with it never fired. The system
      could not say "I concluded this with the metrics tool down."
    * `is_tool_error`/`parse_tool_error` parse JSON; `to_agent_response()`
      emits prose. The graceful-degradation contract in `ToolError`'s own
      docstring was broken at both ends.

    Raising is safe for the one production caller, but not for free: these
    tools are bound into `create_agent`, whose tool node absorbs only
    `ToolInvocationError` and re-raises the rest, so an unhandled raise here
    would kill the investigation instead of degrading it. That is why every
    specialist runs `specialist_middleware.ToolErrorMiddleware`, which hands
    failures to `handle_tool_execution_error`: this type — and the policy
    refusals beside it — becomes a `ToolMessage(status="error")`. The
    agent still gets a readable explanation and still continues; it just now
    gets a *typed* one, and so does everybody else on the way up.
    """

    def __init__(self, error: "ToolError"):
        super().__init__(error.to_agent_response())
        self.tool_error = error


@functools.lru_cache(maxsize=1)
def policy_refusals() -> tuple:
    """The exception types that mean "we decided not to run this".

    Both subclass `PermissionError`, but matching on `PermissionError` itself
    would sweep in a real 403 from a cluster we genuinely lack RBAC for —
    an environment failure the on-call needs to see as a failure, not as our
    own policy. So the two are named.
    """
    from .namespace_scope import InvestigationQueryScopeError, NamespaceScopeError

    return (
        ToolNotAuthorizedError,
        NamespaceScopeError,
        InvestigationQueryScopeError,
    )


def handle_tool_execution_error(exc: Exception) -> str:
    """The verdict on a tool's failure, for `ToolErrorMiddleware` behind each
    specialist: a message for the model, or the exception raised again.

    langgraph's own default only absorbs `ToolInvocationError` (bad arguments)
    and re-raises everything else, which would turn a dead MCP server into a
    dead investigation. Verified against the installed version by running a
    raising tool through a compiled graph: the `ConnectionError` propagated out
    of the node and killed the run.

    So `ToolExecutionError` has to be absorbed explicitly. Deciding it here,
    rather than catching everything, keeps the blanket catch off: a genuinely
    unexpected exception is still a crash we want to see, not a sentence
    dropped into the model's context.

    The middleware wraps a returned message in `ToolMessage(status="error")`,
    which is the signal `agent_nodes.py` records in `tool_failures`.

    A policy refusal is absorbed for a second reason, which a probe against
    a compiled graph on 2026-09-15 made concrete: an exception that leaves
    this node kills the node, and any *sibling* tool call langgraph started
    in the same parallel batch dies unfinished with it. So a refusal that
    escaped here would not merely go unread by the model — it would take the
    read-only calls beside it down too, which is the opposite of what the
    refusal text asks the agent to do. Both refusal types carry a message
    written to be read by the model, so returning it is the whole point.
    """
    if isinstance(exc, ToolExecutionError):
        return str(exc)
    if isinstance(exc, policy_refusals()):
        return str(exc)
    from langgraph.prebuilt.tool_node import ToolInvocationError

    if isinstance(exc, ToolInvocationError):
        return getattr(exc, "message", str(exc))
    raise exc


def _exhausted(tool_name: str, exc: BaseException, attempts: int) -> ToolError:
    return ToolError(
        tool_name=tool_name,
        error_message=str(exc) if exc else "Unknown error after retries",
        retry_count=attempts,
        is_recoverable=False,
        suggestion=f"The {tool_name} tool is unavailable. Proceed with data from other tools.",
    )


def _attempts_made(exc: "RetryError", default: int) -> int:
    """How many times the tool was actually called.

    The old code reported `retry_count=1` and logged "failed on first attempt"
    after tenacity had already retried, because `reraise=True` re-raises the
    *original* exception and the `except RetryError` branch was dead. The audit
    trail recorded a wrong attempt count for every exhausted tool.
    """
    last = getattr(exc, "last_attempt", None)
    return getattr(last, "attempt_number", default) or default


class MCPServerReportedFailure(RuntimeError):
    """An MCP call that succeeded at the protocol level and failed at the tool.

    `ToolExecutionError` closed one half of this: a tool that *raises* no
    longer reads as success. The other half is a tool that *returns* its own
    failure. MCP has a flag for exactly that -- `CallToolResult.isError` --
    and the adapter already honours it (`langchain_mcp_adapters/tools.py:180`
    raises `ToolException`), but none of our own servers set it. They answer
    200 with an error-shaped body:

        prometheus_real/server.py:436   {"metric_names": [], "error": "Could not connect to Prometheus"}
        loki_real/server.py:183         {"error": "Loki query failed: ..."}
        runbooks_notion/server.py:445   {"error": "No Notion credentials configured for this cluster"}

    Nothing above the wrapper read those, so a dead Prometheus arrived at the
    specialist as a finding, `record_failure` was never called, the audit row
    said SUCCESS, and the supervisor's "I concluded this with the metrics tool
    down" caveat could not fire -- the same four consequences
    `ToolExecutionError` documents, reached through the other door.

    Raised *inside* the retry loop on purpose. "Could not connect to
    Prometheus" is precisely what the retry wrapper exists for, and a server
    swallowing that into a payload is what made those retries dead.
    """


def _result_text(result: Any) -> Any:
    """Unwrap an MCP tool result to the text the server sent.

    Adapter results arrive as content blocks -- `[{"type": "text", "text":
    "<json>"}]` -- not as what the server wrote; the same unwrap
    `nl_query._parsed_tool_result` needs.
    """
    if isinstance(result, (list, tuple)) and result:
        first = result[0]
        if isinstance(first, Mapping) and "text" in first:
            return first["text"]
        if hasattr(first, "text"):
            return first.text
    return result


def _result_payload(result: Any) -> Optional[Mapping[str, Any]]:
    """The JSON object the server sent, if it sent one."""
    result = _result_text(result)
    if isinstance(result, str):
        text = result.strip()
        if not text.startswith("{"):
            return None
        try:
            result = json.loads(text)
        except ValueError:
            return None
    return result if isinstance(result, Mapping) else None


# How our own servers word a failure they return as plain text rather than JSON:
# "Error: <why>" or "Error getting|listing|querying|reading <what>: <why>".
# `decoding` is absent on purpose -- "Error decoding repository file" means the
# file is binary, which is an answer about the file.
_ERROR_TEXT = re.compile(
    r"Error(?:| (?:getting|listing|querying|reading) [^:\n]{1,80}): (?P<why>.+)",
    re.DOTALL,
)

# The status an error text carries, in the forms our clients actually write it:
# "(404)\nReason: ..." (kubernetes), "404 {...}" / "Not Found: 404 {...}"
# (PyGithub), "... (HTTP 400)" / "HTTP 503" (Prometheus). Never any bare
# three-digit number: "host='10.0.0.1', port=443" is an outage.
_ERROR_STATUS = re.compile(
    r"\A\((?P<k8s>\d{3})\)|(?:\A|: )(?P<github>\d{3})(?= \{|\Z)"
    r"|\bHTTP (?P<http>\d{3})\b"
)

# Statuses that say something about the request, not about the service. "No
# such deployment" is a finding and a malformed query is the model's to fix;
# retrying either returns the same answer, and counting it toward the breaker
# would take a working tool away from the rest of the investigation.
_REQUEST_STATUSES = frozenset({"400", "404", "409", "410", "422"})
_REQUEST_MISTAKE = re.compile(r"invalid since/until|container '[^'\n]*' not found")


def _text_failure(text: str) -> Optional[str]:
    """The failure a plain-text server reply reports, or None when the reply
    is data or is about the caller's own request."""
    text = text.strip()
    match = _ERROR_TEXT.match(text)
    if match is None:
        return None
    why = match.group("why")
    if _REQUEST_MISTAKE.match(why):
        return None
    status = _ERROR_STATUS.search(why)
    if status and next(filter(None, status.groups())) in _REQUEST_STATUSES:
        return None
    return text


def server_reported_failure(result: Any) -> Optional[str]:
    """The message an MCP server used to report its own failure, or None.

    Two forms, because our servers use two. Loki and the runbook server answer
    with a non-empty top-level JSON `error` string. GitHub, Kubernetes and
    Prometheus answer most failures with plain text: "Error: GitHub client not
    initialized.", "Error listing pods: (403)...". Only the first was read
    here until 2026-12, so a paid run recorded six dead GitHub calls as six
    successes and an unreachable cluster would have read as a finding.
    `test_tool_failure_contract.py` checks this against every error the servers
    return.

    A top-level `status` is not read here, even though `executor_real` marks
    its failures with `"status": "ERROR"`. On a read tool a status field is
    usually describing the cluster rather than the call -- a pod in phase
    `Failed`, a container whose reason is `Error` -- and treating those as
    tool failures would open the circuit breaker on a server that is working
    and answering correctly. The executor's failures do not need it: they
    travel the ACT path, which is not wrapped here and already reads `status`
    itself (`executor.py:725`).

    An `error` nested inside the data is data -- a log line, an error budget,
    a label value -- and is left alone for the same reason.
    """
    payload = _result_payload(result)
    if payload is None:
        text = _result_text(result)
        return _text_failure(text) if isinstance(text, str) else None
    error = payload.get("error")
    if isinstance(error, str) and error.strip():
        return error.strip()
    return None


def is_tool_error(result: Any) -> bool:
    """Check if a result is a ToolError (object, raised error, or JSON string)."""
    if isinstance(result, ToolExecutionError):
        return True
    if isinstance(result, ToolError):
        return True
    if isinstance(result, str):
        try:
            data = json.loads(result)
            return isinstance(data, dict) and "tool_name" in data and "error_message" in data
        except (json.JSONDecodeError, TypeError):
            pass
    return False


def parse_tool_error(result: Any) -> Optional[ToolError]:
    """Parse a ToolError from result if present."""
    if isinstance(result, ToolExecutionError):
        return result.tool_error
    if isinstance(result, ToolError):
        return result
    if isinstance(result, str):
        try:
            data = json.loads(result)
            if isinstance(data, dict) and "tool_name" in data:
                return ToolError(**data)
        except (json.JSONDecodeError, TypeError, ValueError):
            pass
    return None


def wrap_tool_with_retry(tool: Any, max_attempts: int = 3) -> Any:
    """
    Wrap a LangChain tool with tenacity retry logic.
    
    This wraps both sync (invoke) and async (ainvoke) methods with:
    - 3 retry attempts by default
    - Exponential backoff: 1s, 2s, 4s (max 10s)
    - Structured ToolError on final failure
    
    Args:
        tool: A LangChain BaseTool instance
        max_attempts: Maximum retry attempts before returning ToolError
        
    Returns:
        The same tool with wrapped invoke/ainvoke methods
    """
    tool_name = getattr(tool, 'name', 'unknown_tool')
    original_invoke = getattr(tool, 'invoke', None)
    original_ainvoke = getattr(tool, 'ainvoke', None)
    
    if original_invoke is None:
        logger.warning(f"Tool {tool_name} has no invoke method, skipping wrapper")
        return tool
    
    # Create retry decorator with logging
    # `reraise=False` so tenacity raises RetryError once the attempts are spent.
    # With reraise=True it re-raised the original exception instead, which made
    # the `except RetryError` branch below dead code: every exhausted tool fell
    # into the generic handler and was recorded as a single recoverable failure.
    retry_decorator = retry(
        stop=stop_after_attempt(max_attempts),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        before_sleep=before_sleep_log(logger, logging.WARNING),
        reraise=False,
    )
    
    # Wrap synchronous invoke
    @functools.wraps(original_invoke)
    def safe_invoke(*args, **kwargs) -> Any:
        @retry_decorator
        def invoke_with_retry():
            result = original_invoke(*args, **kwargs)
            reported = server_reported_failure(result)
            if reported is not None:
                raise MCPServerReportedFailure(reported)
            return result
        
        try:
            result = invoke_with_retry()
            return result
        except RetryError as e:
            last_exception = e.last_attempt.exception() if e.last_attempt else None
            attempts = _attempts_made(e, max_attempts)
            error = _exhausted(tool_name, last_exception, attempts)
            logger.error(f"Tool {tool_name} failed after {attempts} attempts: {error.error_message}")
            raise ToolExecutionError(error) from last_exception or e
        except Exception as e:
            error = ToolError(
                tool_name=tool_name,
                error_message=str(e),
                retry_count=1,
                is_recoverable=True,
                suggestion=f"Single failure in {tool_name}. Consider retrying manually."
            )
            logger.warning(f"Tool {tool_name} failed without retrying: {e}")
            raise ToolExecutionError(error) from e
    
    # Wrap asynchronous ainvoke if present
    if original_ainvoke is not None:
        @functools.wraps(original_ainvoke)
        async def safe_ainvoke(*args, **kwargs) -> Any:
            @retry_decorator
            async def ainvoke_with_retry():
                result = await original_ainvoke(*args, **kwargs)
                reported = server_reported_failure(result)
                if reported is not None:
                    raise MCPServerReportedFailure(reported)
                return result
            
            try:
                result = await ainvoke_with_retry()
                return result
            except RetryError as e:
                last_exception = e.last_attempt.exception() if e.last_attempt else None
                attempts = _attempts_made(e, max_attempts)
                error = _exhausted(tool_name, last_exception, attempts)
                logger.error(f"Tool {tool_name} failed after {attempts} attempts: {error.error_message}")
                raise ToolExecutionError(error) from last_exception or e
            except Exception as e:
                error = ToolError(
                    tool_name=tool_name,
                    error_message=str(e),
                    retry_count=1,
                    is_recoverable=True,
                    suggestion=f"Single failure in {tool_name}. Consider retrying manually."
                )
                logger.warning(f"Tool {tool_name} failed without retrying: {e}")
                raise ToolExecutionError(error) from e
        
        object.__setattr__(tool, "ainvoke", safe_ainvoke)
    
    object.__setattr__(tool, "invoke", safe_invoke)
    logger.debug(f"Wrapped tool {tool_name} with retry logic (max_attempts={max_attempts})")
    
    return tool



# Audit rows are a forensic record, not a data lake. `tool_args` was previously
# uncapped, so one `kubectl get -o json` argument blob could write megabytes per
# call into a table with four indexes on it.
AUDIT_ARGS_MAX_CHARS = int(os.getenv("AUDIT_ARGS_MAX_CHARS", "4000"))
AUDIT_RESULT_MAX_CHARS = int(os.getenv("AUDIT_RESULT_MAX_CHARS", "10000"))
AUDIT_ERROR_MAX_CHARS = int(os.getenv("AUDIT_ERROR_MAX_CHARS", "2000"))


def _audit_text(value: Any, limit: int) -> str:
    """Credential-free, length-bounded text for one audit column."""
    from .prompt_guard import redact_secrets

    text = redact_secrets(value)
    limit = max(int(limit), 64)
    if len(text) > limit:
        return text[:limit] + "... (truncated)"
    return text


def log_audit_entry(
    tool_name: str,
    status: str,
    args: Any,
    result: Any = None,
    error: str = None,
    audit_id: uuid.UUID = None
) -> uuid.UUID:
    """
    Log an audit entry to the database and also push to the live terminal.

    Synchronous: opens a session and commits. Async callers must reach it
    through `write_audit_entry` so the event loop is not blocked on the
    database round trip.
    """
    try:
        (
            incident_id,
            agent_name,
            organization_id,
            cluster_id,
            run_id,
        ) = get_audit_context()
        
        # Serialize args/result safely.
        #
        # Redact before truncating, never after: cutting a bearer token in half
        # leaves half a bearer token in the row. Tool arguments carry connection
        # strings and API keys, tool results carry whatever the log line held,
        # and error text routinely quotes the credential that just failed to
        # authenticate — all three land in Postgres and on the dashboard's live
        # terminal, so all three are redacted here at the single write point.
        args_str = _audit_text(args, AUDIT_ARGS_MAX_CHARS)
        result_str = _audit_text(result, AUDIT_RESULT_MAX_CHARS) if result else None
        error = _audit_text(error, AUDIT_ERROR_MAX_CHARS) if error else error


        # Push a clean message to the Redis live terminal for the Dashboard
        from .redis_state_store import get_state_store
        state_store = get_state_store()
        if incident_id:
            timestamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
            if status == "PENDING":
                msg = f"[{timestamp}] 🔧 EXECUTING: {tool_name} (args: {args_str[:100]}...)"
                state_store.append_log(str(incident_id), msg)
            elif status == "SUCCESS":
                msg = f"[{timestamp}] ✅ COMPLETED: {tool_name} returned success."
                state_store.append_log(str(incident_id), msg)
            elif status == "FAILURE":
                msg = f"[{timestamp}] ❌ FAILED: {tool_name} error: {error}"
                state_store.append_log(str(incident_id), msg)
            elif status == "REFUSED":
                # Not a failure — nothing was called. An operator needs to see
                # this one *more* than a failure, not less.
                msg = f"[{timestamp}] 🚫 REFUSED: {tool_name} — {error}"
                state_store.append_log(str(incident_id), msg)
            elif status == "CANCELLED":
                # The reader's alternative is the 🔧 EXECUTING line above,
                # still standing, hours after the call was abandoned.
                msg = f"[{timestamp}] ⏹️ CANCELLED: {tool_name} — {error}"
                state_store.append_log(str(incident_id), msg)

        # Write to PostgreSQL for the Audit Log card
        with SessionLocal() as session:
            if audit_id:
                # Update existing log
                log_entry = session.get(AgentAuditLog, audit_id)
                if log_entry:
                    log_entry.status = status
                    log_entry.result = result_str
                    log_entry.error_message = error
                    session.commit()
                return audit_id
            else:
                # Create new log
                new_id = uuid.uuid4()
                log_entry = AgentAuditLog(
                    id=new_id,
                    timestamp=datetime.now(timezone.utc),
                    organization_id=(
                        uuid.UUID(str(organization_id)) if organization_id else None
                    ),
                    cluster_id=(uuid.UUID(str(cluster_id)) if cluster_id else None),
                    incident_id=incident_id,
                    run_id=run_id,
                    agent_name=agent_name or "SRE Agent",
                    tool_name=tool_name,
                    tool_args=args_str,
                    status=status
                )
                session.add(log_entry)
                session.commit()
                return new_id
    except Exception as e:
        logger.error(f"Failed to write audit log: {e}")
        note_audit_write_failure(str(e))
        return audit_id


async def write_audit_entry(
    tool_name: str,
    status: str,
    args: Any,
    result: Any = None,
    error: str = None,
    audit_id: uuid.UUID = None,
) -> uuid.UUID:
    """Await the audit write without blocking the event loop on Postgres.

    Still awaited rather than fire-and-forget: the PENDING row has to exist
    before the tool runs, and the terminal row has to be written before the
    caller sees the result, or the flight recorder stops being one.

    The terminal update is shielded. Bug #38 was 18 rows stuck at PENDING
    because a cancelled sibling never wrote its terminal status; if this
    coroutine is cancelled mid-write the shield lets the thread finish, and the
    blocking fallback covers the case where the shield itself is torn down.
    Re-running a terminal write is safe — it is an UPDATE keyed by `audit_id`.
    """
    call = functools.partial(
        log_audit_entry,
        tool_name,
        status,
        args,
        result=result,
        error=error,
        audit_id=audit_id,
    )
    if audit_id is None:
        return await asyncio.to_thread(call)

    task = asyncio.ensure_future(asyncio.to_thread(call))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if task.cancelled():
            # The shield went down with the loop. Write it here or lose it.
            return call()
        if task.done():
            return task.result()
        # Still running in its worker thread and shielded from this
        # cancellation, so it will land. A second call would only duplicate it.
        return audit_id


def _audit_status_for(exc: BaseException) -> str:
    """"The tool broke", "we did not let it run" and "we abandoned it" are
    three different events.

    All three end in an exception here, and collapsing them into FAILURE
    would file an attempted unapproved write alongside a flaky Prometheus —
    and, worse, would still leave the abandoned call with no terminal row at
    all, because `CancelledError` is a `BaseException` and never reached the
    old `except Exception`. Live on 2026-09-15: 18 `agent_audit_logs` rows
    sat at PENDING forever, always in same-millisecond bursts, because one
    tool in a parallel batch raised and langgraph cancelled its siblings.
    """
    if isinstance(exc, policy_refusals()):
        return "REFUSED"
    if isinstance(exc, asyncio.CancelledError):
        return "CANCELLED"
    return "FAILURE"


def _audit_error_text(exc: BaseException) -> str:
    """`str(CancelledError())` is the empty string, and an audit row whose
    error column is blank says nothing about why the call ended."""
    text = str(exc)
    if text:
        return text
    if isinstance(exc, asyncio.CancelledError):
        return (
            "Cancelled before it returned — another tool in the same parallel "
            "batch raised, so langgraph tore down its siblings."
        )
    return type(exc).__name__


def wrap_tool_with_audit(tool: Any) -> Any:
    """
    Wrap a tool to log execution to AgentAuditLog.
    """
    tool_name = getattr(tool, 'name', 'unknown_tool')
    original_invoke = getattr(tool, 'invoke', None)
    original_ainvoke = getattr(tool, 'ainvoke', None)
    
    if original_invoke:
        @functools.wraps(original_invoke)
        def audit_invoke(*args, **kwargs) -> Any:
            input_data = args[0] if args else kwargs
            audit_id = log_audit_entry(tool_name, "PENDING", input_data)
            try:
                result = original_invoke(*args, **kwargs)
                log_audit_entry(tool_name, "SUCCESS", input_data, result=result, audit_id=audit_id)
                return result
            except BaseException as e:
                log_audit_entry(
                    tool_name,
                    _audit_status_for(e),
                    input_data,
                    error=_audit_error_text(e),
                    audit_id=audit_id,
                )
                raise
        # Use object.__setattr__ to bypass Pydantic immutability/validation
        object.__setattr__(tool, "invoke", audit_invoke)

    if original_ainvoke:
        @functools.wraps(original_ainvoke)
        async def audit_ainvoke(*args, **kwargs) -> Any:
            input_data = args[0] if args else kwargs
            audit_id = await write_audit_entry(tool_name, "PENDING", input_data)
            try:
                result = await original_ainvoke(*args, **kwargs)
                await write_audit_entry(
                    tool_name, "SUCCESS", input_data, result=result, audit_id=audit_id
                )
                return result
            except BaseException as e:
                # BaseException, not Exception: a sibling tool call cancelled
                # by langgraph raises CancelledError, which the narrower
                # clause let past without ever closing the PENDING row.
                await write_audit_entry(
                    tool_name,
                    _audit_status_for(e),
                    input_data,
                    error=_audit_error_text(e),
                    audit_id=audit_id,
                )
                raise
        object.__setattr__(tool, "ainvoke", audit_ainvoke)
        
    return tool



# Circuit Breaker State (In-Memory for now, could be Redis)
_CIRCUIT_BREAKER_STATE = {
    "failures": {},  # tool_name -> count
    "last_failure": {}, # tool_name -> timestamp
    "is_open": {}, # tool_name -> bool
}

CIRCUIT_BREAKER_THRESHOLD = int(os.getenv("CIRCUIT_BREAKER_THRESHOLD", "5"))
CIRCUIT_BREAKER_RECOVERY_TIME = int(os.getenv("CIRCUIT_BREAKER_RECOVERY_SECONDS", "60"))

def _breaker_key(tool_name: str) -> str:
    """The tool, as this cluster reaches it.

    Every tenant's tools share these names and this process, so a breaker keyed
    by name alone lets one cluster's dead API server or revoked token refuse
    the same tool to every other cluster.
    """
    cluster_id = get_audit_context()[3]
    return f"{cluster_id}:{tool_name}" if cluster_id else tool_name


def check_circuit_breaker(tool_name: str) -> None:
    """Check if circuit breaker is open for tool."""
    tool_name = _breaker_key(tool_name)
    if _CIRCUIT_BREAKER_STATE["is_open"].get(tool_name, False):
        last_fail = _CIRCUIT_BREAKER_STATE["last_failure"].get(tool_name)
        if last_fail:
            elapsed = (datetime.now(timezone.utc) - last_fail).total_seconds()
            if elapsed < CIRCUIT_BREAKER_RECOVERY_TIME:
                raise Exception(f"Circuit Breaker OPEN for {tool_name} (Cooling down for {int(CIRCUIT_BREAKER_RECOVERY_TIME - elapsed)}s)")
            else:
                # Half-open: Allow one triel
                logger.info(f"Circuit Breaker HALF-OPEN for {tool_name}")
                return
    return

def record_success(tool_name: str) -> None:
    """Reset failures on success."""
    tool_name = _breaker_key(tool_name)
    if _CIRCUIT_BREAKER_STATE["failures"].get(tool_name, 0) > 0:
        logger.info(f"Circuit Breaker CLOSED for {tool_name} (Service recovered)")
        _CIRCUIT_BREAKER_STATE["failures"][tool_name] = 0
        _CIRCUIT_BREAKER_STATE["is_open"][tool_name] = False

def record_failure(tool_name: str) -> None:
    """Record failure and potentially open circuit."""
    tool_name = _breaker_key(tool_name)
    current = _CIRCUIT_BREAKER_STATE["failures"].get(tool_name, 0) + 1
    _CIRCUIT_BREAKER_STATE["failures"][tool_name] = current
    _CIRCUIT_BREAKER_STATE["last_failure"][tool_name] = datetime.now(timezone.utc)
    
    if current >= CIRCUIT_BREAKER_THRESHOLD:
        if not _CIRCUIT_BREAKER_STATE["is_open"].get(tool_name, False):
            logger.warning(f"Circuit Breaker TRIPPED for {tool_name} after {current} failures")
        _CIRCUIT_BREAKER_STATE["is_open"][tool_name] = True


def wrap_tool_with_circuit_breaker(tool: Any) -> Any:
    """
    Wrap a tool with Circuit Breaker pattern.
    """
    tool_name = getattr(tool, 'name', 'unknown_tool')
    original_invoke = getattr(tool, 'invoke', None)
    original_ainvoke = getattr(tool, 'ainvoke', None)

    if original_invoke:
        @functools.wraps(original_invoke)
        def cb_invoke(*args, **kwargs) -> Any:
            check_circuit_breaker(tool_name)
            try:
                result = original_invoke(*args, **kwargs)
                record_success(tool_name)
                return result
            except Exception as e:
                record_failure(tool_name)
                raise e
        object.__setattr__(tool, "invoke", cb_invoke)

    if original_ainvoke:
        @functools.wraps(original_ainvoke)
        async def cb_ainvoke(*args, **kwargs) -> Any:
            check_circuit_breaker(tool_name)
            try:
                result = await original_ainvoke(*args, **kwargs)
                record_success(tool_name)
                return result
            except Exception as e:
                record_failure(tool_name)
                raise e
        object.__setattr__(tool, "ainvoke", cb_ainvoke)
        
    return tool


def _split_tool_call(payload: Any) -> tuple[Optional[Mapping[str, Any]], Any]:
    """Separate a LangChain ToolCall envelope from the arguments inside it.

    LangGraph's ToolNode invokes a tool with the whole ToolCall —
    ``{"name", "args", "id", "type"}`` — not with the arguments the model
    produced. Enforcing scope on that envelope reads keys that live one level
    down: every selector looks absent, so gated reads are refused whatever the
    model sent, and an injected tenant namespace lands on the envelope instead
    of on the query. Returns ``(envelope, arguments)``, with ``envelope`` None
    when the payload is already the arguments mapping.
    """
    if not isinstance(payload, Mapping):
        return None, payload
    inner = payload.get("args")
    if not isinstance(inner, Mapping):
        return None, payload
    if payload.get("type") == "tool_call":
        return payload, inner
    # Callers that omit "type" are accepted only on an exact ToolCall shape,
    # so a tool that genuinely takes an "args" parameter is left alone.
    if "name" in payload and set(payload) <= {"name", "args", "id", "type"}:
        return payload, inner
    return None, payload


def require_scoped_time_arguments(tool: Any) -> Any:
    """Mark the time arguments the investigation scope refuses to go without
    as required in the JSON schema the model is given.

    MCP servers declare them optional (Prometheus and GitHub default them), so
    the model sometimes left them out and only learned otherwise from a
    refusal, which costs a turn. Only arguments the schema already declares
    are marked, and the schema is copied, never edited in place: the same dict
    may back the MCP session's own tool listing.
    """
    from .namespace_scope import SCOPED_TIME_ARGUMENTS

    wanted = SCOPED_TIME_ARGUMENTS.get(getattr(tool, "name", ""), ())
    schema = getattr(tool, "args_schema", None)
    if not wanted or not isinstance(schema, Mapping):
        return tool
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return tool
    required = list(schema.get("required") or [])
    missing = [arg for arg in wanted if arg in properties and arg not in required]
    if missing:
        object.__setattr__(
            tool, "args_schema", {**schema, "required": required + missing}
        )
    return tool


def wrap_tool_with_namespace_scope(tool: Any, context: Any) -> Any:
    """Enforce the execution context on namespaced MCP tool inputs."""
    from .namespace_scope import enforce_tool_arguments

    require_scoped_time_arguments(tool)
    tool_name = getattr(tool, "name", "unknown_tool")
    original_invoke = getattr(tool, "invoke", None)
    original_ainvoke = getattr(tool, "ainvoke", None)

    def enforce(payload: Any) -> Any:
        envelope, arguments = _split_tool_call(payload)
        enforced = enforce_tool_arguments(tool_name, arguments, context)
        if envelope is None:
            return enforced
        scoped = dict(envelope)
        scoped["args"] = enforced
        return scoped

    def scoped_call(call_args, call_kwargs):
        args = list(call_args)
        kwargs = dict(call_kwargs)
        if args:
            args[0] = enforce(args[0])
        elif "input" in kwargs:
            kwargs["input"] = enforce(kwargs["input"])
        elif "tool_input" in kwargs:
            kwargs["tool_input"] = enforce(kwargs["tool_input"])
        else:
            args.append(enforce_tool_arguments(tool_name, {}, context))
        return tuple(args), kwargs

    if original_invoke is not None:
        @functools.wraps(original_invoke)
        def scoped_invoke(*args, **kwargs):
            scoped_args, scoped_kwargs = scoped_call(args, kwargs)
            return original_invoke(*scoped_args, **scoped_kwargs)

        object.__setattr__(tool, "invoke", scoped_invoke)

    if original_ainvoke is not None:
        @functools.wraps(original_ainvoke)
        async def scoped_ainvoke(*args, **kwargs):
            scoped_args, scoped_kwargs = scoped_call(args, kwargs)
            return await original_ainvoke(*scoped_args, **scoped_kwargs)

        object.__setattr__(tool, "ainvoke", scoped_ainvoke)

    return tool


def wrap_all_tools_with_retry(
    tools: list,
    max_attempts: int = 3,
    *,
    execution_context: Any = None,
) -> list:
    """
    Wrap all tools in a list with, innermost first:
    1. Retry Logic
    2. Circuit Breaker
    3. Namespace Scope (when an execution context is supplied)
    4. Write Guard — refuses tools only approved remediation may call
    5. Audit Logic (Outer)

    Args:
        tools: List of LangChain BaseTool instances
        max_attempts: Maximum retry attempts per tool call
        
    Returns:
        List of wrapped tools
    """
    wrapped_tools = []
    for tool in tools:
        # 1. Add Retry Logic (Inner - retries temporary failures)
        retry_tool = wrap_tool_with_retry(tool, max_attempts)
        
        # 2. Add Circuit Breaker (Middle - stops calls if retries keep failing)
        cb_tool = wrap_tool_with_circuit_breaker(retry_tool)
        
        scoped_tool = cb_tool
        if execution_context is not None:
            scoped_tool = wrap_tool_with_namespace_scope(cb_tool, execution_context)

        # 3. Refuse remediation-only tools outright. These tools are reachable
        # only through the approved executor path; a specialist holding one is
        # a configuration mistake, and calling it would bypass the human.
        guarded_tool = wrap_tool_with_write_guard(scoped_tool)

        # Audit remains outermost so rejected scope attempts and refused
        # writes are both recorded.
        audit_tool = wrap_tool_with_audit(guarded_tool)
        
        wrapped_tools.append(audit_tool)
    
    logger.info(
        "Wrapped %s tools with Retry + CircuitBreaker + Namespace + WriteGuard + Audit",
        len(wrapped_tools),
    )
    return wrapped_tools
