"""Middleware for the specialist tool loop (``langchain.agents.create_agent``).

Two behaviours the loop needs and the framework does not provide by default:

* :class:`ContextBudgetMiddleware` fits the transcript to the input budget
  before every model call. It rewrites the model *request* only: graph state
  keeps the full transcript, which ``tool_failures`` detection and the stored
  evidence artifact read.
* :class:`ToolErrorMiddleware` returns a tool's expected failure to the model
  as ``ToolMessage(status="error")``. The ``ToolNode`` that ``create_agent``
  builds absorbs only bad-argument errors and re-raises everything else,
  which turns a dead MCP server into a dead investigation.

Neither adds a graph node: a tool round stays two LangGraph steps (model,
tools), which is what ``agent_nodes._REACT_STEPS_PER_TURN`` budgets for.
"""

from __future__ import annotations

from typing import Any, Awaitable, Callable, List

from langchain.agents.middleware import AgentMiddleware, ModelRequest
from langchain_core.messages import ToolMessage

from .mcp_tool_wrapper import handle_tool_execution_error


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
        )

    def wrap_tool_call(self, request: Any, handler: Callable[..., Any]) -> Any:
        try:
            return handler(request)
        except Exception as exc:
            return self._error_result(request, exc)

    async def awrap_tool_call(
        self, request: Any, handler: Callable[..., Awaitable[Any]]
    ) -> Any:
        try:
            return await handler(request)
        except Exception as exc:
            return self._error_result(request, exc)
