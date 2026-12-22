#!/usr/bin/env python3
"""Durable evidence blobs referenced by compact LangGraph state.

Specialist tool transcripts are useful for audit and replay diagnosis, but they
are the largest values in an incident checkpoint.  This module stores those
transcripts as deterministic gzip-compressed JSON in PostgreSQL.  Graph state
keeps only the returned content-addressed reference and the small measured
values needed by policy.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import uuid
from typing import Any, Dict, Iterable, Optional

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from backend import database, models


SCHEMA_VERSION = 1
SPECIALIST_TRACE_KIND = "specialist_tool_trace"
CONTENT_ENCODING = "gzip+application/json"


class EvidenceArtifactError(RuntimeError):
    """Raised when durable evidence cannot be written or verified."""


class EvidenceArtifactNotFound(EvidenceArtifactError):
    """No such artifact inside the incident that was asked about."""


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _json_safe(model_dump(mode="json"))
        except TypeError:
            return _json_safe(model_dump())
    return str(value)


def _message_record(message: Any) -> Dict[str, Any]:
    if isinstance(message, dict):
        return {"type": str(message.get("type") or "dict"), "data": _json_safe(message)}
    return {
        "type": message.__class__.__name__,
        "data": _json_safe(message),
    }


def encode_specialist_trace(
    *,
    agent_name: str,
    messages: Iterable[Any],
    raw_response: str,
    tool_failures: Iterable[Dict[str, str]],
) -> tuple[bytes, bytes, str, int]:
    """Return canonical JSON, compressed bytes, digest, and message count."""
    records = [_message_record(message) for message in messages]
    envelope = {
        "schema_version": SCHEMA_VERSION,
        "kind": SPECIALIST_TRACE_KIND,
        "source": str(agent_name),
        "messages": records,
        "raw_response": str(raw_response or ""),
        "tool_failures": _json_safe(list(tool_failures)),
    }
    canonical = json.dumps(
        envelope,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return (
        canonical,
        gzip.compress(canonical, compresslevel=6, mtime=0),
        hashlib.sha256(canonical).hexdigest(),
        len(records),
    )


def _reference(
    artifact: models.EvidenceArtifact,
    *,
    message_count: int,
    raw_response_chars: int,
) -> Dict[str, Any]:
    return {
        "artifact_id": str(artifact.id),
        "kind": artifact.kind,
        "source": artifact.source,
        "schema_version": artifact.schema_version,
        "sha256": artifact.content_sha256,
        "byte_count": artifact.byte_count,
        "stored_byte_count": artifact.stored_byte_count,
        "message_count": int(message_count),
        "raw_response_chars": int(raw_response_chars),
        "root_trace_id": artifact.root_trace_id,
    }


async def persist_specialist_trace(
    *,
    incident_id: Optional[str],
    root_trace_id: Optional[str],
    agent_name: str,
    messages: Iterable[Any],
    raw_response: str,
    tool_failures: Iterable[Dict[str, str]],
) -> Optional[Dict[str, Any]]:
    """Persist one specialist transcript and return its compact reference.

    ``None`` means there is no durable incident identity (the CLI/ad-hoc path),
    so callers should retain the legacy in-state transcript.  Storage failures
    raise, allowing the caller to preserve the same fallback instead of losing
    evidence silently.
    """
    if not incident_id:
        return None
    try:
        incident_uuid = uuid.UUID(str(incident_id))
    except (TypeError, ValueError) as exc:
        raise EvidenceArtifactError("invalid incident id for evidence artifact") from exc

    canonical, compressed, digest, message_count = encode_specialist_trace(
        agent_name=agent_name,
        messages=messages,
        raw_response=raw_response,
        tool_failures=tool_failures,
    )

    async with database.AsyncSessionLocal() as db:
        query = select(models.EvidenceArtifact).where(
            models.EvidenceArtifact.incident_id == incident_uuid,
            models.EvidenceArtifact.kind == SPECIALIST_TRACE_KIND,
            models.EvidenceArtifact.source == agent_name,
            models.EvidenceArtifact.content_sha256 == digest,
        )
        existing = (await db.execute(query)).scalars().first()
        if existing is not None:
            return _reference(
                existing,
                message_count=message_count,
                raw_response_chars=len(str(raw_response or "")),
            )

        artifact = models.EvidenceArtifact(
            incident_id=incident_uuid,
            root_trace_id=str(root_trace_id or "") or None,
            kind=SPECIALIST_TRACE_KIND,
            source=agent_name,
            schema_version=SCHEMA_VERSION,
            content_sha256=digest,
            byte_count=len(canonical),
            stored_byte_count=len(compressed),
            content_encoding=CONTENT_ENCODING,
            payload=compressed,
        )
        db.add(artifact)
        try:
            await db.commit()
            await db.refresh(artifact)
        except IntegrityError:
            # A replay or concurrent worker may have inserted the same content
            # after our initial lookup. The unique content key makes that a
            # reference lookup, not a second artifact.
            await db.rollback()
            existing = (await db.execute(query)).scalars().first()
            if existing is None:
                raise EvidenceArtifactError("artifact conflict could not be resolved")
            artifact = existing
        return _reference(
            artifact,
            message_count=message_count,
            raw_response_chars=len(str(raw_response or "")),
        )


async def load_evidence_artifact(
    *, incident_id: str, artifact_id: str
) -> Dict[str, Any]:
    """Load and integrity-check an artifact within its incident boundary."""
    try:
        incident_uuid = uuid.UUID(str(incident_id))
        artifact_uuid = uuid.UUID(str(artifact_id))
    except (TypeError, ValueError) as exc:
        raise EvidenceArtifactNotFound("invalid evidence artifact identity") from exc

    async with database.AsyncSessionLocal() as db:
        artifact = (
            await db.execute(
                select(models.EvidenceArtifact).where(
                    models.EvidenceArtifact.id == artifact_uuid,
                    models.EvidenceArtifact.incident_id == incident_uuid,
                )
            )
        ).scalars().first()
    if artifact is None:
        raise EvidenceArtifactNotFound("evidence artifact not found")
    if artifact.content_encoding != CONTENT_ENCODING:
        raise EvidenceArtifactError("unsupported evidence artifact encoding")
    try:
        canonical = gzip.decompress(bytes(artifact.payload))
    except (OSError, EOFError) as exc:
        raise EvidenceArtifactError("evidence artifact decompression failed") from exc
    if hashlib.sha256(canonical).hexdigest() != artifact.content_sha256:
        raise EvidenceArtifactError("evidence artifact digest mismatch")
    try:
        payload = json.loads(canonical)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise EvidenceArtifactError("evidence artifact payload is invalid") from exc
    if not isinstance(payload, dict):
        raise EvidenceArtifactError("evidence artifact payload has the wrong shape")
    return payload


# What one read returns. A transcript can hold megabytes of tool output; the
# page needs what was asked and what came back, and is told what was left out.
MAX_VIEW_MESSAGES = 200
MAX_VIEW_TEXT_CHARS = 4000
MAX_VIEW_RESPONSE_CHARS = 20000


def _bounded_text(value: Any, limit: int) -> Dict[str, Any]:
    """Text safe to show: credentials removed first, then cut to `limit`.

    Redacting before the cut matters: a cut through the middle of a credential
    can leave a half that no pattern recognises.
    """
    from .prompt_guard import redact_secrets

    text = redact_secrets(value)
    return {"text": text[:limit], "omitted_chars": max(0, len(text) - limit)}


def _content_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return json.dumps(content, ensure_ascii=False)
    parts = []
    for block in content:
        if isinstance(block, str):
            parts.append(block)
        elif not isinstance(block, dict):
            parts.append(str(block))
        elif isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif isinstance(block.get("thinking"), str):
            parts.append(f"[thinking] {block['thinking']}")
        elif block.get("type") != "tool_use":  # listed under tool_calls
            parts.append(f"[{block.get('type') or 'unknown'} block, not shown]")
    return "\n".join(part for part in parts if part)


def trace_view(payload: Dict[str, Any]) -> Dict[str, Any]:
    """A bounded, credential-free reading of one stored specialist trace.

    Every cut is counted in the result. The stored artifact is unchanged; its
    digest is over the whole transcript, not over this view.
    """
    messages = [m for m in payload.get("messages") or [] if isinstance(m, dict)]
    shown = []
    for message in messages[:MAX_VIEW_MESSAGES]:
        data = message.get("data")
        data = data if isinstance(data, dict) else {"content": data}
        shown.append(
            {
                "type": str(message.get("type") or "unknown"),
                "tool_name": data.get("name") if data.get("tool_call_id") else None,
                "tool_status": data.get("status") if data.get("tool_call_id") else None,
                # Parallel calls answer in any order; the id ties each answer
                # to the call that asked for it.
                "tool_call_id": str(data["tool_call_id"]) if data.get("tool_call_id") else None,
                "content": _bounded_text(
                    _content_text(data.get("content")), MAX_VIEW_TEXT_CHARS
                ),
                "tool_calls": [
                    {
                        "id": str(call["id"]) if call.get("id") else None,
                        "name": str(call.get("name") or "unknown"),
                        "arguments": _bounded_text(
                            json.dumps(call.get("args"), ensure_ascii=False),
                            MAX_VIEW_TEXT_CHARS,
                        ),
                    }
                    for call in data.get("tool_calls") or []
                    if isinstance(call, dict)
                ],
            }
        )
    return {
        "source": str(payload.get("source") or ""),
        "message_count": len(messages),
        "omitted_messages": max(0, len(messages) - MAX_VIEW_MESSAGES),
        "messages": shown,
        "raw_response": _bounded_text(
            payload.get("raw_response"), MAX_VIEW_RESPONSE_CHARS
        ),
        "tool_failures": [
            {
                key: _bounded_text(value, MAX_VIEW_TEXT_CHARS)["text"]
                for key, value in failure.items()
            }
            for failure in payload.get("tool_failures") or []
            if isinstance(failure, dict)
        ],
    }
