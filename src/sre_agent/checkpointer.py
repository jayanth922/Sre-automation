#!/usr/bin/env python3
"""
Durable checkpointing for long-running investigations (interview Q2).

Agent investigations are long-running tasks (a gnarly incident can take many
minutes of back-and-forth with the LLM). If the process crashes mid-run, we do
not want to lose the work. LangGraph supports this natively via a *checkpointer*:
graph state is persisted per ``thread_id`` after every node, so a restarted
process can resume the same investigation from the last checkpoint.

This module provides:
- `get_checkpointer()` — build the configured checkpointer (or None when off).
- `thread_config(thread_id, base)` — inject the required ``thread_id`` into an
  invoke config, but only when checkpointing is enabled (so the default path is
  byte-for-byte unchanged and needs no thread_id).

Backends (via `CHECKPOINTER_BACKEND`):
- `memory` (default) — in-process; resumes within a running process.
- `redis` / `postgres` — external stores → true cross-crash durability (require
  the `langgraph-checkpoint-redis` / `langgraph-checkpoint-postgres` package).

Everything is gated by `CHECKPOINTER_ENABLED` (default false): when off,
`get_checkpointer()` returns None and `compile(checkpointer=None)` reproduces the
prior behavior exactly.
"""

from __future__ import annotations

import inspect
import logging
import os
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)
_OPEN_CHECKPOINTER_CONTEXTS = []


def checkpointer_enabled() -> bool:
    return os.getenv("CHECKPOINTER_ENABLED", "false").lower() in ("true", "1", "yes")


def select_backend() -> str:
    return os.getenv("CHECKPOINTER_BACKEND", "memory").lower()


def durable_checkpointer_configured() -> bool:
    return checkpointer_enabled() and select_backend() in {"redis", "postgres"}


def _production_runtime() -> bool:
    environment = (
        os.getenv("SENTINEL_ENV")
        or os.getenv("APP_ENV")
        or os.getenv("ENVIRONMENT")
        or ""
    ).lower()
    return os.getenv("AGENT_MODE", "").lower() == "api" or environment in {
        "prod",
        "production",
    }


def _state_serializer():
    """The serializer for stored runs, told which of our types it may rebuild.

    LangGraph warns about any type it was not told of and says a later version
    will refuse it. A refused type comes back as a plain dict, so a run paused
    for approval would resume without its plan. Every model `agent_state`
    defines is listed; a model from anywhere else stored in the state has to be
    added here.
    """
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
    from pydantic import BaseModel

    from sre_agent import agent_state

    return JsonPlusSerializer(
        allowed_msgpack_modules=[
            (value.__module__, value.__name__)
            for value in vars(agent_state).values()
            if isinstance(value, type)
            and issubclass(value, BaseModel)
            and value.__module__ == agent_state.__name__
        ]
    )


def _memory_saver():
    from langgraph.checkpoint.memory import MemorySaver
    return MemorySaver(serde=_state_serializer())


async def _redis_saver():
    from langgraph.checkpoint.redis.aio import AsyncRedisSaver

    url = os.getenv("CHECKPOINTER_REDIS_URL") or os.getenv("REDIS_URL", "redis://redis:6379")
    cm = AsyncRedisSaver.from_conn_string(url)
    saver = await cm.__aenter__()  # hold open for the process lifetime
    setup = getattr(saver, "asetup", None) or getattr(saver, "setup", None)
    if setup:
        result = setup()
        if inspect.isawaitable(result):
            await result
    _OPEN_CHECKPOINTER_CONTEXTS.append(cm)
    return saver


def _postgres_uri() -> str:
    return (
        os.getenv("CHECKPOINTER_POSTGRES_URI")
        or os.getenv("DATABASE_URL")
        or _build_pg_uri()
    ).replace("postgresql+asyncpg://", "postgresql://", 1)


_UNFINISHED_INDEXES = """
    SELECT format('%I.%I', n.nspname, i.relname) AS name
    FROM pg_index x
    JOIN pg_class i ON i.oid = x.indexrelid
    JOIN pg_class t ON t.oid = x.indrelid
    JOIN pg_namespace n ON n.oid = i.relnamespace
    WHERE NOT x.indisvalid
      AND n.nspname = current_schema()
      AND t.relname IN ('checkpoints', 'checkpoint_blobs', 'checkpoint_writes')
"""


async def prepare_checkpointer() -> None:
    """Create the saved-run tables before the API takes its first request.

    On a new database LangGraph builds its indexes with CREATE INDEX
    CONCURRENTLY, which waits for every open transaction to end. Left to the
    first investigation, it waits on requests that hold a transaction and are
    themselves waiting for the agent: neither ever finishes, and the waiting
    requests use up the connection pool. At startup nothing is open yet.

    A build that was interrupted leaves an index Postgres will not use and
    that IF NOT EXISTS then skips, so those are rebuilt here.
    """
    if not checkpointer_enabled() or select_backend() != "postgres":
        return
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    async with AsyncPostgresSaver.from_conn_string(_postgres_uri()) as saver:
        await saver.setup()
        rows = await (await saver.conn.execute(_UNFINISHED_INDEXES)).fetchall()
        for row in rows:
            logger.warning("Rebuilding unfinished checkpoint index %s", row["name"])
            await saver.conn.execute(f"REINDEX INDEX {row['name']}")
    logger.info("Saved-run tables are ready")


async def _postgres_saver():
    # Async graph execution requires the async saver methods (aget/aput/alist).
    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    cm = AsyncPostgresSaver.from_conn_string(_postgres_uri(), serde=_state_serializer())
    saver = await cm.__aenter__()  # hold open for the process lifetime
    await saver.setup()
    _OPEN_CHECKPOINTER_CONTEXTS.append(cm)
    return saver


def _build_pg_uri() -> str:
    user = os.getenv("POSTGRES_USER", "postgres")
    pw = os.getenv("POSTGRES_PASSWORD", "postgres")
    host = os.getenv("POSTGRES_HOST", "postgres")
    port = os.getenv("POSTGRES_PORT", "5432")
    db = os.getenv("POSTGRES_DB", "sre")
    return f"postgresql://{user}:{pw}@{host}:{port}/{db}"


async def get_checkpointer():
    """Return the configured checkpointer, or None when checkpointing is off.

    External backends fall back to memory only in local development.
    API/production runtimes fail closed because a memory fallback would make
    approval interrupts look durable while losing them on restart.
    """
    if not checkpointer_enabled():
        return None

    backend = select_backend()
    if backend not in {"memory", "redis", "postgres"}:
        if _production_runtime():
            raise RuntimeError("Unsupported checkpointer backend")
        logger.warning("Unknown checkpointer backend '%s'; using memory", backend)
        return _memory_saver()
    try:
        if backend == "redis":
            return await _redis_saver()
        if backend == "postgres":
            return await _postgres_saver()
    except Exception as e:
        if backend in {"redis", "postgres"} and _production_runtime():
            logger.error(
                "Configured durable checkpointer backend '%s' is unavailable; refusing memory fallback",
                backend,
            )
            raise RuntimeError("Configured durable checkpointer is unavailable") from e
        logger.warning(
            f"Checkpointer backend '{backend}' unavailable ({e}); "
            f"falling back to in-memory MemorySaver (not crash-durable)."
        )
    return _memory_saver()


def thread_id_from_state(state: Any) -> str:
    """Derive a stable checkpoint thread id from graph state.

    Prefers incident_id (so a resumed run rejoins the same investigation), then
    session_id, with a safe fallback.
    """
    if not isinstance(state, dict):
        return "adhoc"
    md = state.get("metadata", {}) or {}
    return str(state.get("incident_id") or md.get("incident_id") or state.get("session_id") or "adhoc")


def thread_config(
    thread_id: str,
    base: Optional[Dict[str, Any]] = None,
    org_langfuse: Optional[Dict[str, Optional[str]]] = None,
) -> Optional[Dict[str, Any]]:
    """Merge the required ``thread_id`` into an invoke config — only when enabled.

    When checkpointing is off, returns ``base`` unchanged (may be None), so
    existing invoke sites behave exactly as before. When on, adds
    ``configurable.thread_id`` so the checkpointer persists/resumes per thread.

    ``org_langfuse`` is the calling context's resolved per-org Langfuse
    credentials (``None`` for the no-cluster local/CLI runtime) — see
    ``tracing.get_langfuse_callback`` for the two-mode contract.
    """
    # Always attach agent tracing (Langfuse) when configured, so every LLM /
    # tool / chain span is traced with tokens, cost, latency and the reasoning
    # trajectory. No-op when tracing is off. This is what makes observability
    # first-class at every graph invocation site.
    try:
        from .tracing import tracing_callbacks
    except ImportError:  # direct-file unit-test loading has no package context
        from sre_agent.tracing import tracing_callbacks

    cfg = tracing_callbacks(base, org_langfuse)
    metadata = cfg.get("metadata", {}) if isinstance(cfg, dict) else {}
    if metadata.get("root_trace_id"):
        try:
            from .trace_evidence import trace_callbacks
        except ImportError:
            from sre_agent.trace_evidence import trace_callbacks

        cfg = trace_callbacks(cfg)

    if not checkpointer_enabled():
        return cfg
    cfg = dict(cfg or {})
    configurable = dict(cfg.get("configurable", {}))
    configurable["thread_id"] = thread_id
    cfg["configurable"] = configurable
    return cfg
