#!/usr/bin/env python3

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from dotenv import load_dotenv

load_dotenv()

# Must precede the `backend.*` imports below: src/backend/auth.py reads SECRET_KEY
# at import time, and on a fresh install that value does not exist until the
# keystore generates it. Not redundant with the entrypoint's preflight --
# uvicorn is a separate process, and os.environ does not cross that boundary.
from sre_agent.bootstrap_secrets import ensure_secrets  # noqa: E402

ensure_secrets()

from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional

from fastapi import FastAPI, HTTPException, BackgroundTasks, Depends, WebSocket
from fastapi.middleware.cors import CORSMiddleware
from langchain_core.messages import HumanMessage
from pydantic import BaseModel

from .ablation import current_ablation
from .agent_state import AgentState
from .cluster_heartbeat import (
    HEARTBEAT_SOURCE_PROMETHEUS,
    probe_clusters,
    probe_interval_seconds,
)
from .constants import SREConstants

# Import logging config
from .logging_config import configure_logging
from .multi_agent_langgraph import create_multi_agent_system

# SaaS API Imports
from sre_agent.api.v1 import clusters, incidents, invitations, setup as setup_router
from backend import crud, database, models
from backend.auth import session_id_from_claims
from backend.routers import auth as auth_router
from backend.models import IncidentStatus, JobStatus
from .incident_status import (
    compute_incident_status,
    effective_status_after_run,
    resolved_at_for_status,
)
from .execution_context import ExecutionContext, require_execution_context
from .runtime_cache import AgentRuntimeCache, RuntimeBundle
from .spend_guard import SpendRefused, take_refusal as take_spend_refusal
from .ws_auth import event_visible_to_org, org_id_matches, validate_ws_ticket
from sre_agent.api.v1.auth_deps import require_internal_token
from sqlalchemy import func, select
import uuid

# Configure logging based on DEBUG environment variable
# This ensures debug mode works even when not run via __main__
if not logging.getLogger().handlers:
    from .config import parse_bool

    debug_from_env = parse_bool(os.getenv("DEBUG"), default=False, name="DEBUG")
    configure_logging(debug_from_env)


# Custom filter to exclude /ping endpoint logs
class PingEndpointFilter(logging.Filter):
    def filter(self, record):
        # Filter out GET /ping requests from access logs
        if hasattr(record, "getMessage"):
            message = record.getMessage()
            if '"GET /ping HTTP/' in message:
                return False
        return True


# Configure uvicorn access logger to filter out ping requests
uvicorn_logger = logging.getLogger("uvicorn.access")
uvicorn_logger.addFilter(PingEndpointFilter())

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await startup_event()
    try:
        yield
    finally:
        await shutdown_event()


# Simple FastAPI app
app = FastAPI(title="SRE Agent Runtime", version="1.0.0", lifespan=lifespan)

# Add CORS middleware — restrict origins in production via CORS_ORIGINS env var
_cors_origins = os.getenv("CORS_ORIGINS", "*").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Platform self-observability — exposes /platform-metrics for Prometheus scraping
try:
    from prometheus_fastapi_instrumentator import Instrumentator
    Instrumentator(
        should_group_status_codes=True,
        excluded_handlers=["/ping", "/platform-metrics"],
    ).instrument(app).expose(app, endpoint="/platform-metrics")
    logger.info("✅ Platform metrics endpoint active at /platform-metrics")
except ImportError:
    logger.warning("prometheus-fastapi-instrumentator not installed — /platform-metrics unavailable")

# Mount SaaS API Routers
app.include_router(clusters.router, prefix="/api/v1")
app.include_router(incidents.router, prefix="/api/v1")
app.include_router(invitations.organization_router, prefix="/api/v1")
app.include_router(invitations.router, prefix="/api/v1")
app.include_router(auth_router.router)
# First-run claim. Unauthenticated on purpose: it is what the login page asks
# before any account exists.
app.include_router(setup_router.router, prefix="/api/v1")

# Job Queue Router
from sre_agent.api.v1 import jobs as jobs_router
app.include_router(jobs_router.router, prefix="/api/v1")

# Mission Control Router (Audit Logs & Approvals)
from sre_agent.api.v1 import mission_control
app.include_router(mission_control.router, prefix="/api/v1")

from sre_agent.api.v1 import remediation_gates as remediation_gates_router
app.include_router(remediation_gates_router.router, prefix="/api/v1")

# SLO Management Router
from sre_agent.api.v1 import slos as slos_router
app.include_router(slos_router.router, prefix="/api/v1")


# ── Live streaming (WebSocket) — push, not poll ──────────────────────────────
# Subscribers (the dashboard) receive incident-conversation events and global
# app/cluster health insights in real time via the live event bus. See
# src/sre_agent/live_events.py.
WS_CLOSE_UNAUTHORIZED = 4401
WS_CLOSE_FORBIDDEN = 4403


# How long an idle stream can outlive its sign-out. Nothing is sent in between:
# each event is checked before it goes out.
WS_SESSION_CHECK_SECONDS = 15.0


async def _session_live(claims: Dict[str, Any]) -> bool:
    """Whether the sign-in that minted this ticket still stands."""
    session_id = session_id_from_claims(claims)
    try:
        user_id = uuid.UUID(str(claims.get("user_id")))
    except ValueError:
        return False
    if session_id is None:
        return False
    async with database.AsyncSessionLocal() as db:
        return await crud.session_is_live(db, session_id, user_id)


async def _authenticate_websocket(websocket: WebSocket) -> Optional[Dict[str, Any]]:
    """Validate the short-lived ticket before accepting a WebSocket."""
    claims = validate_ws_ticket(websocket.query_params.get("ticket"))
    if claims is None or not await _session_live(claims):
        await websocket.close(code=WS_CLOSE_UNAUTHORIZED, reason="Invalid WebSocket ticket")
        return None
    return claims


async def _incident_org_id(incident_id: Any) -> Optional[Any]:
    """Resolve an incident's owning organization without loading its payload."""
    try:
        parsed_id = uuid.UUID(str(incident_id))
    except (TypeError, ValueError, AttributeError):
        return None
    async with database.AsyncSessionLocal() as db:
        result = await db.execute(
            select(models.Cluster.org_id)
            .join(models.Incident, models.Incident.cluster_id == models.Cluster.id)
            .where(models.Incident.id == parsed_id)
        )
        return result.scalar_one_or_none()


async def _cluster_org_id(cluster_id: Any) -> Optional[Any]:
    """Resolve a cluster's owning organization for global-feed filtering."""
    try:
        parsed_id = uuid.UUID(str(cluster_id))
    except (TypeError, ValueError, AttributeError):
        return None
    async with database.AsyncSessionLocal() as db:
        result = await db.execute(
            select(models.Cluster.org_id).where(models.Cluster.id == parsed_id)
        )
        return result.scalar_one_or_none()


async def _stream(
    websocket: WebSocket,
    channel: str,
    event_filter: Optional[Callable[[Dict[str, Any]], Awaitable[bool]]] = None,
    *,
    cursor: Optional[str] = None,
    claims: Dict[str, Any],
) -> None:
    """Replay, then push, for as long as the client and its sign-in last."""
    from .live_events import event_org_id, get_event_bus

    org_id = str(claims["org_id"])

    await websocket.accept()
    bus = get_event_bus()

    # Replay durable history after the client's cursor, then continue live.
    try:
        replayed = await bus.replay(channel, cursor, limit=200)
    except Exception as replay_err:
        logger.warning("live replay failed for %s: %s", channel, replay_err)
        replayed = []

    # Without a cursor the client is a fresh page that has just fetched the
    # current state, so the replay is history, not news: mark it, and the
    # console shows it without announcing or refetching for it. After a
    # cursor, the replay is what this client missed and goes out unmarked.
    backfill = cursor is None
    last_cursor = cursor
    for event in replayed:
        event_org = event_org_id(event)
        if event_org and not org_id_matches(event_org, org_id):
            continue
        if event_filter is not None and not await event_filter(event):
            continue
        await websocket.send_json({**event, "replay": True} if backfill else event)
        last_cursor = event.get("cursor") or last_cursor

    sub = bus.subscribe(channel)
    if hasattr(sub, "start_after"):
        sub.start_after(last_cursor)

    async def push_events() -> None:
        while True:
            event = await sub.get()
            event_org = event_org_id(event)
            # Fail closed for envelopes that declare a foreign tenant.
            if event_org and not org_id_matches(event_org, org_id):
                continue
            if event_filter is not None and not await event_filter(event):
                continue
            if not await _session_live(claims):
                return
            await websocket.send_json(event)

    async def watch_session() -> None:
        while await _session_live(claims):
            await asyncio.sleep(WS_SESSION_CHECK_SECONDS)

    async def watch_client() -> None:
        # The client sends nothing. Reading is how an idle stream learns that
        # its browser has gone, so it stops checking a session for nobody.
        while (await websocket.receive())["type"] != "websocket.disconnect":
            pass

    pushing, session, client = tasks = [
        asyncio.create_task(run()) for run in (push_events, watch_session, watch_client)
    ]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if client.done():
            return
        ended = pushing if pushing.done() else session
        if ended.exception() is not None:  # send failure, or the check could not run
            logger.info("WebSocket stream closed for %s: %s", channel, ended.exception())
            return
        await websocket.close(code=WS_CLOSE_UNAUTHORIZED, reason="Session ended")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        sub.close()


@app.websocket("/ws/incidents/{incident_id}")
async def ws_incident(websocket: WebSocket, incident_id: str):
    """Live stream of one incident's conversation/act events."""
    from .live_events import incident_channel

    claims = await _authenticate_websocket(websocket)
    if claims is None:
        return
    if not org_id_matches(await _incident_org_id(incident_id), claims["org_id"]):
        await websocket.close(code=WS_CLOSE_FORBIDDEN, reason="Incident not found")
        return
    cursor = websocket.query_params.get("cursor")
    await _stream(
        websocket,
        incident_channel(incident_id),
        cursor=cursor,
        claims=claims,
    )


@app.websocket("/ws/insights")
async def ws_insights(websocket: WebSocket):
    """Live stream of health insights visible to the ticket holder's org."""
    from .live_events import INSIGHTS_CHANNEL

    claims = await _authenticate_websocket(websocket)
    if claims is None:
        return
    org_id = claims["org_id"]
    cursor = websocket.query_params.get("cursor")
    await _stream(
        websocket,
        INSIGHTS_CHANNEL,
        event_filter=lambda event: event_visible_to_org(
            event, org_id, _incident_org_id, _cluster_org_id
        ),
        cursor=cursor,
        claims=claims,
    )


@app.websocket("/ws/incidents")
async def ws_incidents(websocket: WebSocket):
    """Live stream of incident lifecycle events (opened / status change / resolved)
    for the cluster. Lets the incidents list and overview update the instant an
    incident opens, instead of waiting for the next poll."""
    from .war_room import INCIDENTS_CHANNEL

    claims = await _authenticate_websocket(websocket)
    if claims is None:
        return
    org_id = claims["org_id"]
    cursor = websocket.query_params.get("cursor")
    await _stream(
        websocket,
        INCIDENTS_CHANNEL,
        event_filter=lambda event: event_visible_to_org(
            event, org_id, _incident_org_id, _cluster_org_id
        ),
        cursor=cursor,
        claims=claims,
    )


@app.get("/agent/metrics", dependencies=[Depends(require_internal_token)])
async def agent_metrics():
    """Graph-node runs, latency and exceptions plus tracing availability."""
    from .observability import get_recorder
    from .retrieval_metrics import get_retrieval_recorder
    from .tracing import langfuse_enabled

    summary = get_recorder().summary()
    summary["tracing"] = {
        "langfuse": langfuse_enabled(),
        "note": "Model/tool spans, tokens, cost, and routing are exported to Langfuse when enabled.",
    }
    # Call-shape only. Relevance needs labels, and production traffic has none;
    # `evals/benchmarks/retrieval_eval.py` carries the labeled half. What this does
    # catch is the failure these indexes actually have — a dead store, a tenant
    # filter that matches nothing, a re-embedded collection — all of which look
    # like "no relevant history" at the call site and are separable here.
    summary["retrieval"] = get_retrieval_recorder().summary()
    return summary

# Alert Webhook Router (receives Alertmanager webhooks)
from sre_agent.api.v1 import alerts as alerts_router
app.include_router(alerts_router.router, prefix="/api/v1")

# Analytics Router (Trend dashboard)
from sre_agent.api.v1 import analytics as analytics_router
app.include_router(analytics_router.router, prefix="/api/v1")

# Services Router (per-service RED signals)
from sre_agent.api.v1 import services as services_router
app.include_router(services_router.router, prefix="/api/v1")

# Runbooks Router (markdown corpus catalog)
from sre_agent.api.v1 import runbooks as runbooks_router
app.include_router(runbooks_router.router, prefix="/api/v1")

# Recommendations Router
from sre_agent.api.v1 import recommendations as recommendations_router
app.include_router(recommendations_router.router, prefix="/api/v1")

# Organization member management (list roster, assign roles, deactivate)
from sre_agent.api.v1 import members as members_router
app.include_router(members_router.router, prefix="/api/v1")
app.include_router(members_router.organization_router, prefix="/api/v1")

# WebSocket ticket minting (see src/sre_agent/ws_auth.py)
from sre_agent.api.v1 import ws_tickets as ws_tickets_router
app.include_router(ws_tickets_router.router, prefix="/api/v1")


# Simple request/response models
class InvocationRequest(BaseModel):
    input: Dict[str, Any]


class InvocationResponse(BaseModel):
    output: Dict[str, Any]


# Agent runtimes are tenant-bound and cached by a non-secret context fingerprint.
_runtime_cache = AgentRuntimeCache(
    max_size=int(os.getenv("AGENT_RUNTIME_CACHE_SIZE", "32"))
)

# Redis state store for pending approvals (replaces in-memory dict)
from .redis_state_store import get_state_store

state_store = get_state_store()


async def _build_runtime(context: ExecutionContext) -> RuntimeBundle:
    try:
        logger.info("Initializing SRE Agent system for cluster %s", context.cluster_id)

        from .provider_config import (
            ProviderConfigError,
            require_supported_provider,
            validate_provider_credentials,
        )

        try:
            provider = require_supported_provider(context.llm_provider)
            validate_provider_credentials(
                provider,
                api_key=context.credentials.get("llm_api_key"),
            )
        except ProviderConfigError as exc:
            logger.error("Invalid LLM provider configuration: %s", exc)
            raise

        logger.info(f"Using LLM provider: {provider}")

        # Initialize persistence using the configured checkpointer backend
        # (CHECKPOINTER_BACKEND=redis/postgres for crash-durability across API
        # restarts; falls back to an in-process MemorySaver when unset/unavailable).
        from .checkpointer import get_checkpointer
        checkpointer = await get_checkpointer()

        # The specialists and the supervisor pick their model as they are built,
        # and are then reused for every run on this runtime. Without the
        # cluster's saved settings bound here they keep the provider defaults.
        from .cluster_context import cluster_llm

        with cluster_llm(context):
            graph, tools, client = await create_multi_agent_system(
                provider,
                checkpointer=checkpointer,
                execution_context=context,
                return_client=True,
            )

        logger.info(
            "SRE Agent system initialized for cluster %s with %s tools",
            context.cluster_id,
            len(tools),
        )
        return RuntimeBundle(context, graph, tools, client)

    except Exception as e:
        from .llm_utils import LLMAccessError, LLMAuthenticationError, LLMProviderError
        from .provider_config import ProviderConfigError, SUPPORTED_PROVIDERS

        if isinstance(e, ProviderConfigError):
            logger.error(f"Provider configuration error: {e}")
            print(f"\n❌ ProviderConfigError:\n{e}")
            print(f"\n💡 Supported LLM_PROVIDER values: {', '.join(SUPPORTED_PROVIDERS)}")
        elif isinstance(e, (LLMAuthenticationError, LLMAccessError, LLMProviderError)):
            logger.error(f"LLM Provider Error: {e}")
            print(f"\n❌ {type(e).__name__}:")
            print(str(e))
            print("\n💡 Check provider credentials for your LLM_PROVIDER setting")
            print("   anthropic → ANTHROPIC_API_KEY")
        else:
            logger.error(f"Failed to initialize SRE Agent system: {e}")
        raise


async def get_agent_runtime(
    cluster_id: Optional[uuid.UUID | str] = None,
) -> RuntimeBundle:
    if cluster_id is None:
        context = require_execution_context(None)
    else:
        async with database.AsyncSessionLocal() as db:
            cluster = await db.get(models.Cluster, uuid.UUID(str(cluster_id)))
            if cluster is None:
                raise RuntimeError(f"Cluster {cluster_id} not found")
            organization = await db.get(models.Organization, cluster.org_id)
        context = ExecutionContext.from_cluster(cluster, organization=organization)
    return await _runtime_cache.get_or_create(context, _build_runtime)


async def initialize_agent(
    cluster_id: Optional[uuid.UUID | str] = None,
) -> RuntimeBundle:
    """Initialize or reuse the tenant-bound runtime for a cluster."""
    return await get_agent_runtime(cluster_id)


async def get_mcp_client(cluster_id: Optional[uuid.UUID | str] = None):
    """Return the MCP client owned by a tenant-bound runtime bundle."""
    return (await get_agent_runtime(cluster_id)).mcp_client


async def _heartbeat_reconcile_loop():
    """Ask each cluster's Prometheus whether it is there, then reclassify.

    Never fabricates ``last_heartbeat`` freshness: only an answer records a
    signal, and without one the cluster becomes degraded/stale/offline after the
    configured thresholds.
    """
    while True:
        try:
            async with database.AsyncSessionLocal() as db:
                rows = await db.execute(
                    select(models.Cluster.id, models.Cluster.prometheus_url).where(
                        models.Cluster.prometheus_url.is_not(None),
                        models.Cluster.prometheus_url != "",
                        models.Cluster.status != models.ClusterStatus.MAINTENANCE,
                    )
                )
                targets = [(row.id, row.prometheus_url) for row in rows]
            # No database connection is held while the clusters are asked.
            answered = await probe_clusters(targets) if targets else []
            async with database.AsyncSessionLocal() as db:
                for cluster_id in answered:
                    await crud.update_cluster_heartbeat(
                        db,
                        cluster_id,
                        source=HEARTBEAT_SOURCE_PROMETHEUS,
                    )
                updated = await crud.reconcile_cluster_heartbeats(db)
                if updated:
                    logger.info("Reconciled connectivity status for %s clusters", updated)
        except Exception as e:
            logger.warning(f"Heartbeat reconcile failed: {e}")
        await asyncio.sleep(probe_interval_seconds())


async def startup_event():
    """Initialize agent on startup."""
    from .provider_config import ProviderConfigError, validate_startup_config
    from .runtime_preflight import verify_runtime

    runtime_identity = verify_runtime("api")
    logger.info(
        "Runtime preflight passed: code_sha=%s fingerprint=%s files=%s",
        runtime_identity.code_sha,
        runtime_identity.fingerprint,
        runtime_identity.file_count,
    )

    try:
        provider = validate_startup_config()
        logger.info("Startup config validated: LLM_PROVIDER=%s", provider)
    except ProviderConfigError as exc:
        logger.error("Refusing to start: %s", exc)
        raise SystemExit(f"startup config invalid: {exc}") from exc

    agent_mode = os.getenv("AGENT_MODE", "standalone").lower()
    cluster_token = os.getenv("CLUSTER_TOKEN", "")

    logger.info(f"Startup: AGENT_MODE={agent_mode}, HAS_TOKEN={bool(cluster_token)}")

    # Reclassify cluster connectivity from observed evidence only — never fabricate
    # online heartbeats for every cluster.
    asyncio.create_task(_heartbeat_reconcile_loop())

    # A post-approval remediation runs in the caller's process with no durable
    # job behind it, so a restart strands its incident in the transient
    # REMEDIATION_IN_PROGRESS forever. Sweep for those and tell the on-call.
    try:
        from sre_agent.incident_reconciler import start_reconciler

        start_reconciler()
    except Exception as reconciler_err:  # pragma: no cover - never block startup
        logger.warning("Incident reconciler failed to start: %s", reconciler_err)

    # Incidents are opened by the client's own Alertmanager (their tuned SLO /
    # burn-rate / business rules) via the /alerts/webhook — Sentinel receives and
    # investigates, it does not impose platform-side fixed thresholds. There is
    # deliberately no built-in polling monitor.

    # Slack bot in the on-call channel (no-op unless Slack tokens are set).
    try:
        from sre_agent.war_room_service import run_slack_bot
        asyncio.create_task(run_slack_bot())
    except Exception as slack_err:
        logger.warning(f"Could not start Slack bot: {slack_err}")

    # Durable investigation worker (lease-backed queue; survives process loss).
    try:
        from sre_agent.job_worker import start_job_worker

        if os.getenv("JOB_WORKER_ENABLED", "true").lower() in {"1", "true", "yes"}:
            start_job_worker()
            logger.info("Durable job worker enabled")
    except Exception as worker_err:
        logger.warning(f"Could not start durable job worker: {worker_err}")

    # Initialize only a tenant-bound graph in API mode. Standalone development
    # may use the explicit local environment context.
    if cluster_token:
        logger.info("🧠 Initializing SRE Agent Graph for automated investigations...")
        async with database.AsyncSessionLocal() as db:
            cluster = await crud.get_cluster_by_token(db, cluster_token)
        if cluster is None:
            raise RuntimeError("CLUSTER_TOKEN does not identify a cluster")
        await initialize_agent(cluster.id)

        async def _edge_heartbeat_loop(cluster_id: uuid.UUID):
            while True:
                try:
                    async with database.AsyncSessionLocal() as db:
                        await crud.update_cluster_heartbeat(
                            db,
                            cluster_id,
                            source="edge",
                            reason="edge_runtime_alive",
                        )
                except Exception as e:
                    logger.warning(f"Edge heartbeat failed: {e}")
                await asyncio.sleep(60)

        asyncio.create_task(_edge_heartbeat_loop(cluster.id))
    elif agent_mode != "api":
        await initialize_agent()
    else:
        logger.info("ℹ️ Running in Control Plane mode without local AI brain.")


async def shutdown_event():
    try:
        from sre_agent.job_worker import stop_job_worker

        await stop_job_worker()
    except Exception as worker_err:
        logger.warning(f"Durable job worker shutdown failed: {worker_err}")
    try:
        from sre_agent.incident_reconciler import stop_reconciler

        await stop_reconciler()
    except Exception as reconciler_err:
        logger.warning(f"Incident reconciler shutdown failed: {reconciler_err}")
    await _runtime_cache.close_all()


@app.post(
    "/invocations",
    response_model=InvocationResponse,
    dependencies=[Depends(require_internal_token)],
)
async def invoke_agent(request: InvocationRequest):
    """Main agent invocation endpoint."""
    logger.info("Received invocation request")

    try:
        runtime = await initialize_agent(request.input.get("cluster_id"))
        agent_graph, tools = runtime.graph, runtime.tools

        from .cluster_context import bind_cluster_llm
        bind_cluster_llm(runtime.context)

        # Extract user prompt
        user_prompt = request.input.get("prompt", "")
        if not user_prompt:
            raise HTTPException(
                status_code=400,
                detail="No prompt found in input. Please provide a 'prompt' key in the input.",
            )

        logger.info(f"Processing query: {user_prompt}")

        # Extract session_id and user_id from request
        session_id = request.input.get("session_id", "")
        user_id = request.input.get("user_id", "default_user")

        logger.info(f"Session ID: {session_id}, User ID: {user_id}")

        # Create initial state exactly like the CLI does
        initial_state: AgentState = {
            "messages": [HumanMessage(content=user_prompt)],
            "next": "supervisor",
            "agent_results": {},
            "current_query": user_prompt,
            "metadata": {
                "cluster_id": runtime.context.cluster_id,
                "cluster_namespace": runtime.context.namespace,
                "cluster_environment": runtime.context.environment,
            },
            "requires_collaboration": False,
            "agents_invoked": [],
            "final_response": None,
            "auto_approve_plan": True,  # Always auto-approve plans in runtime mode
            "session_id": session_id,  # Required for memory retrieval
            "user_id": user_id,  # Required for user personalization
        }

        # Process through the agent graph exactly like the CLI
        final_response = ""

        logger.info("Starting agent graph execution")

        from .checkpointer import thread_config, thread_id_from_state
        from . import tracing

        org_langfuse = runtime.context.org_langfuse_credentials()
        graph_config = thread_config(
            thread_id_from_state(initial_state),
            {
                "metadata": tracing.trace_attributes(
                    "answer-sre-query",
                    context=runtime.context,
                    session_id=session_id or None,
                    user_id=user_id,
                    trigger="api",
                ),
            },
            org_langfuse=org_langfuse,
        )
        async with tracing.trace_run(
            "answer-sre-query",
            org_langfuse=org_langfuse,
            input={"prompt": user_prompt},
            metadata={"session_id": session_id} if session_id else None,
        ) as traced_run:
            async for event in agent_graph.astream(
                initial_state,
                config=graph_config,
            ):
                for node_name, node_output in event.items():
                    logger.info(f"Processing node: {node_name}")

                    # Log key events from each node
                    if node_name == "supervisor":
                        next_agent = node_output.get("next", "")
                        metadata = node_output.get("metadata", {})
                        logger.info(f"Supervisor routing to: {next_agent}")
                        if metadata.get("routing_reasoning"):
                            logger.info(
                                f"Routing reasoning: {metadata['routing_reasoning']}"
                            )

                    elif node_name in [
                        "evidence_team",
                        "kubernetes_agent",
                        "logs_agent",
                        "metrics_agent",
                        "runbooks_agent",
                    ]:
                        agent_results = node_output.get("agent_results", {})
                        logger.info(f"{node_name} completed with results")

                    # Capture final response from aggregate node
                    elif node_name == "aggregate":
                        final_response = node_output.get("final_response", "")
                        logger.info("Aggregate node completed, final response captured")

            traced_run.set_output({"answer": final_response})

        if not final_response:
            logger.warning("No final response received from agent graph")
            final_response = (
                "I encountered an issue processing your request. Please try again."
            )
        else:
            logger.info(f"Final response length: {len(final_response)} characters")

        # Simple response format
        response_data = {
            "message": final_response,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "model": SREConstants.app.agent_model_name,
        }

        logger.info("Successfully processed agent request")
        logger.info("Returning invocation response")
        return InvocationResponse(output=response_data)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Agent processing failed: {e}")
        logger.exception("Full exception details:")
        raise HTTPException(
            status_code=500, detail=f"Agent processing failed: {str(e)}"
        )


@app.api_route("/ping", methods=["GET", "HEAD"])
async def ping():
    """Health check endpoint (GET/HEAD for Docker healthchecks)."""
    return {"status": "healthy"}





@app.get("/agent/state", dependencies=[Depends(require_internal_token)])
async def get_agent_state():
    """
    Get current agent state including thought traces and pending approvals.
    
    Returns:
        - Active investigations with thought traces
        - Pending approvals
        - Cluster health status
        - Active alerts count
    """
    try:
        pending_approvals = []
        active_investigations = []

        # Scan Redis for active sessions
        if state_store.is_available():
            try:
                keys = state_store.redis_client.keys("sre_agent:session:*")
                for key in keys:
                    session_id = key.decode().split(":")[-1] if isinstance(key, bytes) else key.split(":")[-1]
                    data = state_store.get(session_id)
                    if data:
                        if data.get("approval_required"):
                            pending_approvals.append({
                                "session_id": session_id,
                                "plan": data.get("remediation_plan"),
                                "status": data.get("status"),
                            })
                        if data.get("status") in ("RUNNING", "INVESTIGATING"):
                            active_investigations.append({
                                "session_id": session_id,
                                "current_node": data.get("current_node"),
                                "status": data.get("status"),
                            })
            except Exception as e:
                logger.warning(f"Error scanning Redis for sessions: {e}")

        # Query cluster health from database
        cluster_health = "unknown"
        active_alerts = 0
        try:
            from backend.database import AsyncSessionLocal
            async with AsyncSessionLocal() as db:
                from sqlalchemy.future import select
                result = await db.execute(select(models.Cluster))
                clusters = result.scalars().all()
                if clusters:
                    online = sum(1 for c in clusters if c.status == models.ClusterStatus.ONLINE)
                    total = len(clusters)
                    cluster_health = "healthy" if online == total else (
                        "degraded" if online > 0 else "offline"
                    )
                    # Count pending/running jobs as proxy for active alerts
                    from backend import crud
                    for cluster in clusters:
                        pending = await crud.get_pending_job_for_cluster(db, cluster.id)
                        if pending:
                            active_alerts += 1
                else:
                    cluster_health = "no_clusters"
        except Exception as e:
            logger.warning(f"Error querying cluster health: {e}")

        return {
            "pending_approvals": pending_approvals,
            "active_investigations": active_investigations,
            "cluster_health": cluster_health,
            "active_alerts": active_alerts,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except Exception as e:
        logger.error(f"Error getting agent state: {e}")
        return {
            "pending_approvals": [],
            "active_investigations": [],
            "cluster_health": "unknown",
            "active_alerts": 0,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "error": str(e)
        }


@app.get("/agent/state/{session_id}", dependencies=[Depends(require_internal_token)])
async def get_agent_state_by_session(session_id: str):
    """
    Get live agent state, including running logs and approval status.
    """
    try:
        data = state_store.get(session_id)
        if not data:
            return {"status": "NOT_FOUND", "logs": []}
            
        # Fetch logs from atomic list
        logs = state_store.get_logs(session_id)
            
        return {
            "session_id": session_id,
            "status": data.get("status", "UNKNOWN"),
            "logs": logs,
            "current_node": data.get("current_node"),
            "approval_required": data.get("approval_required", False),
            "remediation_plan": data.get("remediation_plan"),
            "final_response": data.get("final_response"),
            "verification_result": data.get("verification_result"),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    except Exception as e:
        logger.error(f"Error getting session state {session_id}: {e}")
        return {"status": "ERROR", "error": str(e)}


@app.post("/approve/{session_id}", dependencies=[Depends(require_internal_token)])
async def approve_remediation(session_id: str):
    """
    Human approval endpoint for remediation plans.
    
    Sets approval_status = APPROVED and resumes graph execution.
    
    Args:
        session_id: Session ID of the pending remediation
        
    Returns:
        Status of approval and resumed execution
    """
    logger.info(f"Received approval request for session: {session_id}")

    # Get pending state from Redis
    pending_data = state_store.get(session_id)
    if not pending_data:
        raise HTTPException(
            status_code=404,
            detail=f"No pending remediation found for session_id: {session_id}",
        )

    current_state = pending_data.get("state")

    if not current_state:
        raise HTTPException(
            status_code=400,
            detail="Invalid pending state - state data missing",
        )

    # Update approval status
    current_state["approval_status"] = "APPROVED"
    current_state["next"] = "aggregate"  # Resume at aggregate node

    logger.info(f"✅ Approval granted for session {session_id}, resuming execution")

    # Remove from Redis
    state_store.delete(session_id)

    # Resume graph execution from aggregate node
    from fastapi import BackgroundTasks
    # We can't easily spawn a background task from here without passing BackgroundTasks object
    # For now, we'll keep approval synchronous-ish but the graph execution helps
    # Ideally this would also be async converted
    try:
        cluster_id = (current_state.get("metadata") or {}).get("cluster_id")
        runtime = await initialize_agent(cluster_id)
        agent_graph, tools = runtime.graph, runtime.tools

        from .cluster_context import bind_cluster_llm
        bind_cluster_llm(runtime.context)

        # Ensure we have all required state fields
        from .agent_state import AgentState
        from langchain_core.messages import HumanMessage
        
        # Ensure messages exist
        if "messages" not in current_state or not current_state["messages"]:
            current_state["messages"] = [
                HumanMessage(content="Remediation plan approved, resuming execution")
            ]
        
        if "metadata" not in current_state:
            current_state["metadata"] = {}

        final_response = ""
        execution_results = None
        verification_result = None
        
        from .checkpointer import thread_config, thread_id_from_state
        from . import tracing

        org_langfuse = runtime.context.org_langfuse_credentials()
        graph_config = thread_config(
            thread_id_from_state(current_state),
            {
                "metadata": tracing.trace_attributes(
                    "resume-remediation",
                    context=runtime.context,
                    session_id=str(current_state.get("incident_id") or session_id),
                    trigger="local-approval",
                    tags=["mode:local"],
                    metadata={"session_id": session_id},
                ),
            },
            org_langfuse=org_langfuse,
        )
        async with tracing.trace_run(
            "resume-remediation",
            org_langfuse=org_langfuse,
            input={
                "approved_plan": current_state.get("remediation_plan"),
                "session_id": session_id,
            },
            metadata={"session_id": session_id},
        ) as traced_run:
            async for event in agent_graph.astream(
                current_state,
                config=graph_config,
            ):
                for node_name, node_output in event.items():
                    logger.info(f"Resuming execution - Processing node: {node_name}")
                    # ... (rest of logic) ...
                    # Capture final response
                    if node_name == "aggregate":
                        final_response = node_output.get("final_response", "")
                        logger.info("Resumed execution completed")

            traced_run.set_output({"summary": final_response})

        return {
            "status": "approved",
            "message": "Remediation plan approved and execution completed",
            "final_response": final_response,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    except Exception as e:
        logger.error(f"Failed to resume execution after approval: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Failed to resume execution: {str(e)}",
        )


async def run_graph_background(
    session_id: str, 
    initial_state: Dict[str, Any], 
    alert_name: str
):
    """
    Background task to run the agent graph and update Redis state.
    """
    logger.info(f"▶️ Starting background graph execution for session: {session_id}")
    
    try:
        cluster_id = (initial_state.get("metadata") or {}).get("cluster_id")
        runtime = await initialize_agent(cluster_id)
        agent_graph = runtime.graph

        from .cluster_context import bind_cluster_llm
        bind_cluster_llm(runtime.context)
        # Initial status update
        state_store.set(session_id, {
            "status": "RUNNING",
            # "logs" field removed
            "current_node": "start",
            "approval_required": False,
            "timestamp": datetime.now(timezone.utc).isoformat()
        })
        
        initial_state = await _maybe_compact(initial_state)
        current_execution_state = initial_state
        # Log initial message to Redis list
        state_store.append_log(session_id, f"[{datetime.now(timezone.utc).isoformat()}] Investigation started...")
        
        # Instantiate callback handler
        from .callbacks import RedisLogCallbackHandler
        callback_handler = RedisLogCallbackHandler(session_id)
        
        from .checkpointer import thread_config, thread_id_from_state
        from . import tracing

        org_langfuse = runtime.context.org_langfuse_credentials()
        alert_context = initial_state.get("alert_context")
        # Same trace name as the SaaS path — it is the same operation, and a
        # name that varied by deployment mode would split every dashboard and
        # evaluator in two. The mode is a tag instead, so it stays filterable.
        graph_config = thread_config(
            thread_id_from_state(initial_state),
            {
                "callbacks": [callback_handler],
                "metadata": tracing.trace_attributes(
                    "investigate-incident",
                    context=runtime.context,
                    session_id=str(initial_state.get("incident_id") or session_id),
                    user_id=initial_state.get("user_id"),
                    trigger="alert",
                    tags=["mode:local"],
                    metadata={"session_id": session_id, "alert_name": alert_name},
                ),
            },
            org_langfuse=org_langfuse,
        )
        async with tracing.trace_run(
            "investigate-incident",
            org_langfuse=org_langfuse,
            input={
                "alert": alert_name,
                "labels": dict(getattr(alert_context, "labels", None) or {}),
                "annotations": dict(getattr(alert_context, "annotations", None) or {}),
            },
            metadata={"session_id": session_id},
        ) as traced_run:
            async for event in agent_graph.astream(
                initial_state,
                config=graph_config,
            ):
                for node_name, node_output in event.items():
                    logger.info(f"Background processing node: {node_name}")

                    # Add log entry
                    log_entry = f"[{datetime.now(timezone.utc).isoformat()}] Step completed: {node_name}"
                    state_store.append_log(session_id, log_entry)

                    # Merge state — guard against None node_output (failed nodes)
                    if node_output is not None and isinstance(node_output, dict):
                        current_execution_state = {**current_execution_state, **node_output}
                    elif node_output is not None:
                        import logging; logging.getLogger(__name__).warning(f"Node returned non-dict: {type(node_output)} — skipping")

                    # Update Redis State (only structural state, not logs)
                    update_data = {
                        "status": "RUNNING",
                        # "logs" field removed in favor of atomic list
                        "current_node": node_name,
                        "approval_required": False,
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        # Store partial state in case of pause
                        "state": current_execution_state
                    }

                    state_store.set(session_id, update_data, ttl=3600)

            traced_run.set_output(
                {
                    "summary": current_execution_state.get("final_response"),
                    "agents_invoked": current_execution_state.get("agents_invoked"),
                }
            )

        # Completion
        final_response = current_execution_state.get("final_response", "Investigation completed.")
        state_store.append_log(session_id, f"[{datetime.now(timezone.utc).isoformat()}] ✅ Investigation Complete")
        
        state_store.set(session_id, {
            "status": "COMPLETED",
            "current_node": "end",
            "approval_required": False,
            "final_response": final_response,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "verification_result": current_execution_state.get("verification_result")
        }, ttl=3600)
        
        logger.info(f"Background execution completed: {session_id}")

    except Exception as e:
        logger.error(f"Background execution failed: {e}")
        state_store.append_log(session_id, f"[{datetime.now(timezone.utc).isoformat()}] ❌ Error: {str(e)}")
        state_store.set(session_id, {
            "status": "ERROR",
            "error": str(e)
        })



async def _maybe_compact(state: Dict[str, Any]) -> Dict[str, Any]:
    """Compact the input message history before invoking the graph when it's over
    the token budget (keeps recent turns + one summary). Safe: operates on the
    input state before the reducer runs, and only triggers above the budget."""
    from sre_agent.context_compaction import (
        compact_state_messages,
        fit_to_budget,
        hard_input_ceiling_tokens,
        make_llm_summarizer,
        messages_tokens,
        should_compact,
    )

    try:
        if should_compact(state.get("messages", [])):
            from sre_agent.model_router import TaskType, route_llm

            llm = route_llm(
                TaskType.NARRATION,
                use_fallback=False,
                router_enabled=(state.get("metadata") or {}).get("llm_router_enabled"),
            )
            new_msgs, did = await compact_state_messages(state, make_llm_summarizer(llm))
            if did:
                state["messages"] = new_msgs
    except Exception as e:
        logger.warning(f"context compaction skipped (non-fatal): {e}")

    # Deterministic backstop. Summarization needs a model call, so it is exactly
    # the thing that fails when the provider is degraded — and "skipped
    # (non-fatal)" above would then hand an over-window history straight to that
    # same provider, turning a recoverable blip into a dead run. This pass needs
    # no LLM and cannot leave the history over the hard input ceiling.
    try:
        ceiling = hard_input_ceiling_tokens()
        messages = state.get("messages", [])
        if messages and messages_tokens(messages) > ceiling:
            fitted, report = fit_to_budget(messages, ceiling)
            state["messages"] = fitted
            logger.warning(
                "context exceeded the input ceiling before the run; fitted "
                f"{report.before_tokens} → {report.after_tokens} tokens "
                f"({report.dropped_messages} message(s) elided, "
                f"{report.truncated_results} tool result(s) truncated)"
            )
    except Exception as e:
        logger.warning(f"context ceiling enforcement skipped (non-fatal): {e}")
    return state


async def run_graph_background_saas(
    incident_id: uuid.UUID,
    cluster_id: uuid.UUID,
    alert_name: str,
    job_id: Optional[uuid.UUID] = None,
    alert_labels: Optional[Dict[str, str]] = None,
    alert_annotations: Optional[Dict[str, str]] = None,
    alert_starts_at: Optional[str] = None,
    alert_severity: str = "warning",
    organization_id: Optional[str] = None,
    admission_owner: Optional[str] = None,
):
    """Fail-closed concurrency entry point: reserve an admission lease or raise.

    Never continues without a reserved slot after the wait budget. Callers that
    enqueue durable jobs should leave the job queued/retryable when this raises
    ``AtCapacityError``.
    """
    from sre_agent.concurrency import AtCapacityError, get_admission_controller

    admission = get_admission_controller()
    sid = str(incident_id)
    owner = admission_owner or f"runtime:{sid}"
    org = organization_id or "default"

    # Resolve org from cluster when not provided.
    if organization_id is None:
        try:
            async with database.AsyncSessionLocal() as db:
                cluster = await crud.get_cluster_by_id(db, cluster_id)
                if cluster is not None and getattr(cluster, "org_id", None):
                    org = str(cluster.org_id)
        except Exception as org_err:
            logger.debug("admission org lookup failed: %s", org_err)

    lease = await admission.async_acquire_or_fail(
        sid,
        organization_id=org,
        owner=owner,
    )
    logger.info(
        "Admission lease acquired for %s owner=%s capacity_stats=%s",
        sid,
        lease.owner,
        admission.stats(organization_id=org),
    )
    try:
        return await _run_graph_impl(
            incident_id,
            cluster_id,
            alert_name,
            job_id,
            alert_labels,
            alert_annotations,
            alert_starts_at,
            alert_severity,
            # The queue's worker id, not the admission fallback: this is
            # compared against `jobs.lease_owner`, and `runtime:<sid>` would
            # never match one. None here means nobody leased this run.
            job_owner=admission_owner,
        )
    finally:
        try:
            admission.release(sid, owner=owner)
        except AtCapacityError as release_err:
            logger.warning("admission release skipped: %s", release_err)


# Investigation triggers nobody chose. `alertmanager_webhook` is the alert
# pipeline; `durable_queue` is `enqueue_and_kick`'s default, which is what a
# caller that never said gets. Anything else — `manual_trigger` from the
# dashboard, `slack` from a thread reply — is a person asking for the work on
# purpose, and stays allowed even on a resolved incident.
_AUTOMATIC_INVESTIGATION_TRIGGERS = frozenset(
    {"alertmanager_webhook", "durable_queue"}
)


def _investigation_trigger(job_row: Any) -> str:
    """What asked for this investigation, per the job's own payload.

    Unreadable or absent means automatic: the alert pipeline is the
    overwhelming majority of jobs, and a run with no recorded requester is
    exactly the kind this guard is here to stop.
    """
    if job_row is None:
        return "durable_queue"
    payload = getattr(job_row, "payload", None)
    if isinstance(payload, str):
        try:
            payload = json.loads(payload or "{}")
        except ValueError:
            return "durable_queue"
    if not isinstance(payload, dict):
        return "durable_queue"
    return str(payload.get("triggered_by") or "durable_queue")


def _raise_if_spend_refused(*, root_trace_id: Any, incident_id: Any) -> None:
    """End the run if any of its model calls was refused by the spend rails.

    Called between graph steps. A node that catches every exception also
    catches a spend refusal and carries on as if the model had answered
    badly; the refusal still ends the run, before the next node can spend or
    act on a half-finished diagnosis.
    """
    refusal = take_spend_refusal(root_trace_id=root_trace_id, incident_id=str(incident_id))
    if refusal is not None:
        raise refusal


def _spend_refusal_behind(
    error: BaseException, *, root_trace_id: Any, incident_id: Any
) -> Optional[SpendRefused]:
    """The spend refusal that ended this run, if one did.

    It arrives as itself or, when a node caught it, as whatever that node
    raised next; either way the refusal is the cause.
    """
    recorded = take_spend_refusal(root_trace_id=root_trace_id, incident_id=str(incident_id))
    return error if isinstance(error, SpendRefused) else recorded


async def record_investigation_job_failure(
    db: Any, job_id: uuid.UUID, error_detail: str, *, retryable: bool = True
) -> bool:
    """Record a dead investigation on its job row. Returns: is this terminal?

    Terminal means the on-call has to be told in Slack. A job `fail_job()`
    returned to PENDING gets another attempt and says nothing yet; a
    dead-lettered or hard-failed one is the end of the line. ``retryable=False``
    (a spend refusal) makes it the end of the line at once.

    Two ways to bypass the retry machinery have been found here, both of which
    hard-wrote FAILED over a row the queue had already decided to retry:

    1. Deciding on `job_row.lease_owner` instead of on what `fail_job()`
       returned. `fail_job()` selects the same row in this same session, so it
       hands back the identity-mapped object the caller is holding and nulls
       `lease_owner` on it — re-reading that attribute after a *successful*
       call always looked like "no lease". Live on 2026-09-14: five
       investigations died on a transient provider error at `attempt_count=1`
       of 3 and not one was retried.
    2. The fallback write itself. No lease can also mean the lease reaper got
       there first, and it returns an expired RUNNING job to PENDING for
       another attempt. So the write is conditional on the row still being
       RUNNING, and if it is not, the row's own status decides what is said.
    """
    from . import self_slis
    from .job_store import DurableJobError, fail_job

    job_row = await db.get(models.Job, job_id)

    failed_job = None
    if job_row is not None and job_row.lease_owner:
        try:
            failed_job = await fail_job(
                db,
                job_id,
                worker_id=job_row.lease_owner,
                error=error_detail,
                retryable=retryable,
            )
        except DurableJobError as fail_job_error:
            logger.warning(
                "fail_job() could not update job %s (%s); falling back to "
                "direct status write",
                job_id,
                fail_job_error,
            )

    if failed_job is not None:
        return failed_job.status != JobStatus.PENDING

    update_result = await db.execute(
        models.Job.__table__
        .update()
        .where(models.Job.id == job_id, models.Job.status == JobStatus.RUNNING)
        .values(
            status=JobStatus.FAILED,
            completed_at=datetime.now(timezone.utc),
            result=error_detail,
        )
    )
    await db.commit()
    if update_result.rowcount:
        self_slis.investigation_finished(JobStatus.FAILED)
        return True

    if job_row is not None:
        try:
            await db.refresh(job_row)
        except Exception:  # pragma: no cover - the row is gone
            job_row = None
    current_status = getattr(job_row, "status", None)
    logger.warning(
        "Job %s was already %s when its run failed; left as-is rather than "
        "overwritten with FAILED",
        job_id,
        getattr(current_status, "value", current_status),
    )
    return current_status != JobStatus.PENDING


async def record_investigation_job_success(
    db: Any,
    job_id: uuid.UUID,
    *,
    worker_id: Optional[str],
    status: Any,
    result_json: str,
    now: Optional[datetime] = None,
) -> bool:
    """Write the terminal row for a run that finished. Returns: did it stick?

    The mirror of `record_investigation_job_failure`, and the other half of an
    invariant only the failure half was keeping: a terminal job row belongs to
    whoever still holds the lease. `job_store.complete_job` says that by
    raising. This says it with a WHERE, because the runtime owns the
    successful transition on purpose -- it is the only place holding the
    incident status, the verification outcome, the trace summary and the
    dashboard payload, and it writes them inside the incident's own
    transaction. Deciding ownership in Python first would mean re-reading a
    row another worker may already have taken.

    Every predicate is reachable:

    * still RUNNING -- a lease that lapses mid-run (a paused container, a DB
      blip, an event loop starved by a long model call) is returned to PENDING
      by `reclaim_expired_leases`, and PENDING is the queue having already
      granted another attempt. Stamping COMPLETED over that is the same retry
      bypass `record_investigation_job_failure` documents two live cases of.
    * still ours -- once the row is back on the queue another worker claims it
      and sets *itself* RUNNING, so a status check alone would let this run's
      late write land on that run's row. The second worker's own `fail_job`
      then finds a row it no longer owns, raises, and `_execute_and_finalize`
      swallows it, which is how a duplicate paid investigation leaves no trace.
    * no cancel pending -- `cancel_incident_investigations` deliberately only
      sets the flag on a RUNNING job and leaves the terminal write to the
      worker's failure path, which turns it into CANCELLED. A COMPLETED stamp
      arriving first strands the flag for good, because `fail_job` cannot
      reach a row that is no longer RUNNING.

    `worker_id` is None for runs nobody leased -- the quarantined entry point,
    a direct call from a test. Those still may not overwrite a row the queue
    has already decided, so they keep the other two predicates.

    Does not commit. The caller is mid-transaction with the incident write and
    the two land together or not at all.
    """
    guards = [
        models.Job.id == job_id,
        models.Job.status == JobStatus.RUNNING,
        models.Job.cancel_requested_at.is_(None),
    ]
    if worker_id:
        guards.append(models.Job.lease_owner == worker_id)

    written = await db.execute(
        models.Job.__table__
        .update()
        .where(*guards)
        .values(
            status=status,
            completed_at=now or datetime.now(timezone.utc),
            result=result_json,
        )
    )
    return bool(written.rowcount)


async def report_investigation_success(db: Any, job_id: uuid.UUID, status: Any) -> None:
    """Count a committed COMPLETED or DEGRADED row, timed from its enqueue.

    Both timestamps are read back from the row, so the SLI times exactly what
    the job history shows. Never raises: the diagnosis is already delivered.
    """
    from . import self_slis

    try:
        row = (
            await db.execute(
                select(models.Job.created_at, models.Job.completed_at).where(
                    models.Job.id == job_id
                )
            )
        ).first()
    except Exception:  # noqa: BLE001 - timing is lost, the outcome is not
        logger.warning("Could not read job %s back to time it", job_id, exc_info=True)
        row = None
    self_slis.investigation_finished(
        status,
        enqueued_at=row.created_at if row is not None else None,
        finished_at=row.completed_at if row is not None else None,
    )


async def _run_graph_impl(
    incident_id: uuid.UUID,
    cluster_id: uuid.UUID,
    alert_name: str,
    job_id: Optional[uuid.UUID] = None,
    alert_labels: Optional[Dict[str, str]] = None,
    alert_annotations: Optional[Dict[str, str]] = None,
    alert_starts_at: Optional[str] = None,
    alert_severity: str = "warning",
    job_owner: Optional[str] = None,
):
    """SaaS-aware background execution that writes the full timeline to Postgres.

    The optional alert_* parameters carry the original Alertmanager payload
    (labels, annotations, time window) so the supervisor and specialists can
    use the alert's actual label values in their tool queries and surface its
    label hints (reason=, error_type=, query=, endpoint=, ...) in the final
    synthesis. When the caller doesn't have them, we best-effort reconstruct
    them from the incident record's description.
    """
    # Use incident ID as session ID for internal state
    session_id = str(incident_id)
    logger.info(f"▶️ Starting SaaS background graph execution for incident: {incident_id} (Job: {job_id})")

    # Backstop: never (re)start an *automatic* investigation for an
    # already-resolved incident. Resolution now cancels in-flight
    # investigations, but that is a handler and this is the write it protects
    # against: the status update below sets INVESTIGATING, so a run that
    # starts after a resolve — a retry claimed from the queue, or a race with
    # the resolve itself — drags the incident back open. Live on 2026-09-14
    # incident bb5d557e cleared at 17:11:15 and came back `investigating`
    # with `resolved_at` still stamped.
    #
    # Work a person asked for is deliberately exempt. Someone replying in the
    # thread of a resolved incident has chosen to reopen it, and Slack is the
    # only channel this product has — refusing that request in a timeline
    # event nobody reads would be the same silence this guard exists to stop.
    # Only `_AUTOMATIC_INVESTIGATION_TRIGGERS` are refused.
    #
    # Placed above the war-room and lifecycle publishes on purpose: a
    # run that will not happen should not announce itself first.
    async with database.AsyncSessionLocal() as db:
        existing_incident = await db.get(models.Incident, incident_id)
        existing_status = getattr(
            getattr(existing_incident, "status", None), "value", None
        ) or getattr(existing_incident, "status", None)
        triggered_by = _investigation_trigger(
            await db.get(models.Job, job_id) if job_id else None
        )
        if (
            existing_status == IncidentStatus.RESOLVED.value
            and triggered_by in _AUTOMATIC_INVESTIGATION_TRIGGERS
        ):
            logger.info(
                "⏹️ Incident %s is already resolved; not starting investigation "
                "(job %s)",
                incident_id,
                job_id,
            )
            try:
                await crud.create_incident_timeline_event(
                    db,
                    incident_id,
                    event_type="investigation_cancelled",
                    speaker_role="system",
                    title="Investigation not started",
                    content=(
                        "This incident was already resolved, so the "
                        f"investigation of `{alert_name}` was not started. "
                        "Nothing further will be asked of the on-call for it."
                    ),
                    payload={
                        "source": "runtime",
                        "job_id": str(job_id) if job_id else None,
                        "reason": "incident_already_resolved",
                    },
                )
            except Exception as timeline_error:
                logger.warning(
                    "Failed to persist investigation-cancelled event for %s: %s",
                    incident_id,
                    timeline_error,
                )
            if job_id:
                # Stamp the cancel flag and hand the job back to the worker's
                # own failure path, which reads that flag and records
                # CANCELLED without consuming a retry. Finalising the row here
                # instead would make the worker's `complete_job` fail on an
                # unowned lease and report this as a lost lease.
                from .durable_jobs import DurableJobError

                await db.execute(
                    models.Job.__table__.update()
                    .where(
                        models.Job.id == job_id,
                        models.Job.cancel_requested_at.is_(None),
                    )
                    .values(cancel_requested_at=datetime.now(timezone.utc))
                )
                await db.commit()
                raise DurableJobError(
                    f"incident {incident_id} is already resolved; "
                    "investigation not started"
                )
            return

    # Mirror this incident into a Slack war-room thread (no-op unless Slack is
    # configured). Fire-and-forget; never blocks or breaks the investigation.
    try:
        from sre_agent.war_room_service import maybe_open_war_room
        asyncio.create_task(maybe_open_war_room(session_id, str(cluster_id), alert_name))
    except Exception as war_err:
        logger.debug(f"war-room start skipped: {war_err}")

    # Durable lifecycle publish so multi-replica dashboards/Slack resume from
    # the shared bus rather than process-local memory.
    org_id_for_bus: Optional[str] = None
    try:
        org_id_for_bus = str(await _cluster_org_id(cluster_id) or "") or None
        from .live_events import publish_lifecycle_event

        await publish_lifecycle_event(
            "opened",
            incident_id=str(incident_id),
            alert_name=alert_name,
            summary=f"Investigating alert: {alert_name}",
            org_id=org_id_for_bus,
            cluster_id=str(cluster_id),
        )
    except Exception as bus_err:
        logger.debug(f"incident-open publish skipped: {bus_err}")

    # Update Incident Status to INVESTIGATING and Job to RUNNING
    async with database.AsyncSessionLocal() as db:
        # Update Incident. `resolved_at` is written alongside the status, not
        # left as it was: a person can reopen a resolved incident by asking
        # for work in its thread, and a row reading `investigating` while
        # still carrying a `resolved_at` is the contradiction that made #28
        # hard to see. `resolved_at_for_status` is the one place that decides
        # which of the two the row gets, in both directions.
        stmt_inc = (
            models.Incident.__table__
            .update()
            .where(models.Incident.id == incident_id)
            .values(
                status=IncidentStatus.INVESTIGATING,
                resolved_at=resolved_at_for_status(
                    IncidentStatus.INVESTIGATING, datetime.now(timezone.utc)
                ),
            )
        )
        await db.execute(stmt_inc)

        # Update Job if provided
        if job_id:
            from backend.models import JobStatus
            stmt_job = (
                models.Job.__table__
                .update()
                .where(models.Job.id == job_id)
                .values(
                    status=JobStatus.RUNNING,
                    started_at=datetime.now(timezone.utc),
                    logs=f"[{datetime.now(timezone.utc).isoformat()}] Agent investigation started.\n"
                )
            )
            await db.execute(stmt_job)

        await db.commit()

    runtime = None
    root_trace_id = None
    llm_tokens = None
    # Keep a safe empty value for startup failures that happen before the
    # graph state is built. Once specialists run, this becomes the source of
    # their durable context-fitting telemetry on both success and failure.
    current_execution_state: Dict[str, Any] = {}
    try:
        runtime = await initialize_agent(cluster_id)
        agent_graph, tools = runtime.graph, runtime.tools

        # Bind the cluster's real decrypted API key, chosen model and endpoint
        # for this task, so every call route_llm() makes uses them. Task-local
        # via contextvars (never placed into AgentState/metadata, which the
        # checkpointer persists to Postgres/Redis) and reset in the finally below.
        from .cluster_context import bind_cluster_llm
        llm_tokens = bind_cluster_llm(runtime.context)
        
        # Initialize State
        from .agent_state import AgentState, AlertContext
        from langchain_core.messages import HumanMessage

        # Build the alert context — the single most important piece of data
        # the agents need. Without it specialists query with hardcoded labels
        # and the supervisor blames "missing metrics" instead of the actual
        # symptom in the alert payload.
        effective_labels: Dict[str, str] = dict(alert_labels or {})
        effective_annotations: Dict[str, str] = dict(alert_annotations or {})

        # If the caller didn't pre-pass the alert payload (e.g. legacy
        # invocation), fall back to parsing it out of the incident record.
        if not effective_labels or not effective_annotations.get("description"):
            try:
                async with database.AsyncSessionLocal() as db:
                    incident_row = await db.get(models.Incident, incident_id)
                if incident_row and incident_row.description:
                    desc_text = incident_row.description
                    if not effective_labels:
                        try:
                            import re as _re
                            match = _re.search(r"Labels:\s*(\{.*\})", desc_text, _re.DOTALL)
                            if match:
                                effective_labels = json.loads(match.group(1))
                        except Exception:
                            pass
                    if not effective_annotations.get("description"):
                        # The leading paragraphs of the description are the
                        # alert's summary + description text.
                        body = desc_text.split("Labels:")[0].strip()
                        if body:
                            parts = body.split("\n\n", 1)
                            effective_annotations.setdefault("summary", parts[0].strip())
                            if len(parts) > 1:
                                effective_annotations.setdefault(
                                    "description", parts[1].strip()
                                )
            except Exception as load_err:
                logger.debug(f"Could not enrich alert context from incident: {load_err}")

        # Normalise severity to AlertContext's allowed values.
        normalised_severity = (alert_severity or "warning").lower()
        if normalised_severity in {"critical", "high"}:
            normalised_severity = "critical"
        elif normalised_severity in {"info", "low"}:
            normalised_severity = "info"
        else:
            normalised_severity = "warning"

        # Attach the operator's runbook before the graph starts. This path
        # builds AlertContext straight from the incident row and never runs
        # ContextBuilder, so the runbook was reaching the agent only in local
        # fallback mode — i.e. never in production. Without it every
        # specialist opens with open-ended discovery and re-derives, from raw
        # evidence, a procedure somebody already wrote down.
        if not effective_annotations.get("runbook_context"):
            try:
                from .context_builder import resolve_runbook_context

                runbook_context = await resolve_runbook_context(
                    tools,
                    alert_name=alert_name,
                    severity=normalised_severity,
                    labels=effective_labels,
                )
                if runbook_context:
                    effective_annotations["runbook_context"] = runbook_context
            except Exception as runbook_err:
                # A missing runbook degrades the investigation; an exception
                # here would cancel it.
                logger.warning(f"Runbook enrichment skipped: {runbook_err}")

        # The rule's own condition, so a runbook threshold is never mistaken
        # for the one that fired the alert. Same degrade-don't-raise contract.
        if not effective_annotations.get("alert_rule"):
            try:
                from .context_builder import resolve_alert_rule

                alert_rule = await resolve_alert_rule(
                    tools, alert_name=alert_name, labels=effective_labels
                )
                if alert_rule:
                    effective_annotations["alert_rule"] = alert_rule
            except Exception as rule_err:
                logger.warning(f"Alert rule enrichment skipped: {rule_err}")

        try:
            built_alert_context = AlertContext(
                alert_name=alert_name,
                severity=normalised_severity,
                labels=effective_labels,
                annotations=effective_annotations,
                starts_at=alert_starts_at,
            )
        except Exception as build_err:
            logger.warning(f"AlertContext build failed, using minimal stub: {build_err}")
            built_alert_context = AlertContext(
                alert_name=alert_name,
                severity="warning",
                labels=effective_labels,
                annotations=effective_annotations,
                starts_at=alert_starts_at,
            )

        if job_id is None:
            raise RuntimeError(
                "incident investigations require a persisted job for run provenance"
            )

        # A01: establish immutable provenance before the graph can make any
        # model or tool call. A retry reuses the original manifest/root trace;
        # it never rewrites configuration history.
        from sre_agent.run_manifest import build_run_manifest, persist_run_manifest

        async with database.AsyncSessionLocal() as db:
            existing_manifest = await crud.get_run_manifest_for_job(
                db, cluster_id, job_id
            )
            if existing_manifest is None:
                built_manifest = build_run_manifest(
                    execution_context=runtime.context,
                    tools=tools,
                    incident_id=incident_id,
                    job_id=job_id,
                    input_payload={
                        "alert_name": alert_name,
                        "labels": effective_labels,
                        "annotations": effective_annotations,
                        "starts_at": alert_starts_at,
                        "severity": normalised_severity,
                    },
                )
                existing_manifest = await persist_run_manifest(
                    db,
                    built=built_manifest,
                    job_id=job_id,
                    incident_id=incident_id,
                    cluster_id=cluster_id,
                    organization_id=uuid.UUID(str(runtime.context.organization_id)),
                )
                await db.commit()
                if not built_manifest.comparable:
                    logger.warning(
                        "Run %s is non-comparable: %s",
                        job_id,
                        "; ".join(built_manifest.non_comparable_reasons),
                    )

            run_manifest_id = str(existing_manifest.id)
            # The manifest's content hash, not just its row id. Three readers
            # -- act_phase, graph_builder and the promotion block below -- ask
            # state metadata for `run_manifest_sha256` to stamp provenance on a
            # learned artifact, and nothing had ever written that key, so every
            # recorded skill carried `run_manifest_sha256: null` and could not
            # be tied back to the configuration that produced it.
            run_manifest_sha256 = existing_manifest.manifest_sha256
            root_trace_id = existing_manifest.root_trace_id

        from .trace_evidence import get_run_trace_recorder

        get_run_trace_recorder().start_run(
            root_trace_id=root_trace_id,
            run_manifest_id=run_manifest_id,
            incident_id=str(incident_id),
            job_id=str(job_id),
        )

        # Build a one-line, searchable summary the specialists can use as a
        # focused query — including the most actionable label hints.
        actionable_label_hints: List[str] = []
        for hint_key in ("service", "job", "instance", "namespace", "pod", "endpoint",
                          "reason", "error_type", "query", "code"):
            if effective_labels.get(hint_key):
                actionable_label_hints.append(f"{hint_key}={effective_labels[hint_key]}")
        hints_text = (
            "; ".join(actionable_label_hints) if actionable_label_hints else "no extra labels"
        )

        initial_state: AgentState = {
            "messages": [HumanMessage(content=f"Investigate alert: {alert_name}")],
            "ooda_phase": "OBSERVE",
            "alert_context": built_alert_context,
            "next": "supervisor",
            "agent_results": {},
            "current_query": (
                f"Investigate alert: {alert_name} ({hints_text})"
            ),
            "metadata": {
                "llm_provider": runtime.context.llm_provider,
                "llm_router_enabled": runtime.context.llm_router_enabled,
                "llm": runtime.context.llm_manifest(),
                "organization_id": runtime.context.organization_id,
                "cluster_id": str(cluster_id),
                "incident_id": str(incident_id),
                "run_id": str(job_id) if job_id else str(incident_id),
                # The resumed remediation's model calls are accounted to it.
                "job_id": str(job_id) if job_id else None,
                "cluster_namespace": runtime.context.namespace,
                "cluster_environment": runtime.context.environment,
                "run_manifest_id": run_manifest_id,
                "run_manifest_sha256": run_manifest_sha256,
                "root_trace_id": root_trace_id,
            },
            "requires_collaboration": True,
            "agents_invoked": [],
            "final_response": None,
            # Auto-approves the *investigation* plan — which specialists to
            # run — and never remediation. Mutating actions still pass the
            # policy gate and, above low severity, a human approval in Slack.
            "auto_approve_plan": True,
            "session_id": session_id,
            # An Alertmanager webhook started this, not a person. The sibling
            # alert path in this file already says so; "saas_user" was a name
            # no account ever had, and it reached Langfuse as the trace's user
            # and the planner prompt's {user_id}.
            "user_id": "alertmanager",
        }

        from .audit_context import clear_audit_context, pop_audit_write_failure, set_audit_context

        set_audit_context(
            incident_id=str(incident_id),
            agent_name="SRE Agent",
            organization_id=runtime.context.organization_id,
            cluster_id=str(cluster_id),
            run_id=str(job_id) if job_id else str(incident_id),
        )
        
        # Redis Logging Setup (for real-time UI updates)
        state_store.set(session_id, {
            "status": "RUNNING",
            "current_node": "start",
            "timestamp": datetime.now(timezone.utc).isoformat()
        })
        start_log = f"[{datetime.now(timezone.utc).isoformat()}] Investigation started for Incident {incident_id}"
        state_store.append_log(session_id, start_log)
        
        from .callbacks import RedisLogCallbackHandler
        callback_handler = RedisLogCallbackHandler(session_id)
        
        initial_state = await _maybe_compact(initial_state)
        current_execution_state = initial_state
        
        from .checkpointer import thread_config, thread_id_from_state
        from . import tracing

        org_langfuse = runtime.context.org_langfuse_credentials()
        traced_service = effective_labels.get("service") or effective_labels.get("job")
        # Langfuse trace identity. The name is the *operation*, never the run:
        # evaluators, dashboards and saved filters all target names, so
        # "investigate-incident-<uuid>" would make every run its own
        # un-groupable bucket. Run-specific values go in metadata; the incident
        # becomes the session id, because one incident produces several traces
        # (investigate now, resume-remediation after a human approves in Slack,
        # then any follow-up question) and a session is what ties them together.
        graph_config = thread_config(
            thread_id_from_state(initial_state),
            {
                "callbacks": [callback_handler],
                "metadata": tracing.trace_attributes(
                    "investigate-incident",
                    context=runtime.context,
                    session_id=str(incident_id),
                    trigger="alert",
                    tags=[f"service:{traced_service}"] if traced_service else (),
                    metadata={
                        "run_manifest_id": run_manifest_id,
                        "root_trace_id": root_trace_id,
                        "incident_id": str(incident_id),
                        "job_id": str(job_id) if job_id else None,
                        "alert_name": alert_name,
                        "alert_severity": normalised_severity,
                    },
                ),
            },
            org_langfuse=org_langfuse,
        )
        # Root observation with curated I/O. Without it the trace root is
        # LangGraph's own chain run, whose input/output is the entire graph
        # state — a JSON blob nobody can read at a glance in the tracing table.
        async with tracing.trace_run(
            "investigate-incident",
            org_langfuse=org_langfuse,
            input={
                "alert": alert_name,
                "severity": normalised_severity,
                "labels": dict(effective_labels or {}),
                "annotations": dict(effective_annotations or {}),
                "namespace": runtime.context.namespace,
            },
            metadata={"incident_id": str(incident_id), "job_id": str(job_id)},
        ) as traced_run:
            # A refusal left behind by an earlier run of this incident is not
            # this run's to act on.
            take_spend_refusal(root_trace_id=root_trace_id, incident_id=str(incident_id))
            async for event in agent_graph.astream(
                initial_state,
                config=graph_config,
            ):
                for node_name, node_output in event.items():
                    logger.info(f"SaaS Background processing node: {node_name}")
                
                    # Format a clean log line for the UI
                    timestamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
                    log_line = f"[{timestamp}] 🤖 AGENT_{node_name.upper()}: Step execution started."
                
                    if node_name in ("investigation_swarm", "evidence_team"):
                        log_line = f"[{timestamp}] 🔍 INVESTIGATION: Querying K8s, Metrics, and Logs in parallel..."
                    elif node_name == "reflector":
                        log_line = f"[{timestamp}] 🧠 REFLECTOR: Correlating findings and forming hypothesis..."
                
                    # Push to Redis for potential low-latency UI needs
                    state_store.append_log(session_id, log_line)

                    # CRITICAL: Sync directly to the Job record in Postgres for the Dashboard Terminal
                    if job_id:
                        try:
                            async with database.AsyncSessionLocal() as db:
                                from sqlalchemy import select, update, func
                                # Use func.concat to append logs atomically in the DB
                                await db.execute(
                                    update(models.Job)
                                    .where(models.Job.id == job_id)
                                    .values(
                                        logs=func.concat(func.coalesce(models.Job.logs, ""), log_line + "\n"),
                                        status=JobStatus.RUNNING
                                    )
                                )
                                await db.commit()
                        except Exception as le:
                            logger.warning(f"Failed to sync thought log to job: {le}")
                
                    # Merge state — guard against None node_output (failed nodes)
                    if node_output is not None and isinstance(node_output, dict):
                        current_execution_state = {**current_execution_state, **node_output}

                _raise_if_spend_refused(
                    root_trace_id=root_trace_id, incident_id=incident_id
                )

            # Trace-level output: what an on-call reviewer opens the trace for.
            # Set inside the context manager so it lands on the root observation.
            traced_run.set_output(
                {
                    "summary": current_execution_state.get("final_response"),
                    "act_report": (current_execution_state.get("metadata") or {}).get(
                        "act_report"
                    ),
                    "agents_invoked": current_execution_state.get("agents_invoked"),
                }
            )

        from .model_accounting import get_model_accounting_recorder

        get_model_accounting_recorder().finalize_trace(
            root_trace_id, status="success"
        )
        get_run_trace_recorder().finish_run(root_trace_id, status="success")

        # Completion: Build the rich result object for the Dashboard cards
        final_response = current_execution_state.get("final_response", "Investigation completed.")
        
        # Extract plan if it exists and convert to serializable format
        raw_plan = current_execution_state.get("remediation_plan")
        remediation_plan_serializable = []
        
        if raw_plan:
            # Handle Pydantic model (preferred)
            if hasattr(raw_plan, "model_dump"):
                remediation_plan_serializable = [raw_plan.model_dump()]
            elif hasattr(raw_plan, "dict"):
                remediation_plan_serializable = [raw_plan.dict()]
            # Handle list of actions (legacy or string)
            elif isinstance(raw_plan, list):
                remediation_plan_serializable = raw_plan
            elif isinstance(raw_plan, str):
                remediation_plan_serializable = [raw_plan]

        # Extract verification result
        raw_verification = current_execution_state.get("verification_result")
        verification_serializable = None
        if raw_verification:
            if hasattr(raw_verification, "model_dump"):
                verification_serializable = raw_verification.model_dump()
            elif hasattr(raw_verification, "dict"):
                verification_serializable = raw_verification.dict()

        # Store resolved investigation in Qdrant only after objective verification.
        try:
            from .memory_store import get_memory_store
            from .verified_learning import (
                assess_learning_eligibility,
                build_provenance,
                memory_metadata_for_promotion,
            )

            act_report = (current_execution_state.get("metadata") or {}).get("act_report")
            verification_outcome = (act_report or {}).get("verification")
            eligibility = assess_learning_eligibility(
                act_report=act_report,
                verification_outcome=verification_outcome
                or current_execution_state.get("verification_result"),
                incident_status=None,
                live_results=(act_report or {}).get("live_results"),
                executed=(act_report or {}).get("executed"),
            )
            if eligibility.eligible_for_success and not current_ablation().writes_learned_memory:
                # Every arm's writes are frozen for the duration of an
                # ablation experiment, control included: arms run in sequence
                # against one cluster, so a write here would hand the next arm
                # a corpus this one never had.
                logger.info(
                    "🧪 Ablation: learned-memory writes frozen — incident %s not stored",
                    incident_id,
                )
            elif eligibility.eligible_for_success:
                memory = get_memory_store()
                if memory.is_available():
                    provenance = build_provenance(
                        incident_id=str(incident_id),
                        eligibility=eligibility,
                        artifact_kind="memory",
                        run_manifest_sha256=(
                            (current_execution_state.get("metadata") or {}).get(
                                "run_manifest_sha256"
                            )
                        ),
                        config_fingerprint=os.getenv(
                            "SENTINEL_CONFIG_FINGERPRINT", ""
                        ).strip()
                        or None,
                    )
                    reflector_analysis = current_execution_state.get("reflector_analysis")
                    root_cause = "Unknown root cause"
                    if reflector_analysis:
                        if hasattr(reflector_analysis, "hypothesis"):
                            root_cause = reflector_analysis.hypothesis
                        elif isinstance(reflector_analysis, dict):
                            root_cause = reflector_analysis.get(
                                "hypothesis", "Unknown root cause"
                            )

                    memory.store_incident(
                        incident_id=str(incident_id),
                        symptoms=f"Alert: {alert_name}",
                        root_cause=root_cause,
                        resolution=final_response,
                        metadata=memory_metadata_for_promotion(
                            eligibility=eligibility,
                            provenance=provenance,
                            extra={
                                "alert_name": alert_name,
                                "cluster_id": str(cluster_id),
                                "resolution": final_response,
                                "resolved_at": datetime.now(timezone.utc).isoformat(),
                            },
                        ),
                        organization_id=runtime.context.organization_id,
                        cluster_id=str(cluster_id),
                    )
                    logger.info(f"Stored verified incident {incident_id} in Qdrant memory")
            else:
                logger.info(
                    "Skipping successful-memory promotion for %s (%s)",
                    incident_id,
                    eligibility.outcome_class,
                )
        except Exception as me:
            logger.warning(f"Failed to store incident in Qdrant: {me}")

        # Derive the incident's real status from the ACT report + live
        # verification outcome, rather than assuming every completed run
        # resolved the incident (see src/sre_agent/incident_status.py).
        act_report = (current_execution_state.get("metadata") or {}).get("act_report")
        verification_outcome = (act_report or {}).get("verification")
        computed_status = compute_incident_status(
            current_execution_state, act_report, verification_outcome
        )
        model_accounting = get_model_accounting_recorder().summary(
            root_trace_id=root_trace_id
        )
        trace_completeness = get_run_trace_recorder().summary(
            root_trace_id=root_trace_id,
            model_accounting=model_accounting,
        )
        context_fitting = dict(
            ((current_execution_state.get("metadata") or {}).get(
                "context_fitting", {}
            ))
            or {}
        )

        # Update Incident and Job in Postgres with RICH DATA
        effective_status = computed_status
        resolution_already_recorded = False
        async with database.AsyncSessionLocal() as db:
            persisted_result = await db.execute(
                select(models.Incident)
                .where(models.Incident.id == incident_id)
                .with_for_update()
            )
            persisted_incident = persisted_result.scalar_one_or_none()
            persisted_status = getattr(persisted_incident, "status", None)
            effective_status = effective_status_after_run(
                persisted_status, computed_status
            )
            resolution_already_recorded = (
                getattr(persisted_status, "value", persisted_status)
                == IncidentStatus.RESOLVED.value
            )
            # Update Incident
            incident_values = {
                "status": effective_status,
                "summary": final_response,
            }
            if not resolution_already_recorded:
                incident_values["resolved_at"] = resolved_at_for_status(
                    effective_status, datetime.now(timezone.utc)
                )
            await db.execute(
                models.Incident.__table__
                .update()
                .where(models.Incident.id == incident_id)
                .values(**incident_values)
            )

            # Update Job with structured results for the Dashboard "Action Deck"
            job_is_still_ours = True
            if job_id:
                from backend.models import JobStatus

                audit_failure = pop_audit_write_failure()
                job_status = JobStatus.DEGRADED if audit_failure else JobStatus.COMPLETED
                result_payload = {
                    "summary": final_response,
                    "hypothesis": final_response.split(".")[0] if final_response else "Issue identified.",
                    "plan": remediation_plan_serializable,
                    "actions": remediation_plan_serializable,
                    "verification": verification_serializable,
                    "model_accounting": model_accounting,
                    "trace_completeness": trace_completeness,
                    "context_fitting": context_fitting,
                }
                if audit_failure:
                    result_payload["audit_persist_failed"] = True
                    result_payload["audit_persist_error"] = audit_failure
                    audit_log = (
                        f"[{datetime.now(timezone.utc).isoformat()}] "
                        f"⚠️ AUDIT_PERSIST_FAILED: {audit_failure}"
                    )
                    state_store.append_log(session_id, audit_log)
                    await db.execute(
                        models.Job.__table__
                        .update()
                        .where(models.Job.id == job_id)
                        .values(
                            logs=func.concat(
                                func.coalesce(models.Job.logs, ""), audit_log + "\n"
                            ),
                        )
                    )

                job_is_still_ours = await record_investigation_job_success(
                    db,
                    job_id,
                    worker_id=job_owner,
                    status=job_status,
                    result_json=json.dumps(result_payload),
                )

            await db.commit()
            if job_id and job_is_still_ours:
                await report_investigation_success(db, job_id, job_status)

        if not job_is_still_ours:
            # The same hand-off the pre-flight cancel guard above uses: hand
            # the row back and let the worker's failure path re-read it and
            # record what actually happened -- CANCELLED for a cancel, a lost
            # lease otherwise -- rather than have this run assert it finished
            # a job it no longer owns.
            #
            # The incident was committed just above, so the investigation's
            # findings are kept; what is refused is only the claim on the job
            # row. Returning normally would additionally let a run that lost
            # its lease announce this resolution to Slack and the event
            # bus below while the worker that now owns the incident is still
            # working on it.
            from .durable_jobs import DurableJobError

            logger.warning(
                "Job %s is no longer this run's to finish (worker=%s); "
                "incident %s was written, terminal job state left to the queue",
                job_id,
                job_owner,
                incident_id,
            )
            raise DurableJobError(
                f"job {job_id} was reclaimed or cancelled before it finished"
            )

        try:
            from .live_events import publish_lifecycle_event

            if not resolution_already_recorded:
                await publish_lifecycle_event(
                    "resolved"
                    if effective_status == IncidentStatus.RESOLVED
                    else "status_changed",
                    incident_id=str(incident_id),
                    alert_name=alert_name,
                    summary=final_response,
                    org_id=org_id_for_bus,
                    status=str(effective_status),
                    cluster_id=str(cluster_id),
                )
        except Exception as bus_err:
            logger.debug(f"incident-lifecycle publish skipped: {bus_err}")

        if effective_status == IncidentStatus.RESOLVED and not resolution_already_recorded:
            try:
                from .war_room_service import close_war_room

                await close_war_room(str(incident_id))
            except Exception as war_room_err:
                logger.debug(f"war-room close skipped: {war_room_err}")

        logger.info(f"SaaS Background execution completed for incident: {incident_id}")

    except Exception as e:
        logger.error(f"SaaS Background execution failed: {e}")
        spend_refusal = _spend_refusal_behind(
            e, root_trace_id=root_trace_id, incident_id=incident_id
        )
        failed_model_accounting = None
        failed_trace_completeness = None
        if root_trace_id:
            try:
                from .model_accounting import get_model_accounting_recorder
                from .trace_evidence import get_run_trace_recorder

                accounting_recorder = get_model_accounting_recorder()
                accounting_recorder.finalize_trace(
                    root_trace_id,
                    status="error",
                    reason=type(e).__name__,
                )
                failed_model_accounting = accounting_recorder.summary(
                    root_trace_id=root_trace_id
                )
                run_trace_recorder = get_run_trace_recorder()
                run_trace_recorder.finish_run(
                    root_trace_id,
                    status="error",
                    error_type=type(e).__name__,
                )
                failed_trace_completeness = run_trace_recorder.summary(
                    root_trace_id=root_trace_id,
                    model_accounting=failed_model_accounting,
                )
            except Exception as accounting_error:
                logger.error(
                    "Failed to finalize model accounting for %s: %s",
                    root_trace_id,
                    accounting_error,
                )
        error_log = f"[{datetime.now(timezone.utc).isoformat()}] ❌ Error: {str(e)}"
        state_store.append_log(session_id, error_log)

        # Even startup failures need durable provenance. If initialization
        # failed before tool discovery, persist a deliberately non-comparable
        # manifest (empty tool schema set) rather than leaving no record.
        if job_id is not None:
            try:
                async with database.AsyncSessionLocal() as manifest_db:
                    failed_manifest = await crud.get_run_manifest_for_job(
                        manifest_db, cluster_id, job_id
                    )
                    if failed_manifest is None:
                        cluster_row = await manifest_db.get(models.Cluster, cluster_id)
                        if cluster_row is None:
                            raise RuntimeError(
                                "cluster missing while recording failed run"
                            )
                        failure_context = (
                            runtime.context
                            if runtime is not None
                            else ExecutionContext.from_cluster(cluster_row)
                        )
                        from sre_agent.run_manifest import (
                            build_run_manifest,
                            persist_run_manifest,
                        )

                        built_failure_manifest = build_run_manifest(
                            execution_context=failure_context,
                            tools=runtime.tools if runtime is not None else [],
                            incident_id=incident_id,
                            job_id=job_id,
                            input_payload={
                                "alert_name": alert_name,
                                "labels": alert_labels or {},
                                "annotations": alert_annotations or {},
                                "starts_at": alert_starts_at,
                                "severity": alert_severity,
                                "run_stage": "startup_failed",
                            },
                        )
                        await persist_run_manifest(
                            manifest_db,
                            built=built_failure_manifest,
                            job_id=job_id,
                            incident_id=incident_id,
                            cluster_id=cluster_id,
                            organization_id=uuid.UUID(
                                str(failure_context.organization_id)
                            ),
                        )
                        await manifest_db.commit()
            except Exception as manifest_error:
                logger.error(
                    "Failed to persist provenance for failed job %s: %s",
                    job_id,
                    manifest_error,
                )

        async with database.AsyncSessionLocal() as db:
            try:
                if spend_refusal is not None:
                    await crud.create_incident_timeline_event(
                        db,
                        incident_id,
                        event_type="system_event",
                        speaker_role="system",
                        title="Spend rails",
                        content=f"Investigation stopped: {spend_refusal.headline()}",
                        payload={
                            "source": "spend_guard",
                            "job_id": str(job_id) if job_id else None,
                            "error": str(e),
                            "spend": spend_refusal.summary(),
                        },
                    )
                else:
                    await crud.create_incident_timeline_event(
                        db,
                        incident_id,
                        event_type="system_event",
                        speaker_role="system",
                        title="System",
                        content=f"Investigation failed: {str(e)}",
                        payload={
                            "source": "runtime",
                            "job_id": str(job_id) if job_id else None,
                            "error": str(e),
                        },
                    )
            except Exception as timeline_error:
                logger.warning(f"Failed to persist incident failure event: {timeline_error}")
        
        # Update Incident Status to OPEN (investigation failed) and Job to FAILED
        async with database.AsyncSessionLocal() as db:
             stmt_inc = (
                models.Incident.__table__
                .update()
                .where(models.Incident.id == incident_id)
                .values(
                    summary=(
                        f"Investigation stopped by the spend rails: {spend_refusal.headline()}"
                        if spend_refusal is not None
                        else f"Investigation Attempt Failed: {str(e)}"
                    ),
                    status=IncidentStatus.OPEN
                )
            )
             await db.execute(stmt_inc)
             await db.commit()

             # Whether this failure ends the investigation. A job that
             # fail_job() returned to PENDING gets another attempt, so the
             # on-call is not told anything yet; a dead-lettered one is the
             # end of the line and has to be announced.
             terminal_failure = True

             if job_id:
                 error_detail = json.dumps(
                     {
                         "error": str(e),
                         "spend": (
                             spend_refusal.summary()
                             if spend_refusal is not None
                             else None
                         ),
                         "model_accounting": failed_model_accounting,
                         "trace_completeness": failed_trace_completeness,
                         "context_fitting": dict(
                             ((current_execution_state.get("metadata") or {}).get(
                                 "context_fitting", {}
                             ))
                             or {}
                         ),
                     }
                 )
                 # A spend refusal is not retried: the next attempt would be
                 # refused at its first model call, after burning an attempt.
                 terminal_failure = await record_investigation_job_failure(
                     db, job_id, error_detail, retryable=spend_refusal is None
                 )

        # Slack is the only channel this platform has. An investigation that
        # dies leaves a thread that says "Incident opened" and then nothing
        # forever — indistinguishable, to the person reading it, from an
        # investigation still in progress. The DB knows; the on-call does not.
        # This is deliberately outside the DB session above and best-effort:
        # post_to_incident_thread never raises, and a Slack outage must not
        # mask the original failure.
        if terminal_failure:
            try:
                from .war_room_service import (
                    investigation_failed_text,
                    post_to_incident_thread,
                )

                if spend_refusal is not None:
                    from .spend_guard import escalation_text

                    failure_notice = escalation_text(spend_refusal)
                else:
                    failure_notice = investigation_failed_text(str(e))
                await post_to_incident_thread(str(incident_id), failure_notice)
            except Exception as slack_error:  # pragma: no cover - defensive
                logger.warning(
                    "Failed to announce investigation failure in Slack for %s: %s",
                    incident_id,
                    slack_error,
                )
    finally:
        from .audit_context import clear_audit_context as _clear_audit_context

        _clear_audit_context()
        if llm_tokens is not None:
            from .cluster_context import reset_cluster_llm
            reset_cluster_llm(llm_tokens)

@app.post(
    "/webhook/alert",
    status_code=202,
    dependencies=[Depends(require_internal_token)],
)
async def webhook_alert(
    alert_payload: Dict[str, Any], 
    background_tasks: BackgroundTasks
):
    """
    Self-Defense Mode: Prometheus Alertmanager webhook endpoint.
    
    When Prometheus fires an alert:
    1. Create incident record in PostgreSQL (for SaaS Dashboard visibility)
    2. Start LangGraph investigation immediately
    3. Stream logs to SaaS via database updates
    
    Returns 202 Accepted immediately with incident_id.
    """
    logger.info("🚨 [SELF-DEFENSE MODE] Received Prometheus alert webhook")

    try:
        # Extract alert
        alerts = alert_payload.get("alerts", [])
        if not alerts:
            raise HTTPException(status_code=400, detail="No alerts found")
        
        alert = alerts[0]
        alert_name = alert.get("labels", {}).get("alertname", "UnknownAlert")
        severity_str = alert.get("labels", {}).get("severity", "warning")
        description = alert.get("annotations", {}).get("description", "")
        
        # Map severity string to enum
        from backend.models import IncidentSeverity
        severity_map = {
            "critical": IncidentSeverity.CRITICAL,
            "high": IncidentSeverity.HIGH,
            "warning": IncidentSeverity.MEDIUM,
            "low": IncidentSeverity.LOW,
        }
        severity = severity_map.get(severity_str.lower(), IncidentSeverity.MEDIUM)
        
        # Get cluster ID from CLUSTER_TOKEN environment variable
        cluster_token = os.getenv("CLUSTER_TOKEN", "")
        cluster_id = None
        
        if cluster_token:
            # Lookup cluster by token to get cluster_id
            async with database.AsyncSessionLocal() as db:
                cluster = await crud.get_cluster_by_token(db, cluster_token)
                if cluster:
                    cluster_id = cluster.id
                    logger.info(f"📡 Linked to cluster: {cluster.name} (ID: {cluster_id})")
        
        if not cluster_id:
            # Fallback: Run locally without SaaS tracking
            logger.warning("⚠️ No CLUSTER_TOKEN set - running in local mode (no SaaS visibility)")
            
            # Build context and run old-style background execution
            runtime = await initialize_agent()
            tools = runtime.tools
            from .context_builder import ContextBuilder
            context_builder = ContextBuilder(tools)
            enriched_context = await context_builder.enrich_alert_context(alert)
            
            session_id = f"alert-{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
            incident_id_str = f"incident-{enriched_context.alert_name}-{session_id}"
            
            from .agent_state import AgentState, AlertContext
            llm_provider = os.getenv("LLM_PROVIDER", "anthropic")
            
            initial_state: AgentState = {
                "messages": [HumanMessage(content=f"Alert: {enriched_context.alert_name}")],
                "ooda_phase": "OBSERVE",
                "alert_context": enriched_context,
                "next": "supervisor",
                "agent_results": {},
                "current_query": f"Investigate alert: {enriched_context.alert_name}",
                "metadata": {
                    "llm_provider": llm_provider,
                },
                "requires_collaboration": True,
                "agents_invoked": [],
                "final_response": None,
                "auto_approve_plan": False,
                "session_id": session_id,
                "user_id": "alertmanager",
                "incident_id": incident_id_str,
                "thought_traces": {},
            }
            
            background_tasks.add_task(
                run_graph_background, 
                session_id, 
                initial_state, 
                enriched_context.alert_name
            )
            
            return {
                "status": "accepted",
                "mode": "local",
                "session_id": session_id,
                "message": "Investigation started (local mode - no SaaS visibility)",
                "poll_url": f"/agent/state/{session_id}"
            }
        
        # =====================================================
        # SELF-DEFENSE MODE: Create Incident for SaaS Dashboard
        # =====================================================
        logger.info("🛡️ Creating incident record for SaaS Dashboard visibility...")
        
        async with database.AsyncSessionLocal() as db:
            # Check for duplicate incident before creating
            dedup_title = f"[AUTO] {alert_name}"
            existing = await crud.find_duplicate_incident(db, cluster_id, dedup_title)
            if existing:
                logger.info(f"Dedup: alert '{alert_name}' already tracked as incident {existing.id}")
                return {
                    "status": "deduplicated",
                    "mode": "self_defense",
                    "incident_id": str(existing.id),
                    "cluster_id": str(cluster_id),
                    "message": "Duplicate alert — existing incident already open",
                }

            # Create incident in PostgreSQL
            from backend import schemas
            incident_data = schemas.IncidentCreate(
                title=dedup_title,
                description=description or f"Automatically triggered by Prometheus alert: {alert_name}",
                severity=severity
            )
            incident = await crud.create_incident(db, incident_data, cluster_id)
            incident_id = incident.id
            logger.info(f"✅ Incident created: {incident_id}")

            cluster = await crud.get_cluster_by_id(db, cluster_id)
            from sre_agent.job_worker import enqueue_and_kick

            await enqueue_and_kick(
                db=db,
                cluster_id=cluster_id,
                organization_id=getattr(cluster, "org_id", None) if cluster else None,
                incident_id=incident_id,
                alert_name=alert_name,
                triggered_by="self_defense",
            )
        
        logger.info(f"🚀 [SELF-DEFENSE MODE] Investigation queued for incident: {incident_id}")
        
        return {
            "status": "accepted",
            "mode": "self_defense",
            "incident_id": str(incident_id),
            "cluster_id": str(cluster_id),
            "message": "Self-Defense Mode activated - investigation started, SaaS Dashboard notified",
            "dashboard_url": f"/clusters/{cluster_id}/incidents"
        }

    except Exception as e:
        logger.error(f"Alert processing failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


async def invoke_sre_agent_async(prompt: str, provider: str = "anthropic") -> str:
    """
    Programmatic interface to invoke SRE agent.

    Args:
        prompt: The user prompt/query
        provider: LLM provider (``anthropic``)

    Returns:
        The agent's response as a string
    """
    try:
        runtime = await initialize_agent()
        graph, tools = runtime.graph, runtime.tools

        from .cluster_context import bind_cluster_llm
        bind_cluster_llm(runtime.context)

        # Create initial state
        initial_state: AgentState = {
            "messages": [HumanMessage(content=prompt)],
            "next": "supervisor",
            "agent_results": {},
            "current_query": prompt,
            "metadata": {},
            "requires_collaboration": False,
            "agents_invoked": [],
            "final_response": None,
        }

        # Execute and get final response
        final_response = ""
        from .checkpointer import thread_config, thread_id_from_state
        from . import tracing

        org_langfuse = runtime.context.org_langfuse_credentials()
        graph_config = thread_config(
            thread_id_from_state(initial_state),
            {
                "metadata": tracing.trace_attributes(
                    "answer-sre-query",
                    context=runtime.context,
                    trigger="programmatic",
                ),
            },
            org_langfuse=org_langfuse,
        )
        async with tracing.trace_run(
            "answer-sre-query",
            org_langfuse=org_langfuse,
            input={"prompt": prompt},
        ) as traced_run:
            async for event in graph.astream(
                initial_state,
                config=graph_config,
            ):
                for node_name, node_output in event.items():
                    if node_name == "aggregate":
                        final_response = node_output.get("final_response", "")

            traced_run.set_output({"answer": final_response})
        # ``trace_run`` flushes on exit, which matters most here: the sync
        # wrapper below runs this under ``asyncio.run`` and exits, so an
        # unflushed export batch would never ship.

        return final_response or "I encountered an issue processing your request."

    except Exception as e:
        logger.error(f"Agent invocation failed: {e}")
        raise


def invoke_sre_agent(prompt: str, provider: str = "anthropic") -> str:
    """
    Synchronous wrapper for invoke_sre_agent_async.

    Args:
        prompt: The user prompt/query
        provider: LLM provider (``anthropic``)

    Returns:
        The agent's response as a string
    """
    return asyncio.run(invoke_sre_agent_async(prompt, provider))


if __name__ == "__main__":
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="SRE Agent Runtime")
    parser.add_argument(
        "--provider",
        default=os.getenv("LLM_PROVIDER", "anthropic"),
        help="LLM provider: anthropic (default: anthropic)",
    )
    parser.add_argument("--host", default="0.0.0.0", help="Host to bind to")
    parser.add_argument("--port", type=int, default=8080, help="Port to bind to")
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug logging and trace output",
    )

    args = parser.parse_args()

    # Configure logging based on debug flag
    from .logging_config import configure_logging

    debug_enabled = configure_logging(args.debug)

    # Set environment variables
    os.environ["LLM_PROVIDER"] = args.provider
    os.environ["DEBUG"] = "true" if debug_enabled else "false"

    logger.info(f"Starting SRE Agent Runtime with provider: {args.provider}")
    if debug_enabled:
        logger.info("Debug logging enabled")
    uvicorn.run(app, host=args.host, port=args.port)
