"""Middleware for the specialist tool loop (``langchain.agents.create_agent``).

Three behaviours the loop needs and the framework does not provide by default:

* :class:`ContextBudgetMiddleware` fits the transcript to the input budget
  before every model call. It rewrites the model *request* only: graph state
  keeps the full transcript, which ``tool_failures`` detection and the stored
  evidence artifact read.
* :class:`ToolErrorMiddleware` returns a tool's expected failure to the model
  as ``ToolMessage(status="error")``. The ``ToolNode`` that ``create_agent``
  builds absorbs only bad-argument errors and re-raises everything else,
  which turns a dead MCP server into a dead investigation.
* :class:`FinalTurnMiddleware` tells the model when it is on its last budgeted
  turn, so the turn is spent on the report and not on a call that never runs.

None of them adds a graph node: a tool round stays two LangGraph steps (model,
tools), which is what ``agent_nodes._REACT_STEPS_PER_TURN`` budgets for.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Iterator, List, Optional

from langchain.agents.middleware import AgentMiddleware, ModelRequest
from langchain_core.messages import HumanMessage, ToolMessage

from .agent_state import CALL_NOT_RUN
from .mcp_tool_wrapper import handle_tool_execution_error, policy_refusals

FINAL_TURN_NOTICE = (
    "This is your last model turn. A tool call made now will not be executed. "
    "Write your finding from the results above: for each thing you measured "
    "give the exact value, its time and the query that returned it, then name "
    "what you did not get to check."
)

# Whether the lane running in this context has one model turn left. One agent
# graph serves every incident, so the answer belongs to the call and not to
# the middleware instance.
_on_final_turn: ContextVar[Optional[Callable[[], bool]]] = ContextVar(
    "specialist_on_final_turn", default=None
)


@contextmanager
def final_turn_signal(on_final_turn: Callable[[], bool]) -> Iterator[None]:
    """Let this lane's model calls learn that the turn budget is down to one."""
    token = _on_final_turn.set(on_final_turn)
    try:
        yield
    finally:
        _on_final_turn.reset(token)


class ContextBudgetMiddleware(AgentMiddleware):
    """Show the model a budgeted transcript; leave the graph's alone.

    ``fit`` is ``context_compaction.make_model_input_fitter(...)``: it trims
    the history to the input ceiling and then runs any last pass (the
    Anthropic conversation breakpoint), so a marker never lands on a message
    that trimming removes.
    """

    def __init__(self, fit: Callable[[List[Any]], List[Any]]) -> None:
        super().__init__()
        self._fit = fit

    def _fitted(self, request: ModelRequest) -> ModelRequest:
        return request.override(messages=self._fit(list(request.messages)))

    def wrap_model_call(self, request: ModelRequest, handler: Callable[..., Any]) -> Any:
        return handler(self._fitted(request))

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[..., Awaitable[Any]]
    ) -> Any:
        return await handler(self._fitted(request))


class FinalTurnMiddleware(AgentMiddleware):
    """Ask for the report while there is still a turn to write it in.

    The turn limit stops a lane that requests one more tool round. The model
    never knew the limit, so it spent its last turn on a call that was dropped
    and the lane ended with its measurements unreported. Listed after
    :class:`ContextBudgetMiddleware`, so the notice follows the cached prefix
    and changes nothing in it. Tools stay bound for the same reason.
    """

    @staticmethod
    def _noticed(request: ModelRequest) -> ModelRequest:
        on_final_turn = _on_final_turn.get()
        if on_final_turn is None or not on_final_turn():
            return request
        return request.override(
            messages=[*request.messages, HumanMessage(content=FINAL_TURN_NOTICE)]
        )

    def wrap_model_call(self, request: ModelRequest, handler: Callable[..., Any]) -> Any:
        return handler(self._noticed(request))

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[..., Awaitable[Any]]
    ) -> Any:
        return await handler(self._noticed(request))


class ToolErrorMiddleware(AgentMiddleware):
    """Turn the failures ``handle_tool_execution_error`` absorbs into an error
    result for the model, per call.

    Per call matters: a tool batch runs in parallel, and an exception that
    leaves the tool node cancels the sibling calls beside it. Anything the
    handler does not absorb -- a genuine bug -- still raises.
    """

    @staticmethod
    def _error_result(request: Any, exc: Exception) -> ToolMessage:
        call = request.tool_call
        return ToolMessage(
            content=handle_tool_execution_error(exc),
            name=call["name"],
            tool_call_id=call["id"],
            status="error",
            additional_kwargs=(
                {CALL_NOT_RUN: True} if isinstance(exc, policy_refusals()) else {}
            ),
        )

    @staticmethod
    def _marked(result: Any) -> Any:
        """An error the tool node returned itself is a bad-argument error."""
        if isinstance(result, ToolMessage) and result.status == "error":
            result.additional_kwargs[CALL_NOT_RUN] = True
        return result

    def wrap_tool_call(self, request: Any, handler: Callable[..., Any]) -> Any:
        try:
            return self._marked(handler(request))
        except Exception as exc:
            return self._error_result(request, exc)

    async def awrap_tool_call(
        self, request: Any, handler: Callable[..., Awaitable[Any]]
    ) -> Any:
        try:
            return self._marked(await handler(request))
        except Exception as exc:
            return self._error_result(request, exc)
