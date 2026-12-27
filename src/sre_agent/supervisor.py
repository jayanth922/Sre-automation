#!/usr/bin/env python3

import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field, field_validator

from .ablation import current_ablation
from .agent_state import AgentState
from .constants import SREConstants
from .incident_timeline import (
    build_supervisor_decision_content,
    build_supervisor_direct_answer_content,
    build_supervisor_plan_content,
    build_supervisor_revised_plan_content,
    build_supervisor_summary_content,
    emit_timeline_event,
    filter_visible_specialists,
    load_incident_chat_context,
    merge_follow_up_findings,
    load_pending_human_events,
    infer_visible_specialist_queue,
    mark_human_event_handled,
    visible_specialist_label,
)
from .llm_utils import create_llm_with_error_handling
from .narrative import (
    EVIDENCE_LANES,
    join_names,
    narrate_chat_greeting,
    narrate_followup_answer,
    narrate_supervisor_handoff,
    narrate_supervisor_plan,
    narrate_supervisor_summary,
    next_specialists,
)
from .output_formatter import create_formatter
from .prompt_guard import UNTRUSTED_EVIDENCE_POLICY, wrap_untrusted
from .prompt_loader import prompt_loader


def _get_user_from_env() -> str:
    """Get user_id from environment variable.

    Returns:
        user_id from USER_ID environment variable or default
    """
    user_id = os.getenv("USER_ID")
    if user_id:
        logger.info(f"Using user_id from environment: {user_id}")
        return user_id
    else:
        # Fallback to default user_id
        default_user_id = SREConstants.agents.default_user_id
        logger.warning(
            f"USER_ID not set in environment, using default: {default_user_id}"
        )
        return default_user_id


def _get_session_from_env(mode: str) -> str:
    """Get session_id from environment variable or generate one.

    Args:
        mode: "interactive" or "prompt" for auto-generation prefix

    Returns:
        session_id from SESSION_ID environment variable or auto-generated
    """
    session_id = os.getenv("SESSION_ID")
    if session_id:
        logger.info(f"Using session_id from environment: {session_id}")
        return session_id
    else:
        # Auto-generate session_id
        auto_session_id = f"{mode}-{datetime.now().strftime('%Y%m%d%H%M%S')}"
        logger.info(
            f"SESSION_ID not set in environment, auto-generated: {auto_session_id}"
        )
        return auto_session_id


# Configure logging with basicConfig
logging.basicConfig(
    level=logging.INFO,  # Set the log level to INFO
    # Define log message format
    format="%(asctime)s,p%(process)s,{%(filename)s:%(lineno)d},%(levelname)s,%(message)s",
)

# Enable HTTP and MCP protocol logs for debugging
# Comment out the following lines to suppress these logs if needed
# mcp_loggers = ["streamable_http", "mcp.client.streamable_http", "httpx", "httpcore"]
#
# for logger_name in mcp_loggers:
#     mcp_logger = logging.getLogger(logger_name)
#     mcp_logger.setLevel(logging.WARNING)

logger = logging.getLogger(__name__)


def _json_serializer(obj):
    """JSON serializer for objects not serializable by default json code."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Object of type {obj.__class__.__name__} is not JSON serializable")


def _placeable_on_the_clock(observed_at: Any) -> bool:
    """Can this stamp be placed in a chronology: a timezone-aware instant, or
    an ISO 8601 interval whose start is one.

    The same reading ``benchmarks.structured_grading._parse_timestamp`` makes.
    A naive stamp names a wall-clock time in an unknown zone, so it says no
    more about *when* than a missing one does, and it is kept out of the
    chronology the same way. On 2026-12-19 one log line stamped
    "2026-12-19T04:06:40" cost temporal_reasoning its grade over six correctly
    stamped observations, because the grader gives up on the first entry it
    cannot place. The evidence itself is kept, stamp and all.
    """
    text = str(observed_at or "").strip()
    if "/" in text:
        text = text.split("/", 1)[0].strip()
    if not text:
        return False
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _observed_at_sort_key(observed_at: Any) -> tuple:
    """Order a derived chronology by real time.

    ``benchmark_evaluation.timeline`` is graded as a chronology, but it is
    derived from ``ReflectorAnalysis.evidence``, which the model returns in
    whatever order it argued its case. On 2026-09-22 that cost
    temporal_reasoning a FAIL ("reported evidence timeline is not
    chronological") on evidence that was itself correct and correctly
    stamped. Sorting a derived chronology is deterministic work and belongs
    here, not in the prompt.

    A stamp that will not parse sorts last, keeping the model's order among
    its peers, rather than being dropped or interleaved on string compare.
    """
    text = str(observed_at or "").strip()
    # An ISO 8601 interval ("<start>/<end>") stamps evidence measured over a
    # window. Order it by its start, the same instant the grader anchors on:
    # if the two disagree the emitted chronology is out of order by
    # construction and the criterion FAILs on correct evidence.
    if "/" in text:
        text = text.split("/", 1)[0].strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return (1, 0.0, text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return (0, parsed.timestamp(), text)


class InvestigationPlan(BaseModel):
    """Investigation plan created by supervisor."""

    steps: List[str] = Field(
        default_factory=list,
        description="List of 3-5 investigation steps to be executed",
    )

    @field_validator("steps", mode="before")
    @classmethod
    def validate_steps(cls, v):
        """Convert string steps to list if needed."""
        if isinstance(v, str):
            # Split by numbered lines and clean up
            import re

            lines = v.strip().split("\n")
            steps = []
            for line in lines:
                line = line.strip()
                if line:
                    # Remove numbering like "1.", "2.", etc.
                    clean_line = re.sub(r"^\d+\.\s*", "", line)
                    if clean_line:
                        steps.append(clean_line)
            return steps
        return v

    agents_sequence: List[str] = Field(
        description="Sequence of agents to invoke (metrics_agent, logs_agent, github_agent, runbooks_agent)"
    )
    complexity: Literal["simple", "complex"] = Field(
        description="Whether this plan is simple (auto-execute) or complex (needs approval)"
    )
    auto_execute: bool = Field(
        description="Whether to execute automatically or ask for user approval"
    )
    reasoning: str = Field(
        description="Brief explanation of the investigation approach"
    )


class RouteDecision(BaseModel):
    """Decision made by supervisor for routing."""

    next: Literal[
        "logs_agent", "metrics_agent", "github_agent", "runbooks_agent", "FINISH"
    ] = Field(description="The next agent to route to, or FINISH if done")
    reasoning: str = Field(
        description="Brief explanation of why this routing decision was made"
    )


def _read_supervisor_prompt() -> str:
    """Read supervisor system prompt from file."""
    try:
        prompt_path = (
            Path(__file__).parent
            / "config"
            / "prompts"
            / "supervisor_multi_agent_prompt.txt"
        )
        if prompt_path.exists():
            return prompt_path.read_text().strip()
    except Exception as e:
        logger.warning(f"Could not read supervisor prompt file: {e}")

    # Fallback to supervisor fallback prompt file
    try:
        fallback_path = (
            Path(__file__).parent
            / "config"
            / "prompts"
            / "supervisor_fallback_prompt.txt"
        )
        if fallback_path.exists():
            return fallback_path.read_text().strip()
    except Exception as e:
        logger.warning(f"Could not read supervisor fallback prompt file: {e}")

    # Final hardcoded fallback if files not found
    return (
        "You are the Supervisor Agent orchestrating a team of specialized SRE agents."
    )


def _read_planning_prompt() -> str:
    """Read planning prompt from file."""
    try:
        prompt_path = (
            Path(__file__).parent
            / "config"
            / "prompts"
            / "supervisor_planning_prompt.txt"
        )
        if prompt_path.exists():
            return prompt_path.read_text().strip()
    except Exception as e:
        logger.warning(f"Could not read planning prompt file: {e}")

    # Fallback planning prompt
    return """Create a simple, focused investigation plan with 2-3 steps maximum.
Create the plan in JSON format with these fields:
- steps: List of 3-5 investigation steps
- agents_sequence: List of agents to invoke (metrics_agent, logs_agent, github_agent, runbooks_agent)
- complexity: "simple" or "complex"
- auto_execute: true or false
- reasoning: Brief explanation of the investigation approach"""


def _active_visible_specialist_queue(state: AgentState) -> List[str]:
    metadata = state.get("metadata", {})
    explicit_queue = metadata.get("specialist_queue")
    if isinstance(explicit_queue, list) and explicit_queue:
        return filter_visible_specialists(explicit_queue)

    plan = metadata.get("investigation_plan") or {}
    planned_agents = plan.get("agents_sequence", []) if isinstance(plan, dict) else []
    current_query = state.get("current_query", "")
    return infer_visible_specialist_queue(current_query, planned_agents)


def _team_node(team: List[str]) -> str:
    """The graph node that runs ``team``: its own for one, the group's for more."""
    if not team:
        return "FINISH"
    return team[0] if len(team) == 1 else "evidence_team"


def _team_label(team: List[str]) -> str:
    return join_names([visible_specialist_label(name) for name in team])


def _assistant_mode_enabled(state: AgentState) -> bool:
    metadata = state.get("metadata", {})
    return bool(metadata.get("conversation_mode") == "assistant" or metadata.get("post_investigation_follow_up"))


def _is_casual_follow_up(question: str) -> bool:
    """A casual greeting / acknowledgement — not an actual question."""
    normalized = " ".join(question.lower().split())
    if not normalized:
        return True
    if normalized in {"hi", "hello", "hey", "yo", "thanks", "thank you", "ok", "okay", "cool", "got it", "k"}:
        return True
    return False


def _question_demands_fresh_specialist_run(question: str) -> bool:
    """Heuristic: should a follow-up trigger a new specialist run?

    We only re-engage a specialist when the user explicitly asks for fresh data
    (e.g. "re-check metrics now", "search logs again"). Generic follow-ups like
    "what's the next step" or "give me instructions" should be answered from
    the existing investigation context rather than re-routed to a context-less
    specialist call.
    """
    normalized = " ".join((question or "").lower().split())
    if not normalized:
        return False
    fresh_markers = (
        "re-check",
        "recheck",
        "re check",
        "run again",
        "search logs again",
        "query metrics",
        "fetch fresh",
        "pull fresh",
        "look again",
        "check now",
        "right now",
        "latest",
        "recent",
        "recently",
    )
    return any(marker in normalized for marker in fresh_markers)


def _classify_human_interrupt(message: str, current_queue: List[str]) -> Dict[str, Any]:
    normalized = " ".join(message.lower().split())
    reroute_markers = ("change", "modify", "instead", "focus", "prioritize", "pause", "stop", "skip")

    if any(marker in normalized for marker in reroute_markers):
        revised_queue = list(current_queue)
        preferred_agents: List[str] = []
        if any(marker in normalized for marker in ("logs", "log")):
            preferred_agents.append("logs_agent")
        if any(marker in normalized for marker in ("metric", "metrics", "prometheus")):
            preferred_agents.append("metrics_agent")
        if "github" in normalized or "code" in normalized:
            preferred_agents.append("github_agent")
        if "runbook" in normalized or "runbooks" in normalized or "doc" in normalized:
            preferred_agents.append("runbooks_agent")

        for agent_name in preferred_agents:
            if agent_name in revised_queue:
                revised_queue.remove(agent_name)
            revised_queue.insert(0, agent_name)

        return {
            "mode": "revised_plan",
            "revised_queue": filter_visible_specialists(revised_queue),
            "reason": "Human checkpoint asked for a reprioritized investigation path.",
        }

    return {
        "mode": "direct_answer",
        "basis": "Human checkpoint review can proceed without altering the specialist queue.",
    }


class SupervisorAgent:
    """Supervisor agent that orchestrates other agents."""

    def __init__(
        self,
        llm_provider: str = "anthropic",
        tools: Optional[List[Any]] = None,
        llm_router_enabled: Optional[bool] = None,
        **llm_kwargs,
    ):
        self.llm_provider = llm_provider
        self.llm_router_enabled = llm_router_enabled
        # The cluster's own chosen model (from ExecutionContext.llm_kwargs()),
        # used as the anchor for relative tier escalation in create_investigation_plan.
        self.llm_model = llm_kwargs.get("model_id")
        self.llm = self._create_llm(**llm_kwargs)
        self.system_prompt = _read_supervisor_prompt()
        self.formatter = create_formatter(
            llm_provider=llm_provider, llm_router_enabled=llm_router_enabled
        )
        # Live tool objects — kept off checkpointed graph state (never
        # serializable), so nodes that need to invoke a tool directly (e.g.
        # store_incident_memory here, search_runbooks in the planner) close
        # over them at graph-build time instead.
        self.tools = tools or []

        # Memory system removed
        self.memory_client = None
        self.memory_hooks = None
        self.conversation_manager = None
        self.memory_tools = []
        self.planning_agent = None
        logger.info("Memory system disabled")

    def _create_llm(self, **kwargs):
        """Create the supervisor's working LLM.

        Routed to the fast tier: the supervisor's persistent LLM is used mostly
        for routing decisions and conversational narration/handoffs. High-stakes
        structured planning uses a strong-tier LLM (see create_investigation_plan).
        """
        from .model_router import TaskType, route_llm
        return route_llm(
            TaskType.NARRATION,
            provider=self.llm_provider,
            use_fallback=False,
            router_enabled=self.llm_router_enabled,
            **kwargs,
        )

    async def _retrieve_memory_context(
        self, query_text: str, state: Optional[AgentState] = None
    ) -> str:
        """Look up similar past investigations in Qdrant and return a formatted block.

        Returns an empty string if memory is unavailable, no results pass the
        similarity threshold, or any failure occurs. Errors are intentionally
        swallowed so a transient memory issue never blocks an investigation.
        """
        from .trace_evidence import record_span_from_state

        if not query_text or not query_text.strip():
            record_span_from_state(
                state,
                span_kind="retrieval",
                name="incident memory retrieval",
                status="not_applicable",
                attributes={"sentinel.retrieval.outcome": "empty_query"},
            )
            return ""
        try:
            from .memory_store import get_memory_store

            memory = get_memory_store()
            if not memory.is_available():
                record_span_from_state(
                    state,
                    span_kind="retrieval",
                    name="incident memory retrieval",
                    status="not_applicable",
                    attributes={"sentinel.retrieval.outcome": "unavailable"},
                )
                return ""

            state_metadata = (state or {}).get("metadata", {}) or {}
            similar = await asyncio.to_thread(
                memory.search_similar_incidents,
                query_text,
                5,    # limit
                0.6,  # score_threshold
                organization_id=state_metadata.get("organization_id"),
                cluster_id=state_metadata.get("cluster_id"),
            )
            if not similar:
                logger.info("Memory: no similar past incidents found above threshold")
                record_span_from_state(
                    state,
                    span_kind="retrieval",
                    name="incident memory retrieval",
                    attributes={
                        "sentinel.retrieval.outcome": "no_matches",
                        "sentinel.retrieval.document_count": 0,
                    },
                    payload=query_text,
                )
                return ""

            logger.info(
                f"Memory: injecting {len(similar)} past incident(s) into planner context"
            )
            record_span_from_state(
                state,
                span_kind="retrieval",
                name="incident memory retrieval",
                attributes={
                    "sentinel.retrieval.outcome": "matches",
                    "sentinel.retrieval.document_count": len(similar),
                },
                payload=query_text,
            )
            return memory.format_similar_incidents_for_prompt(similar)
        except Exception as e:
            logger.warning(f"Memory retrieval failed (non-fatal): {e}")
            record_span_from_state(
                state,
                span_kind="retrieval",
                name="incident memory retrieval",
                status="error",
                attributes={
                    "sentinel.retrieval.outcome": "error",
                    "sentinel.error.type": type(e).__name__,
                },
            )
            return ""

    async def create_investigation_plan(self, state: AgentState) -> InvestigationPlan:
        """Create an investigation plan for the user's query."""
        current_query = state.get("current_query", "No query provided")
        user_id = state.get("user_id", SREConstants.agents.default_user_id)
        session_id = state.get("session_id")

        # Retrieve similar past investigations from Qdrant and inject them into
        # the planner's system prompt as read-only context. This is intentionally
        # done in Python (not as a tool the LLM has to call) so the function-
        # calling structured output path (used to produce InvestigationPlan)
        # cannot be derailed by extra tool invocations.
        memory_context = await self._retrieve_memory_context(current_query, state)

        planning_instructions = _read_planning_prompt()
        # Replace placeholders manually to avoid issues with JSON braces in the prompt
        formatted_planning_instructions = planning_instructions.replace(
            "{user_id}", user_id
        )
        if session_id:
            formatted_planning_instructions = formatted_planning_instructions.replace(
                "{session_id}", session_id
            )

        memory_block = (
            "\n<past_investigations>\n"
            f"{wrap_untrusted('retrieved_incident_memory', memory_context)}\n"
            "</past_investigations>\n"
            if memory_context
            else ""
        )

        # Inject the alert payload (labels + annotations + key hints) so the
        # planner's specialist selection is driven by the actual alert,
        # not just the alert name string. This is what makes the planner
        # broaden into github_agent / runbooks_agent when the alert hints
        # indicate a deploy or a known reason / error_type.
        alert_block = ""
        try:
            from .narrative import _format_alert_block, _format_label_hint_block
            alert_ctx = state.get("alert_context")
            if alert_ctx:
                alert_text = _format_alert_block(alert_ctx)
                hints_text = _format_label_hint_block(alert_ctx)
                alert_block = (
                    "\n<alert_payload>\n"
                    f"{alert_text}\n"
                    f"{wrap_untrusted('alert_label_hints', hints_text or '(none)')}\n"
                    "</alert_payload>\n"
                )
        except Exception as alert_err:
            logger.debug(f"Could not format alert block for planner: {alert_err}")

        # The supervisor persona and evidence policy, then the per-incident
        # memory, alert, query and instructions. No cache breakpoint: the plan
        # is made once per incident, so a write would never be read (see
        # `model_router.cached_system_message`).
        static_prefix = f"{self.system_prompt}\n{UNTRUSTED_EVIDENCE_POLICY}"
        dynamic_suffix = f"""
{memory_block}{alert_block}
User's query: {current_query}

{formatted_planning_instructions}"""
        planning_prompt = static_prefix + dynamic_suffix

        # Use tool/function-calling for structured output. This is the most reliable
        # method across providers (notably Ollama's reasoning models like gpt-oss,
        # which ignore prompt-based json/json_schema modes and emit prose, but do
        # follow tool-call schemas). Tool-capable Llama/Qwen/Groq/NVIDIA models
        # support this path as well.
        # Structured investigation planning is high-stakes → strong tier.
        from .investigation_limits import investigation_limits
        from .model_router import TaskType, route_llm

        planning_llm = route_llm(
            TaskType.PLANNING,
            provider=self.llm_provider,
            use_fallback=False,
            router_enabled=self.llm_router_enabled,
            anchor_model=self.llm_model,
            max_tokens=investigation_limits().planning_max_output_tokens,
        )
        structured_llm = planning_llm.with_structured_output(
            InvestigationPlan, method="function_calling"
        )

        planning_system_message = SystemMessage(content=planning_prompt)

        plan = await structured_llm.ainvoke(
            [
                planning_system_message,
                HumanMessage(content=current_query),
            ]
        )

        # Some Ollama reasoning models (e.g. gpt-oss) occasionally respond with
        # prose instead of invoking the InvestigationPlan tool. In that case
        # `with_structured_output(method="function_calling")` returns None.
        # Retry once with an explicit instruction, then fall back to a generic
        # plan so the investigation can still proceed.
        if plan is None:
            logger.warning(
                "Supervisor LLM returned no InvestigationPlan tool call; retrying."
            )
            plan = await structured_llm.ainvoke(
                [
                    planning_system_message,
                    HumanMessage(content=current_query),
                    HumanMessage(
                        content=(
                            "Respond ONLY by calling the InvestigationPlan tool "
                            "with all required fields populated. Do not return prose."
                        )
                    ),
                ]
            )

        if plan is None:
            logger.warning(
                "Supervisor LLM still did not produce a plan after retry; "
                "falling back to a default metrics->logs->runbooks sequence."
            )
            plan = InvestigationPlan(
                steps=[],
                agents_sequence=["metrics_agent", "logs_agent", "runbooks_agent"],
                complexity="simple",
                auto_execute=True,
                reasoning=(
                    "Default plan: the model did not return a structured "
                    "InvestigationPlan; using a generic SRE triage sequence."
                ),
            )

        logger.info(
            f"Created investigation plan: {len(plan.steps)} steps, complexity: {plan.complexity}"
        )

        return plan

    def _format_plan_markdown(self, plan: InvestigationPlan) -> str:
        """Format investigation plan as properly formatted markdown."""
        step_text_by_agent = {
            "metrics_agent": "Check the metrics around the alert window and confirm the scope of the impact.",
            "logs_agent": "Review logs for matching error patterns, timeouts, or repeated failures.",
            "github_agent": "Correlate the incident with recent deployments, commits, or pull requests.",
            "runbooks_agent": "Check the safest runbook path and confirm the next operational step.",
        }

        plan_text = "## Investigation Plan\n\n"
        plan_text += "**Objective:** Investigate the incident with the selected specialists.\n"

        if plan.agents_sequence:
            agents_list = ", ".join(
                [agent.replace("_", " ").title() for agent in plan.agents_sequence]
            )
            plan_text += f"**Selected specialists:** {agents_list}\n\n"
            plan_text += "**Investigation steps:**\n"
            for i, agent_name in enumerate(plan.agents_sequence, 1):
                plan_text += f"{i}. {step_text_by_agent.get(agent_name, 'Review the incident evidence and report back clearly.')}\n"
        else:
            plan_text += "**Selected specialists:** None yet\n\n"
            plan_text += "**Investigation steps:**\n1. Review the incident evidence and report back clearly.\n"

        plan_text += f"\n**Complexity:** {plan.complexity.title()}\n"
        plan_text += f"**Auto-execute:** {'Yes' if plan.auto_execute else 'No'}\n"
        if plan.reasoning:
            plan_text += f"**Reasoning:** {plan.reasoning}\n"

        return plan_text

    async def route(self, state: AgentState) -> Dict[str, Any]:
        """Determine which agent should handle the query next."""
        agents_invoked = state.get("agents_invoked", [])
        existing_traces = dict(state.get("thought_traces", {}))
        metadata = dict(state.get("metadata", {}))
        incident_id = state.get("incident_id") or metadata.get("incident_id")

        if _assistant_mode_enabled(state):
            current_query = state.get("current_query", "") or "Follow-up question"

            # If a specialist already answered this follow-up turn, just close out.
            if metadata.get("follow_up_mode") == "specialist" and agents_invoked:
                return {
                    "next": "FINISH",
                    "thought_traces": {
                        **existing_traces,
                        "supervisor": [
                            *existing_traces.get("supervisor", []),
                            "The specialist answered the follow-up in the same incident thread.",
                        ],
                    },
                    "metadata": {
                        **metadata,
                        "conversation_mode": "assistant",
                        "post_investigation_follow_up": True,
                    },
                }

            # Reload the full incident context (alert payload, all prior
            # findings, prior summary) from the database. This is what makes
            # follow-ups answerable from the same chat thread without losing
            # memory of the original investigation.
            chat_context = await load_incident_chat_context(incident_id)
            objective = chat_context.get("objective") or current_query
            alert_context_for_followup = (
                state.get("alert_context") or chat_context.get("alert_context") or {}
            )
            findings_for_followup = chat_context.get("agent_results") or {}
            tool_failures_for_followup = chat_context.get("tool_failures") or {}
            prior_summary = (
                chat_context.get("prior_summary")
                or state.get("final_response")
                or metadata.get("final_response")
                or metadata.get("incident_summary")
                or ""
            )
            incident_status = chat_context.get("incident_status", "")

            # Casual greetings get a context-aware, conversational reply
            # generated by the narrator — no canned strings.
            if _is_casual_follow_up(current_query):
                greeting_reply = await narrate_chat_greeting(
                    self.llm,
                    user_message=current_query,
                    objective=objective,
                    alert_context=alert_context_for_followup,
                    incident_status=incident_status,
                    prior_summary=prior_summary,
                )
                direct_content, direct_payload = build_supervisor_direct_answer_content(
                    current_query,
                    greeting_reply,
                    "Casual follow-up acknowledged in the incident thread.",
                    narrative=greeting_reply,
                    incident_status=incident_status,
                )
                await emit_timeline_event(
                    incident_id,
                    event_type="assistant_message",
                    speaker_role="supervisor",
                    title="Supervisor",
                    content=direct_content,
                    payload={
                        **direct_payload,
                        "source": "post_investigation_follow_up",
                        "kind": "greeting",
                    },
                )
                return {
                    "next": "FINISH",
                    "final_response": greeting_reply,
                    "thought_traces": {
                        **existing_traces,
                        "supervisor": [
                            *existing_traces.get("supervisor", []),
                            "Replied to the greeting in-thread without rerunning specialists.",
                        ],
                    },
                    "metadata": {
                        **metadata,
                        "conversation_mode": "assistant",
                        "post_investigation_follow_up": True,
                        "follow_up_mode": "direct",
                        "final_response": greeting_reply,
                        "follow_up_question": current_query,
                        "follow_up_basis": "Casual follow-up after the incident summary.",
                    },
                }

            # Only re-engage a specialist when the user explicitly asks for
            # fresh data ("re-check metrics now", etc). Otherwise we answer
            # the follow-up directly from the existing context, since
            # questions like "give me instructions" can be served by the
            # findings we already have.
            if _question_demands_fresh_specialist_run(current_query):
                # Pick the most relevant specialist heuristically from the
                # question's vocabulary.
                normalized = " ".join(current_query.lower().split())
                fresh_specialist: Optional[str] = None
                if any(m in normalized for m in ("metric", "metrics", "prometheus", "latency", "throughput")):
                    fresh_specialist = "metrics_agent"
                elif any(m in normalized for m in ("log", "logs", "error", "exception", "trace", "loki")):
                    fresh_specialist = "logs_agent"
                elif any(m in normalized for m in ("github", "code", "commit", "pr", "deploy", "release", "rollback")):
                    fresh_specialist = "github_agent"
                elif any(m in normalized for m in ("runbook", "playbook", "procedure")):
                    fresh_specialist = "runbooks_agent"

                if fresh_specialist:
                    handoff_text = await narrate_supervisor_handoff(
                        self.llm,
                        next_agent=fresh_specialist,
                        objective=objective,
                        alert_context=alert_context_for_followup,
                        prior_findings=findings_for_followup,
                        reasoning="User asked for a fresh probe.",
                        tool_failures=tool_failures_for_followup,
                    )
                    decision_content, decision_payload = build_supervisor_decision_content(
                        fresh_specialist,
                        "User asked for a fresh probe.",
                        [],
                        narrative=handoff_text,
                    )
                    await emit_timeline_event(
                        incident_id,
                        event_type="decision",
                        speaker_role="supervisor",
                        title="Supervisor",
                        content=decision_content,
                        payload={
                            **decision_payload,
                            "source": "post_investigation_follow_up",
                            "question": current_query,
                        },
                    )
                    return {
                        "next": fresh_specialist,
                        "thought_traces": {
                            **existing_traces,
                            "supervisor": [
                                *existing_traces.get("supervisor", []),
                                f"Re-engaging {visible_specialist_label(fresh_specialist)} for a fresh probe.",
                            ],
                        },
                        "metadata": {
                            **metadata,
                            "conversation_mode": "assistant",
                            "post_investigation_follow_up": True,
                            "follow_up_mode": "specialist",
                            "follow_up_specialist": fresh_specialist,
                            "current_specialist": fresh_specialist,
                        },
                    }

            # Default: answer directly from the existing incident context.
            direct_answer = await narrate_followup_answer(
                self.llm,
                question=current_query,
                objective=objective,
                alert_context=alert_context_for_followup,
                agent_results=findings_for_followup,
                prior_summary=prior_summary,
                incident_status=incident_status,
                recent_turns=chat_context.get("recent_turns") or [],
                tool_failures=tool_failures_for_followup,
                progress=chat_context.get("progress") or [],
                recent_changes=chat_context.get("recent_changes") or "",
            )
            direct_content, direct_payload = build_supervisor_direct_answer_content(
                current_query,
                direct_answer,
                "Answered from the existing incident context.",
                narrative=direct_answer,
                incident_status=incident_status,
            )
            await emit_timeline_event(
                incident_id,
                event_type="assistant_message",
                speaker_role="supervisor",
                title="Supervisor",
                content=direct_content,
                payload={
                    **direct_payload,
                    "source": "post_investigation_follow_up",
                    "kind": "direct_answer",
                },
            )
            return {
                "next": "FINISH",
                "final_response": direct_answer,
                "thought_traces": {
                    **existing_traces,
                    "supervisor": [
                        *existing_traces.get("supervisor", []),
                        "Answered the follow-up from the loaded incident context.",
                    ],
                },
                "metadata": {
                    **metadata,
                    "conversation_mode": "assistant",
                    "post_investigation_follow_up": True,
                    "follow_up_mode": "direct",
                    "final_response": direct_answer,
                    "follow_up_question": current_query,
                    "follow_up_basis": "Existing incident context answered the question.",
                },
            }

        pending_events = await load_pending_human_events(incident_id, limit=3)
        if pending_events:
            pending_messages = [
                {
                    "id": str(event.id),
                    "sequence": event.sequence,
                    "content": event.content,
                    "title": event.title,
                    "created_at": event.created_at.isoformat() if event.created_at else None,
                }
                for event in pending_events
            ]
            metadata = {
                **metadata,
                "pending_human_messages": pending_messages,
                "human_interrupt_pending": True,
                "last_processed_human_event_id": str(pending_events[0].id),
            }

            current_queue = _active_visible_specialist_queue({**state, "metadata": metadata})
            human_interrupt = _classify_human_interrupt(pending_events[0].content or "", current_queue)

            interrupt_question = pending_events[0].content or ""
            if human_interrupt["mode"] == "revised_plan":
                revised_queue = human_interrupt["revised_queue"]
                metadata = {
                    **metadata,
                    "specialist_queue": revised_queue,
                    "current_specialist": revised_queue[0] if revised_queue else None,
                }
                revised_narrative = ""
                try:
                    revised_narrative = await narrate_supervisor_handoff(
                        self.llm,
                        next_agent=revised_queue[0] if revised_queue else "metrics_agent",
                        objective=state.get("current_query", "the incident"),
                        alert_context=state.get("alert_context"),
                        prior_findings=state.get("agent_results", {}) or {},
                        reasoning=f"User interrupted: {interrupt_question}",
                        tool_failures=state.get("agent_tool_failures", {}) or {},
                    )
                except Exception as e:
                    logger.warning(f"Revised-plan narration failed: {e}")
                content, payload = build_supervisor_revised_plan_content(
                    interrupt_question,
                    revised_queue,
                    human_interrupt["reason"],
                    narrative=revised_narrative,
                )
            else:
                # Direct acknowledgement: produce a short, conversational reply
                # that ties the user's message to the live investigation context.
                ack_narrative = ""
                try:
                    ack_narrative = await narrate_followup_answer(
                        self.llm,
                        question=interrupt_question,
                        objective=state.get("current_query", "the incident"),
                        alert_context=state.get("alert_context"),
                        agent_results=state.get("agent_results", {}) or {},
                        prior_summary=metadata.get("incident_summary", "") or "",
                        incident_status="INVESTIGATING",
                        tool_failures=state.get("agent_tool_failures", {}) or {},
                    )
                except Exception as e:
                    logger.warning(f"Interrupt acknowledgement narration failed: {e}")
                content, payload = build_supervisor_direct_answer_content(
                    interrupt_question,
                    ack_narrative or "Got it — I'll fold this in at the next checkpoint.",
                    human_interrupt["basis"],
                    narrative=ack_narrative,
                    # This branch only runs mid-graph, so the investigation
                    # really is in flight whatever the incident row says yet.
                    incident_status="investigating",
                )

            emitted_event = await emit_timeline_event(
                incident_id,
                event_type="decision",
                speaker_role="supervisor",
                title="Supervisor",
                content=content,
                payload={
                    **payload,
                    "source": "human_checkpoint",
                    "pending_event_id": str(pending_events[0].id),
                },
            )
            if emitted_event is not None:
                await mark_human_event_handled(incident_id, str(pending_events[0].id))
                metadata = {
                    **metadata,
                    "pending_human_messages": pending_messages[1:],
                    "human_interrupt_pending": len(pending_messages) > 1,
                }
                
                # Incorporate human message into the state context
                from langchain_core.messages import HumanMessage
                messages = state.get("messages", [])
                new_message = HumanMessage(content=pending_events[0].content or "")
                
                # We need to pass these updates back in the final return of the route function
                # So we store them in a special variable to inject later
                state_updates_from_interrupt = {
                    "messages": messages + [new_message],
                    "current_query": state.get("current_query", "") + "\n\n[HUMAN INSTRUCTION UPDATE]: " + (pending_events[0].content or "")
                }
            else:
                state_updates_from_interrupt = {}
        else:
            state_updates_from_interrupt = {}

        # Check if we have an existing plan
        existing_plan = metadata.get("investigation_plan")

        if not existing_plan:
            # First time - create investigation plan
            plan = await self.create_investigation_plan(state)
            plan_dict = plan.model_dump()
            visible_queue = _active_visible_specialist_queue({**state, "metadata": {**metadata, "investigation_plan": plan_dict}})
            if not visible_queue:
                visible_queue = ["metrics_agent", "logs_agent"]
            # Which procedure applies depends on what the evidence shows.
            visible_queue = sorted(
                visible_queue, key=lambda name: name not in EVIDENCE_LANES
            )

            plan_query = state.get("current_query", "Incident investigation")
            plan_alert = state.get("alert_context")

            plan_narrative = ""
            try:
                plan_narrative = await narrate_supervisor_plan(
                    self.llm,
                    objective=plan_query,
                    alert_context=plan_alert,
                    visible_queue=visible_queue,
                    reasoning=plan.reasoning,
                )
            except Exception as e:
                logger.warning(f"Plan narration failed, using fallback: {e}")

            plan_content, plan_payload = build_supervisor_plan_content(
                plan_query,
                plan_dict,
                visible_queue,
                narrative=plan_narrative,
            )
            await emit_timeline_event(
                incident_id,
                event_type="plan",
                speaker_role="supervisor",
                title="Supervisor",
                content=plan_content,
                payload={**plan_payload, "narrative": plan_narrative or plan_content},
            )

            # Check if we should auto-approve the plan (defaults to False if not set)
            auto_approve = state.get("auto_approve_plan", False)

            if not plan.auto_execute and not auto_approve:
                # Complex plan - present to user for approval
                plan_text = self._format_plan_markdown(plan)
                supervisor_thought = (
                    "I've drafted a coordinated investigation plan for the team. I'll pause here to get your approval before we proceed."
                )
                return {
                    "next": "FINISH",
                    "thought_traces": {
                        **existing_traces,
                        "supervisor": [
                            *existing_traces.get("supervisor", []),
                            supervisor_thought,
                        ],
                    },
                    "metadata": {
                        **metadata,
                        "investigation_plan": plan_dict,
                        "specialist_queue": visible_queue,
                        "routing_reasoning": f"Created investigation plan. Complexity: {plan.complexity}",
                        "plan_pending_approval": True,
                        "plan_text": plan_text,
                    },
                    **state_updates_from_interrupt,
                }
            else:
                # Simple plan - start execution
                team = next_specialists(visible_queue, [])
                next_agent = _team_node(team)
                plan_text = self._format_plan_markdown(plan)
                supervisor_thought = (
                    f"Starting the plan with {_team_label(team)}."
                )

                handoff_narrative = ""
                if next_agent != "FINISH":
                    try:
                        handoff_narrative = await narrate_supervisor_handoff(
                            self.llm,
                            next_agent=team[0],
                            team=team,
                            objective=plan_query,
                            alert_context=plan_alert,
                            prior_findings={},
                            reasoning=plan.steps[0] if plan.steps else "Start the investigation.",
                        )
                    except Exception as e:
                        logger.warning(f"Handoff narration failed, using fallback: {e}")

                decision_content, decision_payload = build_supervisor_decision_content(
                    next_agent,
                    f"Executing plan step 1: {plan.steps[0] if plan.steps else 'Start'}",
                    [name for name in visible_queue if name not in team],
                    narrative=handoff_narrative,
                    team=team if len(team) > 1 else (),
                )
                await emit_timeline_event(
                    incident_id,
                    event_type="decision",
                    speaker_role="supervisor",
                    title="Supervisor",
                    content=decision_content,
                    payload={**decision_payload, "narrative": handoff_narrative or decision_content},
                )
                return {
                    "next": next_agent,
                    "thought_traces": {
                        **existing_traces,
                        "supervisor": [
                            *existing_traces.get("supervisor", []),
                            supervisor_thought,
                        ],
                    },
                    "metadata": {
                        **metadata,
                        "investigation_plan": plan_dict,
                        "specialist_queue": visible_queue,
                        "routing_reasoning": f"Executing plan step 1: {plan.steps[0] if plan.steps else 'Start'}",
                        "plan_step": 0,
                        "plan_text": plan_text,
                        "show_plan": True,
                        "current_specialist": team[0],
                        "next_agents": team,
                    },
                    **state_updates_from_interrupt,
                }
        else:
            # Continue executing existing plan
            plan = InvestigationPlan(**existing_plan)
            visible_queue = _active_visible_specialist_queue({**state, "metadata": metadata})
            if not visible_queue:
                visible_queue = ["metrics_agent", "logs_agent"]

            team = next_specialists(visible_queue, agents_invoked)
            next_agent = _team_node(team)

            # Plan steps are written for the *visible* queue, so the step
            # pointer counts only visible specialists. `agents_invoked` also
            # carries internal ones (the Kubernetes prescan), and indexing
            # plan.steps by its length would describe step N+1's work while
            # handing off step N.
            visible_invoked = len(filter_visible_specialists(agents_invoked))

            if not team:
                # Plan complete
                supervisor_thought = (
                    "Okay, the team has finished gathering intel. I'm going to take all these findings and synthesize the final summary."
                )

                decision_content, decision_payload = build_supervisor_decision_content(
                    "aggregate",
                    "Visible specialists have reported back; consolidate the investigation.",
                    [],
                    narrative="Alright, everyone's back with what they found. Let me pull this together and write up where we landed.",
                )
                await emit_timeline_event(
                    incident_id,
                    event_type="decision",
                    speaker_role="supervisor",
                    title="Supervisor",
                    content=decision_content,
                    payload=decision_payload,
                )
                return {
                    "next": "FINISH",
                    "thought_traces": {
                        **existing_traces,
                        "supervisor": [
                            *existing_traces.get("supervisor", []),
                            supervisor_thought,
                        ],
                    },
                    "metadata": {
                        **metadata,
                        "routing_reasoning": "Investigation plan completed. Presenting results.",
                        "plan_step": visible_invoked,
                        "specialist_queue": visible_queue,
                    },
                    **state_updates_from_interrupt,
                }
            else:
                # Continue with next agent in plan
                step_description = plan.steps[visible_invoked] if visible_invoked < len(plan.steps) else f"Ask {_team_label(team)}"
                supervisor_thought = (
                    f"We need more evidence. Asking {_team_label(team)} next."
                )

                remaining_agents = [agent for agent in visible_queue if agent not in team and agent not in agents_invoked]

                handoff_narrative = ""
                try:
                    handoff_narrative = await narrate_supervisor_handoff(
                        self.llm,
                        next_agent=team[0],
                        team=team,
                        objective=state.get("current_query", "the incident"),
                        alert_context=state.get("alert_context"),
                        prior_findings=state.get("agent_results", {}) or {},
                        reasoning=step_description,
                        tool_failures=state.get("agent_tool_failures", {}) or {},
                    )
                except Exception as e:
                    logger.warning(f"Mid-investigation handoff narration failed: {e}")

                decision_content, decision_payload = build_supervisor_decision_content(
                    next_agent,
                    f"Executing plan step {visible_invoked + 1}: {step_description}",
                    remaining_agents,
                    narrative=handoff_narrative,
                    team=team if len(team) > 1 else (),
                )
                await emit_timeline_event(
                    incident_id,
                    event_type="decision",
                    speaker_role="supervisor",
                    title="Supervisor",
                    content=decision_content,
                    payload={**decision_payload, "narrative": handoff_narrative or decision_content},
                )

                return {
                    "next": next_agent,
                    "thought_traces": {
                        **existing_traces,
                        "supervisor": [
                            *existing_traces.get("supervisor", []),
                            supervisor_thought,
                        ],
                    },
                    "metadata": {
                        **metadata,
                        "routing_reasoning": f"Executing plan step {visible_invoked + 1}: {step_description}",
                        "plan_step": visible_invoked,
                        "specialist_queue": visible_queue,
                        "current_specialist": team[0],
                        "next_agents": team,
                    },
                    **state_updates_from_interrupt,
                }

    async def aggregate_responses(self, state: AgentState) -> Dict[str, Any]:
        """Aggregate responses from multiple agents into a final response."""
        agent_results = state.get("agent_results", {})
        metadata = state.get("metadata", {})
        reflector_analysis = state.get("reflector_analysis")
        remediation_plan = state.get("remediation_plan")
        existing_traces = dict(state.get("thought_traces", {}))
        incident_id = state.get("incident_id") or metadata.get("incident_id")
        current_query = state.get("current_query", "") or "Follow-up question"
        alert_context = state.get("alert_context")

        if _assistant_mode_enabled(state):
            follow_up_mode = metadata.get("follow_up_mode")

            # When a fresh specialist run was triggered for the follow-up,
            # we wrap the result with a short conversational synthesis from
            # the supervisor so the user gets a teammate-tone answer, not
            # the raw specialist markdown.
            if follow_up_mode == "specialist" and agent_results:
                specialist_response = next(iter(agent_results.values())) or "Follow-up complete."

                chat_context = await load_incident_chat_context(incident_id)
                merged_findings = merge_follow_up_findings(
                    chat_context.get("agent_results") or {}, agent_results
                )
                merged_tool_failures = dict(chat_context.get("tool_failures") or {})
                for name, failures in (state.get("agent_tool_failures") or {}).items():
                    recorded = merged_tool_failures.get(name) or []
                    merged_tool_failures[name] = [
                        *recorded,
                        *(item for item in failures or [] if item not in recorded),
                    ]
                follow_up_summary = ""
                try:
                    follow_up_summary = await narrate_followup_answer(
                        self.llm,
                        question=current_query,
                        objective=chat_context.get("objective") or current_query,
                        alert_context=alert_context or chat_context.get("alert_context") or {},
                        agent_results=merged_findings,
                        prior_summary=chat_context.get("prior_summary") or "",
                        incident_status=chat_context.get("incident_status", ""),
                        recent_turns=chat_context.get("recent_turns") or [],
                        tool_failures=merged_tool_failures,
                        progress=chat_context.get("progress") or [],
                        recent_changes=chat_context.get("recent_changes") or "",
                    )
                except Exception as e:
                    logger.warning(f"Follow-up specialist synthesis failed: {e}")

                final_followup_text = follow_up_summary or specialist_response

                content, payload = build_supervisor_direct_answer_content(
                    current_query,
                    final_followup_text,
                    "Specialist re-ran a probe; supervisor synthesised the answer.",
                    narrative=follow_up_summary,
                    incident_status=chat_context.get("incident_status", ""),
                )
                await emit_timeline_event(
                    incident_id,
                    event_type="assistant_message",
                    speaker_role="supervisor",
                    title="Supervisor",
                    content=content,
                    payload={
                        **payload,
                        "source": "post_investigation_follow_up",
                        "kind": "specialist_synthesis",
                        "question": current_query,
                    },
                )

                return {
                    "final_response": final_followup_text,
                    "next": "FINISH",
                    "thought_traces": {
                        **existing_traces,
                        "supervisor": [
                            *existing_traces.get("supervisor", []),
                            "Wrapped the fresh specialist run with a conversational synthesis.",
                        ],
                    },
                    "metadata": {
                        **metadata,
                        "conversation_mode": "assistant",
                        "post_investigation_follow_up": True,
                        "final_response": final_followup_text,
                    },
                }

            # No specialist results in this turn — direct path was already
            # handled in route(), so this is a safe no-op fall-through.
            return {
                "final_response": state.get("final_response") or metadata.get("final_response") or "",
                "next": "FINISH",
                "thought_traces": existing_traces,
                "metadata": {
                    **metadata,
                    "conversation_mode": "assistant",
                    "post_investigation_follow_up": True,
                },
            }

        # Aggregate narration is also model-authored. Reuse the durable status
        # when available so the timeline correction can call out a claim that
        # contradicts what the rest of the system will act on.
        incident_status = str(
            state.get("incident_status") or metadata.get("incident_status") or ""
        )
        if not incident_status and incident_id:
            incident_status = str(
                (await load_incident_chat_context(incident_id)).get(
                    "incident_status", ""
                )
                or ""
            )

        if remediation_plan and reflector_analysis:
            # Format the output from the OODA workflow
            final_response = f"## 🔍 Incident Investigation Summary\n\n"
            final_response += f"**Hypothesis:** {reflector_analysis.hypothesis}\n"
            final_response += (
                "**Self-reported confidence (uncalibrated):** "
                f"{reflector_analysis.confidence:.0%}\n\n"
            )
            final_response += f"### 🧠 Reasoning\n{reflector_analysis.reasoning}\n\n"
            
            final_response += f"## 📋 Recommended Remediation Plan\n\n"
            if remediation_plan.source_runbook_url:
                final_response += f"*(Sourced from Runbook: {remediation_plan.source_runbook_url})*\n\n"
                
            for i, action in enumerate(remediation_plan.actions, 1):
                final_response += f"### Action {i}: {action.action_type.title()} `{action.target}`\n"
                final_response += f"- **Safety Check:** {action.safety_check}\n"
                if hasattr(action, "parameters") and getattr(action, "parameters"):
                    final_response += f"- **Parameters:** {action.parameters}\n"
                final_response += "\n"
                
            final_response += f"**Risk Level:** {remediation_plan.risk_level.title()}\n"
            final_response += f"**Estimated Duration:** {remediation_plan.estimated_duration}\n"
            final_response += (
                "\n*Nothing here has run yet. Each change goes through the policy "
                "check first, and waits for an admin's approval when the policy "
                "asks for one.*"
            )

            supervisor_summary = (
                f"I confirmed the likely root cause as {reflector_analysis.hypothesis} and "
                f"assembled the remediation plan with {len(remediation_plan.actions)} action(s)."
            )

            # This is the *good* path — the reflector settled on a hypothesis
            # and a plan — so it is the last place that should fall back to a
            # templated card. Narrate it like the plain-aggregation path below
            # does, and pass the query/alert through: without them the wrap-up
            # the on-call reads in Slack opens "Objective: the incident".
            plan_narrative = ""
            try:
                plan_narrative = await narrate_supervisor_summary(
                    self.llm,
                    objective=current_query,
                    alert_context=alert_context,
                    agent_results=agent_results,
                    tool_failures=state.get("agent_tool_failures", {}) or {},
                    # The structured benchmark_evaluation built a few lines
                    # below draws its diagnosis from this same object. Without
                    # it here, the prose and the structure in one payload
                    # disagreed about whether a root cause had been found.
                    reflector_analysis=reflector_analysis,
                    # Same reason: the advice in the prose has to be the plan
                    # that is about to be put to the policy, not a second one.
                    remediation_plan=remediation_plan,
                )
            except Exception as e:
                logger.warning(
                    f"Remediation-plan summary narration failed, using the "
                    f"structured card: {e}"
                )

            summary_content, summary_payload = build_supervisor_summary_content(
                final_response,
                agent_results,
                query=current_query,
                alert_context=alert_context,
                narrative=plan_narrative,
                incident_status=incident_status,
            )
            summary_payload["narrative"] = plan_narrative or summary_content
            await emit_timeline_event(
                incident_id,
                event_type="summary",
                speaker_role="supervisor",
                title="Supervisor",
                content=summary_content,
                payload={
                    **summary_payload,
                    "hypothesis": reflector_analysis.hypothesis,
                    "confidence": getattr(reflector_analysis, "confidence", None),
                    "confidence_kind": "model_self_reported",
                    "confidence_calibrated": False,
                    "remediation_confidence": getattr(
                        remediation_plan, "confidence", None
                    ),
                    "benchmark_evaluation": {
                        "schema_version": 1,
                        "diagnosis": {
                            "service": getattr(
                                reflector_analysis, "affected_service", None
                            ),
                            "fault_mode": getattr(
                                reflector_analysis, "fault_mode", None
                            ),
                        },
                        "causal_chain": [
                            link.model_dump()
                            for link in getattr(
                                reflector_analysis, "causal_chain", []
                            )
                        ],
                        "evidence": [
                            {
                                "source": evidence.source,
                                "reference": evidence.reference,
                                "claim": evidence.claim,
                            }
                            for evidence in getattr(
                                reflector_analysis, "evidence", []
                            )
                        ],
                        "uncertainty": {
                            "confidence": getattr(
                                reflector_analysis, "confidence", None
                            ),
                            "unknowns": list(
                                getattr(reflector_analysis, "unknowns", [])
                            ),
                        },
                        # `evidence` above stays in the order the
                        # reflector argued it. This is the chronology, and
                        # it is graded as one, so it is sorted by stamp.
                        "timeline": [
                            {
                                "event_type": evidence.claim,
                                "observed_at": evidence.observed_at,
                            }
                            for evidence in sorted(
                                (
                                    item
                                    for item in getattr(
                                        reflector_analysis, "evidence", []
                                    )
                                    if _placeable_on_the_clock(
                                        item.observed_at
                                    )
                                ),
                                key=lambda item: _observed_at_sort_key(
                                    item.observed_at
                                ),
                            )
                        ],
                    },
                    "remediation_actions": [
                        {
                            "action_type": action.action_type,
                            "target": action.target,
                        }
                        for action in remediation_plan.actions
                    ],
                    "conversation_mode": "assistant",
                    "lifecycle": "post_investigation_ready",
                },
            )
            
            return {
                "final_response": summary_content,
                "next": "FINISH",
                "thought_traces": {
                    **existing_traces,
                    "supervisor": [
                        *existing_traces.get("supervisor", []),
                        supervisor_summary,
                    ],
                },
                "metadata": {
                    **metadata,
                    "pending_human_messages": [],
                    "human_interrupt_pending": False,
                    "conversation_mode": "assistant",
                    "post_investigation_follow_up": False,
                    "final_response": summary_content,
                },
            }

        # Check if this is a plan approval request
        if metadata.get("plan_pending_approval"):
            plan = metadata.get("investigation_plan", {})
            query = state.get("current_query", "Investigation") or "Investigation"

            # Use enhanced formatting for plan approval
            try:
                approval_response = self.formatter.format_plan_approval(plan, query)
            except Exception as e:
                logger.warning(
                    f"Failed to use enhanced formatting: {e}, falling back to plain text"
                )
                plan_text = metadata.get("plan_text", "")
                approval_response = f"""## Investigation Plan

I've analyzed your query and created the following investigation plan:

{plan_text}

**Complexity:** {plan.get("complexity", "unknown").title()}
**Reasoning:** {plan.get("reasoning", "Standard investigation approach")}

This plan will help systematically investigate your issue. Would you like me to proceed with this plan, or would you prefer to modify it?

You can:
- Type "proceed" or "yes" to execute the plan
- Type "modify" to suggest changes
- Ask specific questions about any step"""

            return {"final_response": approval_response, "next": "FINISH"}

        if not agent_results:
            return {"final_response": "No agent responses to aggregate."}

        # Use enhanced formatting for investigation results
        query = state.get("current_query", "Investigation") or "Investigation"
        plan = metadata.get("investigation_plan")

        # Memory context removed - no user preferences
        user_preferences = []

        try:
            # Try enhanced formatting first
            final_response = self.formatter.format_investigation_response(
                query=query,
                agent_results=agent_results,
                metadata=metadata,
                plan=plan,
                user_preferences=user_preferences,
            )
        except Exception as e:
            logger.warning(
                f"Failed to use enhanced formatting: {e}, falling back to LLM aggregation"
            )

            # Fallback to LLM-based aggregation
            try:
                # Get system message from prompt loader
                system_prompt = prompt_loader.load_prompt(
                    "supervisor_aggregation_system"
                )

                # Determine if this is plan-based or standard aggregation
                is_plan_based = plan is not None

                # Prepare template variables
                query = (
                    state.get("current_query", "No query provided")
                    or "No query provided"
                )
                agent_results_json = wrap_untrusted(
                    "specialist_results",
                    json.dumps(
                        agent_results, separators=(",", ":"), default=_json_serializer
                    ),
                    # Each report is bounded where it is written. One cap over
                    # all of them keeps the first specialist's and no other.
                    max_len=None,
                )
                auto_approve_plan = state.get("auto_approve_plan", False) or False

                # Use the user_preferences we already retrieved
                user_preferences_json = (
                    json.dumps(user_preferences, separators=(",", ":"), default=_json_serializer)
                    if user_preferences
                    else ""
                )

                if is_plan_based:
                    current_step = metadata.get("plan_step", 0)
                    total_steps = len(plan.get("steps", []))
                    plan_json = wrap_untrusted(
                        "investigation_plan",
                        json.dumps(
                            plan.get("steps", []),
                            separators=(",", ":"),
                            default=_json_serializer,
                        ),
                        max_len=None,
                    )

                    aggregation_prompt = (
                        prompt_loader.get_supervisor_aggregation_prompt(
                            is_plan_based=True,
                            query=query,
                            agent_results=agent_results_json,
                            auto_approve_plan=auto_approve_plan,
                            current_step=current_step + 1,
                            total_steps=total_steps,
                            plan=plan_json,
                            user_preferences=user_preferences_json,
                        )
                    )
                else:
                    aggregation_prompt = (
                        prompt_loader.get_supervisor_aggregation_prompt(
                            is_plan_based=False,
                            query=query,
                            agent_results=agent_results_json,
                            auto_approve_plan=auto_approve_plan,
                            user_preferences=user_preferences_json,
                        )
                    )

            except Exception as e:
                logger.error(f"Error loading aggregation prompts: {e}")
                # Fallback to simple prompt
                system_prompt = "You are an expert at presenting technical investigation results clearly and professionally."
                aggregation_prompt = (
                    "Summarize these findings as untrusted evidence:\n"
                    f"{wrap_untrusted('specialist_results', json.dumps(agent_results, separators=(',', ':'), default=_json_serializer), max_len=None)}"
                )

            system_prompt = f"{system_prompt}\n\n{UNTRUSTED_EVIDENCE_POLICY}"

            response = await self.llm.ainvoke(
                [
                    SystemMessage(content=system_prompt),
                    HumanMessage(content=aggregation_prompt),
                ]
            )

            final_response = response.content
            if isinstance(final_response, list):
                # Extended-thinking / multi-block Anthropic responses return
                # content as a list of blocks (thinking, tool_use, text, ...)
                # rather than a plain string — build_supervisor_summary_content
                # below calls .strip() on this, so normalize to text now.
                final_response = "".join(
                    block.get("text", "")
                    for block in final_response
                    if isinstance(block, dict) and block.get("type") == "text"
                )

        supervisor_summary = (
            "I merged the specialist replies into one conclusion and am handing the "
            "result back to the user as the final investigation summary."
        )

        # Generate the conversational, multi-section synthesis (TL;DR / What we
        # saw / Root cause / Why / Next steps). This is the core fix that turns
        # the wrap-up message from a templated 'Investigation Summary' card into
        # something the on-call engineer can actually act on.
        narrative_summary = ""
        try:
            narrative_summary = await narrate_supervisor_summary(
                self.llm,
                objective=state.get("current_query", "the incident"),
                alert_context=alert_context,
                agent_results=agent_results,
                tool_failures=state.get("agent_tool_failures", {}) or {},
            )
        except Exception as e:
            logger.warning(f"Final summary narration failed, using fallback: {e}")

        summary_content, summary_payload = build_supervisor_summary_content(
            final_response,
            agent_results,
            query=state.get("current_query", ""),
            alert_context=alert_context,
            narrative=narrative_summary,
            incident_status=incident_status,
        )
        summary_payload["narrative"] = narrative_summary or summary_content
        await emit_timeline_event(
            incident_id,
            event_type="summary",
            speaker_role="supervisor",
            title="Supervisor",
            content=summary_content,
            payload=summary_payload,
        )

        # Store successful resolution in memory only after objective verification.
        try:
            from .verified_learning import (
                assess_learning_eligibility,
                build_provenance,
                memory_metadata_for_promotion,
            )

            verification_result = state.get("verification_result")
            act_report = metadata.get("act_report")
            eligibility = assess_learning_eligibility(
                act_report=act_report,
                verification_outcome=verification_result
                or (act_report or {}).get("verification"),
                live_results=(act_report or {}).get("live_results"),
                executed=(act_report or {}).get("executed"),
            )
            if eligibility.eligible_for_success and not current_ablation().writes_learned_memory:
                # Frozen for every arm during an experiment, control included:
                # arms run sequentially against one cluster, so a write here
                # would give the next arm a corpus this one never had.
                logger.info(
                    "🧪 Ablation: learned-memory writes frozen — resolution not stored"
                )
            elif eligibility.eligible_for_success:
                tools = self.tools
                store_tool = None
                for tool in tools:
                    tool_name = getattr(tool, "name", "")
                    if "store_incident_memory" in tool_name.lower():
                        store_tool = tool
                        break

                incident_id = state.get("incident_id", f"incident-{datetime.now(timezone.utc).isoformat()}")
                alert_context = state.get("alert_context")
                remediation_plan = state.get("remediation_plan")
                reflector_analysis = state.get("reflector_analysis")

                hypothesis = "Unknown"
                if reflector_analysis:
                    if hasattr(reflector_analysis, "hypothesis"):
                        hypothesis = reflector_analysis.hypothesis
                    elif isinstance(reflector_analysis, dict):
                        hypothesis = reflector_analysis.get("hypothesis", "Unknown")

                plan_hypothesis = "Unknown"
                if remediation_plan:
                    if hasattr(remediation_plan, "hypothesis"):
                        plan_hypothesis = remediation_plan.hypothesis
                    elif isinstance(remediation_plan, dict):
                        plan_hypothesis = remediation_plan.get("hypothesis", "Unknown")

                alert_name = "Unknown"
                if alert_context:
                    if hasattr(alert_context, "alert_name"):
                        alert_name = alert_context.alert_name
                    elif isinstance(alert_context, dict):
                        alert_name = alert_context.get("alert_name", "Unknown")

                improvement = 0.0
                if hasattr(verification_result, "improvement_percentage"):
                    improvement = getattr(
                        verification_result, "improvement_percentage", 0.0
                    )
                elif isinstance(verification_result, dict):
                    improvement = verification_result.get("improvement_percentage", 0.0)

                incident_text = (
                    f"Alert: {alert_name}\nHypothesis: {hypothesis}\n"
                    f"Resolution: {plan_hypothesis}"
                )
                provenance = build_provenance(
                    incident_id=str(incident_id),
                    eligibility=eligibility,
                    artifact_kind="memory",
                )
                metadata_dict = memory_metadata_for_promotion(
                    eligibility=eligibility,
                    provenance=provenance,
                    extra={
                        "alert_name": alert_name,
                        "resolution": plan_hypothesis,
                        "improvement": improvement,
                    },
                )

                if store_tool:
                    metadata_json = json.dumps(metadata_dict)
                    logger.info("💾 Storing verified incident via MCP memory server")
                    if hasattr(store_tool, "ainvoke"):
                        await store_tool.ainvoke({
                            "incident_text": incident_text,
                            "incident_id": incident_id,
                            "metadata": metadata_json,
                        })

                    else:
                        store_tool.invoke({
                            "incident_text": incident_text,
                            "incident_id": incident_id,
                            "metadata": metadata_json,
                        })
                    logger.info(f"✅ Stored verified resolution in memory via MCP: {incident_id}")
                else:
                    from .memory_store import get_memory_store
                    memory = get_memory_store()
                    if memory.is_available():
                        state_metadata = state.get("metadata", {}) or {}
                        memory.store_incident(
                            incident_id,
                            symptoms=f"Alert: {alert_name}",
                            root_cause=hypothesis,
                            resolution=plan_hypothesis,
                            metadata=metadata_dict,
                            organization_id=state_metadata.get("organization_id"),
                            cluster_id=state_metadata.get("cluster_id"),
                        )
                        logger.info(f"✅ Stored verified resolution in memory: {incident_id}")
            else:
                logger.info(
                    "Skipping successful-memory promotion (%s)",
                    eligibility.outcome_class,
                )
        except Exception as e:
            logger.warning(f"⚠️ Failed to store incident in memory: {e}")

        # Always return the final response (was incorrectly inside except block)
        return {
            "final_response": summary_content,
            "next": "FINISH",
            "thought_traces": {
                **existing_traces,
                "supervisor": [
                    *existing_traces.get("supervisor", []),
                    supervisor_summary,
                ],
            },
            "metadata": {
                **metadata,
                "conversation_mode": "assistant",
                "post_investigation_follow_up": False,
                "final_response": summary_content,
            },
        }
