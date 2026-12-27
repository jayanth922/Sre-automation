"""Sentinel as an A2A 1.0 agent: other agents can ask it to investigate.

The official SDK owns the wire protocol (JSON-RPC, HTTP+JSON, SSE, version
negotiation, error mapping). This module owns what a request means here:

* A task is an incident. Its state is derived from the incident and its jobs,
  so the same record drives the dashboard, Slack and a peer agent.
* A peer can ask for an investigation, add a note and stop its own request. It
  can never approve a fix: that stays with a signed-in administrator, which
  the protocol expresses as AUTH_REQUIRED.
* A peer sees only incidents it asked about, in the cluster its token names.
* Peer text is untrusted input. It never becomes a label, a runbook or a
  command, and what reaches a prompt goes through the usual sanitizer.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import uuid
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from a2a.helpers.proto_helpers import (
    get_data_parts,
    new_artifact,
    new_data_part,
    new_text_message,
    new_text_part,
)
from a2a.server.context import ServerCallContext
from a2a.server.request_handlers.request_handler import (
    RequestHandler,
    validate_request_params,
)
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.server.routes.common import DefaultServerCallContextBuilder
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.server.routes.rest_routes import create_rest_routes
from a2a.types.a2a_pb2 import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    HTTPAuthSecurityScheme,
    ListTasksResponse,
    Message,
    Role,
    SecurityRequirement,
    SecurityScheme,
    StringList,
    Task,
    TaskArtifactUpdateEvent,
    TaskState,
    TaskStatus,
    TaskStatusUpdateEvent,
)
from a2a.utils.errors import (
    ContentTypeNotSupportedError,
    ExtendedAgentCardNotConfiguredError,
    InternalError,
    InvalidParamsError,
    PushNotificationNotSupportedError,
    TaskNotCancelableError,
    TaskNotFoundError,
    UnsupportedOperationError,
)
from a2a.utils.task import (
    ListTasksCursor,
    apply_history_length,
    decode_list_tasks_cursor,
    encode_list_tasks_cursor,
    validate_history_length,
    validate_page_size,
)
from google.protobuf.json_format import MessageToDict, ParseDict
from sqlalchemy import func, select
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from backend import auth, crud, database, models
from sre_agent.job_store import cancel_incident_investigations
from sre_agent.narration_grounding import _STATUS_FACTS
from sre_agent.prompt_guard import redact_secrets, sanitize_untrusted

logger = logging.getLogger(__name__)

A2A_PATH = "/a2a"
CARD_PATH = "/.well-known/agent-card.json"
TRIGGER = "a2a"

REQUEST_EVENT = "a2a_request"
MESSAGE_EVENT = "a2a_message"
RESULT_EVENT = "a2a_result"
_PEER_ROLE = "peer_agent"

# An investigation spends model budget, so what a peer can start is bounded.
MAX_NEW_TASKS_PER_HOUR = 10
MAX_NOTES_PER_TASK = 20
MAX_TEXT_CHARS = 8000
MAX_MESSAGE_ID_CHARS = 200

POLL_SECONDS = 2.0
# Shorter than the dashboard proxy's 180s limit: a caller that waits gets the
# current task back instead of a dropped connection, and can subscribe or poll.
BLOCKING_SECONDS = 150.0
STREAM_SECONDS = 3600.0
CANCEL_WAIT_SECONDS = 20.0
# The status and the summary are written separately; a result is frozen only
# once the incident has been quiet for this long.
SETTLE_SECONDS = 5.0
# A finished job whose incident never reached a conclusion is a failed run,
# but the status write may still be on its way.
STALLED_SECONDS = 60.0

_S = TaskState
TERMINAL = frozenset(
    {
        _S.TASK_STATE_COMPLETED,
        _S.TASK_STATE_FAILED,
        _S.TASK_STATE_CANCELED,
        _S.TASK_STATE_REJECTED,
    }
)
_LIVE_JOBS = frozenset({models.JobStatus.PENDING.value, models.JobStatus.RUNNING.value})
_BROKEN_JOBS = frozenset(
    {models.JobStatus.FAILED.value, models.JobStatus.DEAD_LETTER.value}
)
_SERVICE = re.compile(r"[a-z0-9](?:[-a-z0-9.]{0,61}[a-z0-9])?")
_HOST = re.compile(r"[A-Za-z0-9.\-]+(?::\d{1,5})?|\[[0-9A-Fa-f:.]+\](?::\d{1,5})?")
_TEXT_MODES = frozenset({"text/plain", "application/json", "text/*", "application/*", "*/*"})


# ---------------------------------------------------------------- credentials


def access_token(cluster_id: uuid.UUID, cluster_token: str) -> str:
    """The bearer token that lets another agent talk to one cluster's Sentinel.

    Derived, so there is nothing to configure or store. It is not the
    Alertmanager token and cannot be turned into it, and it changes with it.
    """
    proof = hmac.new(
        auth.SECRET_KEY.encode(),
        f"sentinel-a2a-v1|{cluster_id}|{cluster_token}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return f"a2a_{cluster_id.hex}_{proof}"


async def _cluster_for_token(token: str) -> Optional[uuid.UUID]:
    parts = token.split("_")
    if len(parts) != 3 or parts[0] != "a2a":
        return None
    try:
        cluster_id = uuid.UUID(hex=parts[1])
    except ValueError:
        return None
    async with database.AsyncSessionLocal() as db:
        cluster = await crud.get_cluster_by_id(db, cluster_id)
        if cluster is None:
            return None
        expected = access_token(cluster.id, cluster.token)
    if hmac.compare_digest(expected.encode(), token.encode()):
        return cluster_id
    return None


class _RequireToken:
    """Authenticate before the SDK reads the request body."""

    def __init__(self, app: Any) -> None:
        self._app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        header = Request(scope).headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        cluster_id = (
            await _cluster_for_token(token.strip()) if scheme.lower() == "bearer" else None
        )
        if cluster_id is None:
            refusal = JSONResponse(
                {"error": "A valid agent access token is required."},
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="sentinel-a2a"'},
            )
            await refusal(scope, receive, send)
            return
        scope["a2a_cluster_id"] = cluster_id
        await self._app(scope, receive, send)


class _ContextBuilder(DefaultServerCallContextBuilder):
    def build(self, request: Request) -> ServerCallContext:
        context = super().build(request)
        # The bearer token has done its job; nothing later needs it.
        context.state["headers"].pop("authorization", None)
        context.state["cluster_id"] = request.scope["a2a_cluster_id"]
        return context


# ----------------------------------------------------------------- agent card


def build_card(base_url: str) -> AgentCard:
    endpoint = f"{base_url}{A2A_PATH}"
    return AgentCard(
        name="Sentinel",
        description=(
            "An SRE agent that investigates incidents in one Kubernetes cluster from "
            "its metrics, logs, cluster state and code changes. It reports the cause "
            "with the evidence for it and proposes a fix. A fix runs only within "
            "that cluster's rules or after one of its administrators approves it."
        ),
        version="1.0.0",
        supported_interfaces=[
            AgentInterface(url=endpoint, protocol_binding=binding, protocol_version="1.0")
            for binding in ("JSONRPC", "HTTP+JSON")
        ],
        capabilities=AgentCapabilities(
            streaming=True, push_notifications=False, extended_agent_card=False
        ),
        security_schemes={
            "clusterToken": SecurityScheme(
                http_auth_security_scheme=HTTPAuthSecurityScheme(
                    scheme="bearer",
                    description=(
                        "The agent access token from the cluster's settings page in Sentinel."
                    ),
                )
            )
        },
        security_requirements=[SecurityRequirement(schemes={"clusterToken": StringList()})],
        default_input_modes=["text/plain", "application/json"],
        default_output_modes=["text/plain", "application/json"],
        skills=[
            AgentSkill(
                id="investigate-incident",
                name="Investigate an incident",
                description=(
                    "Describe a symptom in text. The first line becomes the incident's "
                    "title. An optional data part may carry `service` (its name in the "
                    "cluster) and `severity` (critical, high, medium or low). The result "
                    "is a written conclusion plus the same outcome as data. The task is "
                    "AUTH_REQUIRED while a fix waits for an administrator, who answers "
                    "in Sentinel or Slack; a message to this agent cannot approve it."
                ),
                tags=["sre", "incident-response", "root-cause-analysis", "kubernetes"],
                examples=[
                    "Checkout requests are failing since 14:05 UTC.\n"
                    "About one in four returns a 500 after the last release.",
                ],
            )
        ],
    )


def _base_url(request: Request) -> str:
    """The address the caller used, so nobody has to configure a public URL."""

    def forwarded(name: str) -> str:
        return request.headers.get(name, "").split(",")[0].strip()

    # The dashboard's server replaces x-forwarded-host on what it passes on, so
    # its proxy sends the address it was asked for under a name of its own.
    host = (
        forwarded("x-sentinel-host")
        or forwarded("x-forwarded-host")
        or request.headers.get("host", "")
    )
    if not _HOST.fullmatch(host):
        host = request.url.netloc
    scheme = forwarded("x-forwarded-proto")
    if scheme not in {"http", "https"}:
        scheme = request.url.scheme
    return f"{scheme}://{host}"


async def _agent_card(request: Request) -> JSONResponse:
    # It depends on request headers, so no shared cache may hold it: one
    # caller's forged host must not become another caller's endpoint.
    return JSONResponse(
        agent_card_to_dict(build_card(_base_url(request))),
        headers={"Cache-Control": "private, no-store"},
    )


# ----------------------------------------------------------- incident as task


def _value(item: Any) -> str:
    return str(getattr(item, "value", item) or "")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def task_state(
    status: str, jobs: Sequence[models.Job], now: datetime
) -> tuple["TaskState.ValueType", str]:
    """An incident's state in A2A terms, with one plain sentence about it.

    ``jobs`` are the incident's investigations, oldest first.
    """
    facts = _STATUS_FACTS.get(status)
    sentence = facts.happening if facts else f"the incident is {status or 'unknown'}"
    said = f"{sentence[:1].upper()}{sentence[1:]}."

    if status == "awaiting_approval":
        return _S.TASK_STATE_AUTH_REQUIRED, (
            "A fix is ready and nothing has been changed. An administrator has to "
            "approve or decline it in Sentinel or Slack; it cannot be approved here."
        )
    if status == "remediation_in_progress":
        return _S.TASK_STATE_WORKING, said

    latest = jobs[-1] if jobs else None
    if any(_value(job.status) in _LIVE_JOBS for job in jobs):
        started = any(_value(job.status) == "running" for job in jobs)
        if not started and status == "open":
            return _S.TASK_STATE_SUBMITTED, "The investigation is queued."
        return _S.TASK_STATE_WORKING, "The investigation is running."

    if status in {"pending_acknowledgment", "resolved"}:
        return _S.TASK_STATE_COMPLETED, said
    if status == "remediation_failed":
        return _S.TASK_STATE_FAILED, said
    if status == "verification_unknown":
        # Not COMPLETED: a peer would read that as fixed, and nobody knows.
        return _S.TASK_STATE_FAILED, said
    if latest is not None and _value(latest.status) == "cancelled":
        return _S.TASK_STATE_CANCELED, "The investigation was stopped before it finished."
    if status == "investigated":
        return _S.TASK_STATE_COMPLETED, said
    if latest is None:
        return _S.TASK_STATE_SUBMITTED, "The incident is recorded; no investigation has started."
    ended = latest.completed_at
    if _value(latest.status) in _BROKEN_JOBS or (
        ended is not None and now - ended > timedelta(seconds=STALLED_SECONDS)
    ):
        return _S.TASK_STATE_FAILED, "The investigation ended without a conclusion."
    return _S.TASK_STATE_WORKING, "The investigation is finishing."


@dataclass
class _Record:
    """One incident a peer asked about, as the protocol sees it."""

    task: Task
    events: list[models.IncidentTimelineEvent] = field(default_factory=list)

    @property
    def terminal(self) -> bool:
        return self.task.status.state in TERMINAL

    @property
    def opened_by_peer(self) -> bool:
        return any(
            e.event_type == REQUEST_EVENT and _payload(e).get("opened") for e in self.events
        )

    @property
    def notes(self) -> int:
        return sum(e.event_type == MESSAGE_EVENT for e in self.events)

    def has_message(self, message_id: str) -> bool:
        key = _message_key(message_id)
        return any(_payload(e).get("message_key") == key for e in self.events)


def _payload(event: models.IncidentTimelineEvent) -> dict[str, Any]:
    try:
        found = json.loads(event.payload_json or "{}")
    except ValueError:
        return {}
    return found if isinstance(found, dict) else {}


def _message_key(message_id: str) -> str:
    return hashlib.sha256(message_id.encode()).hexdigest()


def _history(events: Sequence[models.IncidentTimelineEvent], task_id: str) -> list[Message]:
    messages = []
    for event in events:
        payload = _payload(event)
        if event.event_type not in {REQUEST_EVENT, MESSAGE_EVENT} or "text" not in payload:
            continue
        messages.append(
            Message(
                role=Role.ROLE_USER,
                message_id=str(payload.get("message_id") or event.id),
                task_id=task_id,
                context_id=task_id,
                parts=[new_text_part(str(payload["text"]))],
            )
        )
    return messages


def _report(incident: models.Incident, said: str, outcome: Optional[dict[str, Any]]) -> Any:
    outcome = outcome or {}
    check = outcome.get("verification") or {}
    return new_artifact(
        name="Investigation report",
        description="What was found, and what was done about it.",
        artifact_id="report",
        parts=[
            new_text_part(redact_secrets(incident.summary) or said, media_type="text/markdown"),
            new_data_part(
                {
                    "incident_id": str(incident.id),
                    "title": incident.title,
                    "severity": _value(incident.severity),
                    "status": _value(incident.status),
                    "actions": outcome.get("live_results") or [],
                    "verification": check.get("status"),
                }
            ),
        ],
    )


async def _records(
    db: Any, cluster_id: uuid.UUID, task_id: Optional[uuid.UUID] = None
) -> list[_Record]:
    """Every incident a peer asked about in this cluster, or the one named."""
    event = models.IncidentTimelineEvent
    asked = (
        select(event.incident_id)
        .join(models.Incident, models.Incident.id == event.incident_id)
        .where(models.Incident.cluster_id == cluster_id, event.event_type == REQUEST_EVENT)
    )
    if task_id is not None:
        asked = asked.where(event.incident_id == task_id)
    ids = set((await db.execute(asked)).scalars())
    if not ids:
        return []

    events: dict[uuid.UUID, list[models.IncidentTimelineEvent]] = {key: [] for key in ids}
    for row in (
        await db.execute(
            select(event)
            .where(
                event.incident_id.in_(ids),
                event.event_type.in_((REQUEST_EVENT, MESSAGE_EVENT, RESULT_EVENT)),
            )
            .order_by(event.sequence)
        )
    ).scalars():
        events[row.incident_id].append(row)

    records: list[_Record] = []
    unfrozen: list[uuid.UUID] = []
    for key, rows in events.items():
        kept = next((e for e in rows if e.event_type == RESULT_EVENT), None)
        if kept is None:
            unfrozen.append(key)
        else:
            records.append(_Record(ParseDict(_payload(kept)["task"], Task()), rows))
    if not unfrozen:
        return records

    incidents = (
        (await db.execute(select(models.Incident).where(models.Incident.id.in_(unfrozen))))
        .scalars()
        .all()
    )
    last_event = dict(
        (
            await db.execute(
                select(event.incident_id, func.max(event.created_at))
                .where(event.incident_id.in_(unfrozen))
                .group_by(event.incident_id)
            )
        )
        .tuples()
        .all()
    )
    jobs: dict[uuid.UUID, list[models.Job]] = {key: [] for key in unfrozen}
    for job in (
        await db.execute(
            select(models.Job)
            .where(
                models.Job.incident_id.in_(unfrozen),
                models.Job.job_type == models.JobType.INVESTIGATION,
            )
            .order_by(models.Job.created_at, models.Job.id)
        )
    ).scalars():
        jobs[job.incident_id].append(job)

    now = _now()
    outcomes: Optional[dict[uuid.UUID, dict[str, Any]]] = None
    for incident in incidents:
        mine = jobs[incident.id]
        state, said = task_state(_value(incident.status), mine, now)
        moments = [incident.created_at, last_event.get(incident.id)]
        moments += [moment for job in mine for moment in (job.started_at, job.completed_at)]
        changed = max(moment for moment in moments if moment is not None)
        settled = now - changed >= timedelta(seconds=SETTLE_SECONDS)
        if state in TERMINAL and not settled:
            state, said = _S.TASK_STATE_WORKING, "The result is being written."

        ident = str(incident.id)
        status = TaskStatus(
            state=state, message=new_text_message(said, context_id=ident, task_id=ident)
        )
        status.message.message_id = f"{ident}:{_value(incident.status)}:{state}"
        status.timestamp.FromDatetime(changed)
        task = Task(
            id=ident,
            context_id=ident,
            status=status,
            history=_history(events[incident.id], ident),
        )
        if state in TERMINAL:
            if outcomes is None:
                outcomes = await crud.get_incident_outcomes(db, cluster_id)
            if state != _S.TASK_STATE_CANCELED:
                task.artifacts.append(_report(incident, said, outcomes.get(incident.id)))
            task = await _freeze(db, incident.id, task)
        records.append(_Record(task, events[incident.id]))
    return records


async def _freeze(db: Any, incident_id: uuid.UUID, task: Task) -> Task:
    """Keep a finished task as it was first reported.

    A2A tasks do not leave a terminal state, but an incident can: someone may
    reopen it later. The peer's task stays the answer it was given.
    """
    await crud.create_incident_timeline_event(
        db,
        incident_id,
        RESULT_EVENT,
        "system",
        "The result is available to the agent that asked for this investigation.",
        title="Result ready for the other agent",
        payload={"task": MessageToDict(task)},
    )
    event = models.IncidentTimelineEvent
    first = (
        await db.execute(
            select(event)
            .where(event.incident_id == incident_id, event.event_type == RESULT_EVENT)
            .order_by(event.sequence)
            .limit(1)
        )
    ).scalar_one()
    return ParseDict(_payload(first)["task"], Task())


async def _load(cluster_id: uuid.UUID, task_id: str) -> _Record:
    try:
        ident = uuid.UUID(task_id)
    except ValueError:
        raise TaskNotFoundError() from None
    async with database.AsyncSessionLocal() as db:
        found = await _records(db, cluster_id, ident)
    if not found:
        raise TaskNotFoundError()
    return found[0]


# ------------------------------------------------------------------- requests


@dataclass(frozen=True)
class _Ask:
    message_id: str
    text: str
    service: Optional[str]
    severity: Optional[models.IncidentSeverity]

    @property
    def title(self) -> str:
        first = next(line.strip() for line in self.text.splitlines() if line.strip())
        return first[:160]


def _read(message: Message) -> _Ask:
    if message.role != Role.ROLE_USER:
        raise InvalidParamsError(message="A message to this agent must have the user role.")
    if len(message.message_id) > MAX_MESSAGE_ID_CHARS:
        raise InvalidParamsError(message=f"messageId is over {MAX_MESSAGE_ID_CHARS} characters.")
    if any(part.WhichOneof("content") not in {"text", "data"} for part in message.parts):
        raise ContentTypeNotSupportedError(
            message="Only text parts and JSON data parts are accepted."
        )
    raw = "\n".join(p.text for p in message.parts if p.WhichOneof("content") == "text")
    if len(raw) > MAX_TEXT_CHARS:
        raise InvalidParamsError(message=f"The text is over {MAX_TEXT_CHARS} characters.")
    # "Labels:" introduces trusted alert labels in a stored description, so a
    # peer's text must not contain that marker.
    text = re.sub(r"(?i)labels\s*:", "labels -", sanitize_untrusted(raw, max_len=None)).strip()
    if not text:
        raise InvalidParamsError(message="Describe the problem in a text part.")

    hints: dict[str, Any] = {}
    for data in get_data_parts(message.parts):
        if not isinstance(data, dict):
            raise InvalidParamsError(message="A data part must be a JSON object.")
        hints.update(data)
    unknown = sorted(set(hints) - {"service", "severity"})
    if unknown:
        raise InvalidParamsError(message="A data part may carry only `service` and `severity`.")
    service = hints.get("service")
    if service is not None and not (isinstance(service, str) and _SERVICE.fullmatch(service)):
        raise InvalidParamsError(message="`service` must be a Kubernetes service name.")
    severity = hints.get("severity")
    if severity is not None:
        try:
            severity = models.IncidentSeverity(severity)
        except ValueError:
            raise InvalidParamsError(
                message="`severity` must be critical, high, medium or low."
            ) from None
    return _Ask(message.message_id, text, service, severity)


async def _incident_for_message(
    db: Any, cluster_id: uuid.UUID, message_id: str
) -> Optional[models.Incident]:
    event = models.IncidentTimelineEvent
    return (
        await db.execute(
            select(models.Incident)
            .join(event, event.incident_id == models.Incident.id)
            .where(
                models.Incident.cluster_id == cluster_id,
                event.event_type == REQUEST_EVENT,
                event.payload_json.contains(_message_key(message_id)),
            )
            .limit(1)
        )
    ).scalar_one_or_none()


async def _opened_last_hour(db: Any, cluster_id: uuid.UUID) -> int:
    event = models.IncidentTimelineEvent
    return (
        await db.execute(
            select(func.count())
            .select_from(event)
            .join(models.Incident, models.Incident.id == event.incident_id)
            .where(
                models.Incident.cluster_id == cluster_id,
                event.event_type == REQUEST_EVENT,
                event.payload_json.contains('"opened": true'),
                event.created_at >= _now() - timedelta(hours=1),
            )
        )
    ).scalar_one()


async def _start(cluster_id: uuid.UUID, ask: _Ask) -> str | Message:
    """Open or join an incident. Returns its id, or a message when declined."""
    async with database.AsyncSessionLocal() as db:
        cluster = await crud.get_cluster_by_id(db, cluster_id)
        if cluster is None:
            raise TaskNotFoundError()
        organization_id = cluster.org_id
        # One intake at a time per cluster: the repeat, duplicate and hourly
        # checks below are all check-then-create. The commit releases it.
        await crud.lock_incident_dedup(db, cluster_id, "a2a-intake")
        incident = await _incident_for_message(db, cluster_id, ask.message_id)
        if incident is None:
            # Joining an alert's incident is fine. Opening one under an alert's
            # name is not: later alerts would fold into it unexamined.
            title = f"Agent request: {ask.title}"
            incident = await crud.find_duplicate_incident(
                db, cluster_id, ask.title
            ) or await crud.find_duplicate_incident(db, cluster_id, title)
            opened = incident is None
            if incident is None:
                if await _opened_last_hour(db, cluster_id) >= MAX_NEW_TASKS_PER_HOUR:
                    return new_text_message(
                        "Not started. This cluster accepts at most "
                        f"{MAX_NEW_TASKS_PER_HOUR} new investigations an hour from other "
                        "agents. Nothing was recorded; send the request again later."
                    )
                incident = models.Incident(
                    title=title,
                    description=ask.text,
                    severity=ask.severity or models.IncidentSeverity.MEDIUM,
                    cluster_id=cluster_id,
                )
                db.add(incident)
                await db.flush()
            said = (
                "Another agent asked for this investigation."
                if opened
                else "Another agent reported the same problem and is following this incident."
            )
            if opened and ask.severity is None:
                said += " It gave no severity, so medium was used."
            await crud.create_incident_timeline_event(
                db,
                incident.id,
                REQUEST_EVENT,
                _PEER_ROLE,
                f"{said}\n\n{ask.text}",
                title="Request from another agent",
                payload={
                    "message_key": _message_key(ask.message_id),
                    "message_id": ask.message_id,
                    "text": ask.text,
                    "opened": opened,
                },
            )
            if opened:
                await crud.create_audit_event(
                    db,
                    cluster_id,
                    "a2a_investigation_requested",
                    f"incident/{incident.id}",
                    "ACCEPTED",
                    actor_type="PEER_AGENT",
                    actor_id="a2a",
                )
        # No job means this is new, or an earlier attempt could not queue it.
        # Recording the request committed, which let the lock go: take it again, or
        # a repeat that arrives now also finds no job and queues a second one.
        await crud.lock_incident_dedup(db, cluster_id, "a2a-intake")
        queued = await db.execute(
            select(models.Job.id).where(models.Job.incident_id == incident.id).limit(1)
        )
        finished = _value(incident.status) not in {"open", "investigating"}
        if queued.first() is None and not finished:
            await _queue(db, cluster_id, organization_id, incident, ask)
        return str(incident.id)


async def _queue(
    db: Any,
    cluster_id: uuid.UUID,
    organization_id: uuid.UUID,
    incident: models.Incident,
    ask: _Ask,
) -> None:
    from sre_agent.job_worker import enqueue_and_kick

    severity = _value(incident.severity)
    labels = {"alertname": incident.title, "severity": severity, "source": TRIGGER}
    if ask.service:
        labels["service"] = ask.service
    try:
        await enqueue_and_kick(
            db=db,
            cluster_id=cluster_id,
            organization_id=organization_id,
            incident_id=incident.id,
            alert_name=incident.title,
            # Both are always set: when either is missing the runtime fills it
            # in from the description, and here the description is a peer's.
            alert_labels=labels,
            alert_annotations={"summary": ask.title, "description": ask.text},
            alert_severity=severity,
            triggered_by=TRIGGER,
        )
    except Exception:
        logger.exception("Could not queue the investigation a peer agent asked for")
        raise InternalError(
            message=(
                "The incident was recorded, but its investigation could not be queued. "
                "Send the same message again to retry."
            )
        ) from None


async def _add_note(record: _Record, ask: _Ask) -> None:
    if record.notes >= MAX_NOTES_PER_TASK:
        raise UnsupportedOperationError(
            message=f"This task already has {MAX_NOTES_PER_TASK} added messages."
        )
    async with database.AsyncSessionLocal() as db:
        await crud.create_incident_timeline_event(
            db,
            uuid.UUID(record.task.id),
            MESSAGE_EVENT,
            _PEER_ROLE,
            ask.text,
            title="Note from another agent",
            payload={
                "message_key": _message_key(ask.message_id),
                "message_id": ask.message_id,
                "text": ask.text,
            },
        )


class SentinelRequestHandler(RequestHandler):
    """A2A operations over Sentinel's own records; no second task store."""

    @staticmethod
    def _cluster(context: ServerCallContext) -> uuid.UUID:
        return context.state["cluster_id"]

    async def _accept(self, params: Any, context: ServerCallContext) -> _Record | Message:
        config = params.configuration
        if config.HasField("task_push_notification_config"):
            raise PushNotificationNotSupportedError()
        validate_history_length(config)
        if config.accepted_output_modes and not _TEXT_MODES & set(config.accepted_output_modes):
            raise ContentTypeNotSupportedError(
                message="Results are text/plain and application/json."
            )
        message = params.message
        ask = _read(message)
        cluster_id = self._cluster(context)
        if message.task_id:
            record = await _load(cluster_id, message.task_id)
            if message.context_id and message.context_id != record.task.context_id:
                raise InvalidParamsError(message="contextId does not belong to this task.")
            if record.has_message(ask.message_id):
                return record
            if record.terminal:
                raise UnsupportedOperationError(
                    message="This task is finished. Send a message without a taskId to start another."
                )
            await _add_note(record, ask)
            return await _load(cluster_id, message.task_id)
        if message.context_id:
            raise InvalidParamsError(
                message="This agent creates the contextId. Leave it out of a new request."
            )
        started = await _start(cluster_id, ask)
        return started if isinstance(started, Message) else await _load(cluster_id, started)

    @validate_request_params
    async def on_message_send(self, params: Any, context: ServerCallContext) -> Task | Message:
        accepted = await self._accept(params, context)
        if isinstance(accepted, Message):
            return accepted
        record = accepted
        if not params.configuration.return_immediately:
            deadline = asyncio.get_running_loop().time() + BLOCKING_SECONDS
            while not (
                record.terminal or record.task.status.state == _S.TASK_STATE_AUTH_REQUIRED
            ):
                if asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(POLL_SECONDS)
                record = await _load(self._cluster(context), record.task.id)
        return apply_history_length(record.task, params.configuration)

    async def _follow(
        self, record: _Record, cluster_id: uuid.UUID, config: Any = None
    ) -> AsyncGenerator[Any, None]:
        yield apply_history_length(record.task, config)
        seen = record.task.status
        deadline = asyncio.get_running_loop().time() + STREAM_SECONDS
        while not record.terminal and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(POLL_SECONDS)
            try:
                record = await _load(cluster_id, record.task.id)
            except TaskNotFoundError:
                return
            task = record.task
            for artifact in task.artifacts:
                yield TaskArtifactUpdateEvent(
                    task_id=task.id,
                    context_id=task.context_id,
                    artifact=artifact,
                    last_chunk=True,
                )
            if (task.status.state, task.status.message.parts[0].text) != (
                seen.state,
                seen.message.parts[0].text,
            ):
                seen = task.status
                yield TaskStatusUpdateEvent(
                    task_id=task.id, context_id=task.context_id, status=seen
                )

    @validate_request_params
    async def on_message_send_stream(
        self, params: Any, context: ServerCallContext
    ) -> AsyncGenerator[Any, None]:
        accepted = await self._accept(params, context)
        if isinstance(accepted, Message):
            yield accepted
            return
        async for event in self._follow(
            accepted, self._cluster(context), params.configuration
        ):
            yield event

    @validate_request_params
    async def on_subscribe_to_task(
        self, params: Any, context: ServerCallContext
    ) -> AsyncGenerator[Any, None]:
        record = await _load(self._cluster(context), params.id)
        if record.terminal:
            raise UnsupportedOperationError(message="This task is finished; get it instead.")
        async for event in self._follow(record, self._cluster(context)):
            yield event

    @validate_request_params
    async def on_get_task(self, params: Any, context: ServerCallContext) -> Task | None:
        validate_history_length(params)
        record = await _load(self._cluster(context), params.id)
        return apply_history_length(record.task, params)

    @validate_request_params
    async def on_list_tasks(self, params: Any, context: ServerCallContext) -> ListTasksResponse:
        validate_history_length(params)
        size = params.page_size if params.HasField("page_size") else 50
        validate_page_size(size)
        cursor = None
        if params.page_token:
            cursor = decode_list_tasks_cursor(params.page_token)
            if cursor is None:
                raise InvalidParamsError(message="The page token is not valid.")
        async with database.AsyncSessionLocal() as db:
            tasks = [r.task for r in await _records(db, self._cluster(context))]
        if params.context_id:
            tasks = [t for t in tasks if t.context_id == params.context_id]
        if params.status:
            tasks = [t for t in tasks if t.status.state == params.status]
        if params.HasField("status_timestamp_after"):
            after = params.status_timestamp_after.ToNanoseconds()
            tasks = [t for t in tasks if t.status.timestamp.ToNanoseconds() >= after]

        def position(task: Task) -> ListTasksCursor:
            return ListTasksCursor(task.status.timestamp.ToNanoseconds(), task.id)

        tasks.sort(key=lambda t: position(t).sort_key(), reverse=True)
        total = len(tasks)
        if cursor is not None:
            tasks = [t for t in tasks if position(t).sort_key() < cursor.sort_key()]
        page = tasks[:size]
        return ListTasksResponse(
            tasks=[apply_history_length(t, params) for t in page],
            next_page_token=(
                encode_list_tasks_cursor(position(page[-1])) if len(tasks) > size else ""
            ),
            page_size=size,
            total_size=total,
        )

    @validate_request_params
    async def on_cancel_task(self, params: Any, context: ServerCallContext) -> Task | None:
        cluster_id = self._cluster(context)
        record = await _load(cluster_id, params.id)
        if record.terminal:
            raise TaskNotCancelableError(message="This task is already finished.")
        if not record.opened_by_peer:
            raise TaskNotCancelableError(
                message="This investigation was not started by an agent request, so it keeps running."
            )
        incident_id = uuid.UUID(record.task.id)
        async with database.AsyncSessionLocal() as db:
            stopped = await cancel_incident_investigations(db, incident_id)
            if not stopped:
                raise TaskNotCancelableError(
                    message="No investigation is running, so there is nothing to stop."
                )
            await crud.create_incident_timeline_event(
                db,
                incident_id,
                "status",
                _PEER_ROLE,
                "The agent that asked for this investigation asked to stop it.",
                title="Stopped by the other agent",
            )
            await crud.create_audit_event(
                db,
                cluster_id,
                "a2a_investigation_cancelled",
                f"incident/{incident_id}",
                "ACCEPTED",
                actor_type="PEER_AGENT",
                actor_id="a2a",
            )
        # A running investigation notices at its next heartbeat.
        deadline = asyncio.get_running_loop().time() + CANCEL_WAIT_SECONDS
        record = await _load(cluster_id, params.id)
        while not record.terminal and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(POLL_SECONDS)
            record = await _load(cluster_id, params.id)
        return record.task

    async def on_create_task_push_notification_config(self, params: Any, context: Any) -> Any:
        raise PushNotificationNotSupportedError()

    async def on_get_task_push_notification_config(self, params: Any, context: Any) -> Any:
        raise PushNotificationNotSupportedError()

    async def on_list_task_push_notification_configs(self, params: Any, context: Any) -> Any:
        raise PushNotificationNotSupportedError()

    async def on_delete_task_push_notification_config(self, params: Any, context: Any) -> None:
        raise PushNotificationNotSupportedError()

    async def on_get_extended_agent_card(self, params: Any, context: Any) -> AgentCard:
        raise ExtendedAgentCardNotConfiguredError()


def create_a2a_routes() -> list[Route]:
    """The public card, and both bindings behind the cluster's agent token."""
    handler = SentinelRequestHandler()
    builder = _ContextBuilder()
    protected = [
        *create_jsonrpc_routes(handler, A2A_PATH, context_builder=builder),
        *create_rest_routes(handler, context_builder=builder, path_prefix=A2A_PATH),
    ]
    for route in protected:
        route.app = _RequireToken(route.app)  # type: ignore[attr-defined]
    return [Route(CARD_PATH, _agent_card, methods=["GET"]), *protected]  # type: ignore[list-item]
