import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional
from sqlalchemy.future import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import delete, func, or_, text, update
from sqlalchemy.exc import IntegrityError
from backend import auth, crypto, models, schemas
import uuid

logger = logging.getLogger(__name__)


async def get_user_by_email(db: AsyncSession, email: str):
    result = await db.execute(select(models.User).filter(models.User.email == email))
    return result.scalars().first()


async def create_org(db: AsyncSession, org: schemas.OrgCreate):
    # Generate API Key
    api_key = f"org_{uuid.uuid4().hex}"
    db_org = models.Organization(name=org.name, api_key=api_key)
    db.add(db_org)
    await db.commit()
    await db.refresh(db_org)
    return db_org


async def get_org_by_name(db: AsyncSession, name: str):
    result = await db.execute(
        select(models.Organization).filter(models.Organization.name == name)
    )
    return result.scalars().first()


async def get_org_by_id(db: AsyncSession, org_id: uuid.UUID):
    result = await db.execute(
        select(models.Organization).filter(models.Organization.id == org_id)
    )
    return result.scalars().first()


async def get_org_by_slack_team_id(db: AsyncSession, slack_team_id: str):
    result = await db.execute(
        select(models.Organization).filter(
            models.Organization.slack_team_id == slack_team_id
        )
    )
    return result.scalars().first()


async def get_orgs_with_slack_bot_token(db: AsyncSession):
    """Every organization that connected Slack, oldest first."""
    result = await db.execute(
        select(models.Organization)
        .filter(models.Organization.slack_bot_token.isnot(None))
        .order_by(models.Organization.created_at)
    )
    return list(result.scalars().all())


async def set_org_slack_installation(
    db: AsyncSession,
    org_id: uuid.UUID,
    *,
    bot_token: str,
    team_id: str,
    app_token: str,
    channel: str,
):
    org = await get_org_by_id(db, org_id)
    if not org:
        return None
    org.slack_bot_token = bot_token
    org.slack_team_id = team_id
    org.slack_app_token = app_token
    org.slack_channel = channel
    await db.commit()
    await db.refresh(org)
    return org


async def set_org_langfuse_config(
    db: AsyncSession, org_id: uuid.UUID, *, public_key: str, secret_key: str, host: Optional[str]
):
    org = await get_org_by_id(db, org_id)
    if not org:
        return None
    org.langfuse_public_key = public_key
    org.langfuse_secret_key = secret_key
    org.langfuse_host = host
    # ExecutionContext snapshots these org-level keys into its credentials and
    # the agent runtime is cached by ``ExecutionContext.fingerprint()``, which
    # only sees *cluster* versions. Without this bump, entering Langfuse keys
    # silently does nothing for in-flight traffic until the API restarts.
    clusters = (
        (await db.execute(select(models.Cluster).where(models.Cluster.org_id == org_id)))
        .scalars()
        .all()
    )
    for cluster in clusters:
        cluster.execution_context_version = (cluster.execution_context_version or 0) + 1
    await db.commit()
    await db.refresh(org)
    return org


# Arbitrary, but every process that claims must agree on it.
_CLAIM_LOCK_KEY = 8273641905


async def count_users(db: AsyncSession) -> int:
    """How many accounts exist anywhere on this installation.

    Zero is the definition of "unclaimed" for the first-run setup route, so
    this deliberately counts across every organisation rather than within one.
    """
    result = await db.execute(select(func.count()).select_from(models.User))
    return int(result.scalar_one())


async def lock_for_claim(db: AsyncSession) -> None:
    """Make concurrent first-run claims mutually exclusive.

    Two requests arriving together would each see an empty users table and each
    create an organisation, leaving the install with two founding admins who
    cannot see each other's data. The lock is held until the transaction that
    creates the first user commits, so the loser of the race then observes that
    user and is refused.

    Postgres-only; on any other dialect this is a no-op, which is correct,
    because nothing there runs the API as concurrent processes.
    """
    try:
        dialect = db.get_bind().dialect.name
    except Exception:  # pragma: no cover - a session with no bind yet
        return
    if dialect == "postgresql":
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:key)"), {"key": _CLAIM_LOCK_KEY}
        )


async def create_user(db: AsyncSession, user: schemas.UserCreate):
    """Register a founding admin in a new organization.

    Registration never joins an organization by a caller-supplied name. Joining
    an existing organization is exclusively handled by invitation acceptance.
    """
    existing = await get_user_by_email(db, user.email)
    if existing:
        raise ValueError(f"User with email {user.email} already exists")

    db_org = models.Organization(
        name=user.org_name,
        api_key=f"org_{uuid.uuid4().hex}",
    )
    db.add(db_org)
    await db.flush()

    hashed_password = auth.get_password_hash(user.password)
    db_user = models.User(
        email=user.email,
        hashed_password=hashed_password,
        full_name=user.full_name,
        role=models.UserRole.ADMIN,
        org_id=db_org.id,
    )
    db.add(db_user)
    await db.commit()
    await db.refresh(db_user)
    return db_user


async def get_user_by_id(db: AsyncSession, user_id: uuid.UUID):
    result = await db.execute(select(models.User).filter(models.User.id == user_id))
    return result.scalars().first()


async def get_users_for_org(db: AsyncSession, org_id: uuid.UUID):
    """All users in an org, newest first."""
    result = await db.execute(
        select(models.User)
        .filter(models.User.org_id == org_id)
        .order_by(models.User.created_at.asc())
    )
    return result.scalars().all()


async def count_active_admins(db: AsyncSession, org_id: uuid.UUID) -> int:
    """How many active admins the org has — used to prevent lockout."""
    result = await db.execute(
        select(func.count())
        .select_from(models.User)
        .filter(
            models.User.org_id == org_id,
            models.User.role == models.UserRole.ADMIN,
            models.User.is_active == True,  # noqa: E712
        )
    )
    return int(result.scalar_one())


async def update_user_role(db: AsyncSession, user: models.User, role: models.UserRole):
    user.role = role
    await db.commit()
    await db.refresh(user)
    return user


async def set_user_active(db: AsyncSession, user: models.User, is_active: bool):
    user.is_active = is_active
    if not is_active:
        # Revoke all refresh sessions so a deactivated user is logged out.
        await revoke_all_user_refresh_sessions(db, user.id)
    await db.commit()
    await db.refresh(user)
    return user


async def get_clusters_for_org(db: AsyncSession, org_id: uuid.UUID):
    result = await db.execute(
        select(models.Cluster).filter(models.Cluster.org_id == org_id)
    )
    return result.scalars().all()


async def create_cluster(
    db: AsyncSession, cluster: schemas.ClusterCreate, org_id: uuid.UUID
):
    import json as _json

    cluster_token = f"cl_{uuid.uuid4().hex}"
    db_cluster = models.Cluster(
        name=cluster.name,
        org_id=org_id,
        token=cluster_token,
        token_hash=crypto.credential_lookup_hash(cluster_token),
        key_version=crypto.current_key_version(),
        execution_context_version=1,
        status=models.ClusterStatus.OFFLINE,
        prometheus_url=cluster.prometheus_url,
        loki_url=cluster.loki_url,
        k8s_api_server=cluster.k8s_api_server,
        k8s_token=cluster.k8s_token,
        k8s_ca_cert=cluster.k8s_ca_cert or None,
        github_token=cluster.github_token,
        github_repo=cluster.github_repo,
        notion_api_key=cluster.notion_api_key,
        notion_database_id=cluster.notion_database_id,
        metrics_config=(
            _json.dumps(cluster.metrics_config) if cluster.metrics_config else None
        ),
        namespace=cluster.namespace or None,
        llm_provider=cluster.llm_provider or None,
        # The router picks every model when it is on; see update_cluster.
        llm_model=None if cluster.llm_router_enabled else (cluster.llm_model or None),
        llm_base_url=cluster.llm_base_url or None,
        llm_api_key=cluster.llm_api_key or None,
        llm_router_enabled=bool(cluster.llm_router_enabled),
        # Operational policy, as update_cluster stores it.
        approval_ttl_minutes=cluster.approval_ttl_minutes or None,
        sandbox_runner_image=(cluster.sandbox_runner_image or "").strip() or None,
        live_fixes_enabled=bool(cluster.live_fixes_enabled),
    )
    if db_cluster.llm_provider:
        from sre_agent.cluster_context import resolve_authorized_llm

        resolve_authorized_llm(db_cluster)
    db.add(db_cluster)
    await db.commit()
    await db.refresh(db_cluster)
    return db_cluster, cluster_token


def _require_key_for_new_model_host(cluster: models.Cluster, data: dict) -> None:
    """Refuse to point a saved model key at a different host.

    The key is write-only: nobody can read it back. Changing only the base URL
    would hand it to whatever host the new URL names.
    """
    from sre_agent.anthropic_models import ANTHROPIC_API_BASE
    from sre_agent.cluster_context import UnauthorizedLLMConfigError
    from sre_agent.tenant_url import url_origin

    new_url = (data.get("llm_base_url") or "").strip()
    if not new_url or not cluster.llm_api_key or data.get("llm_api_key"):
        return
    if url_origin(new_url) != url_origin(cluster.llm_base_url or ANTHROPIC_API_BASE):
        raise UnauthorizedLLMConfigError(
            "Enter the API key again to change the LLM base URL: the saved key is "
            "not sent to a new address. Nothing was saved."
        )


async def update_cluster(
    db: AsyncSession,
    cluster_id: uuid.UUID,
    org_id: uuid.UUID,
    update: "schemas.ClusterUpdate",
):
    import json as _json

    cluster = await get_cluster_by_id(db, cluster_id)
    if not cluster or cluster.org_id != org_id:
        return None
    data = update.model_dump(exclude_unset=True)
    _require_key_for_new_model_host(cluster, data)
    credential_fields = {
        "k8s_token",
        "github_token",
        "notion_api_key",
        "llm_api_key",
    }
    for field in (
        "name",
        "prometheus_url",
        "loki_url",
        "k8s_api_server",
        "k8s_token",
        "k8s_ca_cert",
        "github_token",
        "github_repo",
        "notion_api_key",
        "notion_database_id",
        "llm_router_enabled",
        "live_fixes_enabled",
    ):
        if field in data and data[field] is not None:
            setattr(cluster, field, data[field])
    # Scope: an explicitly-sent empty string clears namespace (revert to
    # whole-cluster). LLM override: an explicitly-sent empty string clears the
    # field too, leaving the cluster with no explicit LLM provider — there is
    # no platform-default fallback, so investigations refuse clearly at run
    # time (resolve_authorized_llm) until one is set again.
    # Policy settings clear the same way: sending them empty means "stop
    # overriding", which puts the cluster back on the deployment default
    # rather than pinning whatever the default happened to be on save day.
    for field in (
        "namespace",
        "llm_provider",
        "llm_model",
        "llm_base_url",
        "llm_api_key",
        "approval_ttl_minutes",
        "sandbox_runner_image",
    ):
        if field in data:
            value = data[field]
            setattr(cluster, field, (value.strip() if isinstance(value, str) else value) or None)
    # Dynamic routing owns model choice, so a cluster with the router on keeps
    # no static model, whatever the request sent. Switching the router back
    # off leaves the model empty until one is picked again.
    model_dropped = bool(cluster.llm_router_enabled and cluster.llm_model)
    if model_dropped:
        cluster.llm_model = None
    # Refuse configs the runtime would reject at investigation start — but
    # only when an override is actually being set; clearing back to
    # "unconfigured" is allowed without validating a provider that isn't there.
    if cluster.llm_provider and any(
        field in data for field in ("llm_provider", "llm_model", "llm_base_url", "llm_api_key")
    ):
        from sre_agent.cluster_context import resolve_authorized_llm

        resolve_authorized_llm(cluster)
    # Everything a cached agent runtime was built from. The cache key holds no
    # credential or credential target, so a field missing here is saved but
    # not used until the process restarts.
    context_fields = credential_fields | {
        "prometheus_url",
        "loki_url",
        "k8s_api_server",
        "k8s_ca_cert",
        "github_repo",
        "notion_database_id",
        "namespace",
        "llm_provider",
        "llm_model",
        "llm_base_url",
        "llm_router_enabled",
        "live_fixes_enabled",
    }
    if credential_fields.intersection(data):
        cluster.key_version = crypto.current_key_version()
    if model_dropped or context_fields.intersection(data):
        cluster.execution_context_version = (cluster.execution_context_version or 0) + 1
    if "metrics_config" in data:
        cluster.metrics_config = (
            _json.dumps(data["metrics_config"]) if data["metrics_config"] else None
        )
    await db.commit()
    await db.refresh(cluster)
    return cluster


async def get_cluster_by_token(db: AsyncSession, token: str):
    token_hash = crypto.credential_lookup_hash(token)
    result = await db.execute(
        select(models.Cluster).filter(models.Cluster.token_hash == token_hash)
    )
    return result.scalars().first()


async def get_cluster_by_id(db: AsyncSession, cluster_id: uuid.UUID):
    result = await db.execute(
        select(models.Cluster).filter(models.Cluster.id == cluster_id)
    )
    return result.scalars().first()


async def update_cluster_heartbeat(
    db: AsyncSession,
    cluster_id: uuid.UUID,
    *,
    source: str,
    reason: Optional[str] = None,
):
    """Record an observed connectivity signal and derive status from it."""
    from sre_agent.cluster_heartbeat import (
        HEARTBEAT_SOURCE_ALERTMANAGER,
        evaluate_heartbeat,
    )

    now = datetime.now(timezone.utc)
    evaluation = evaluate_heartbeat(now, source=source, now=now)
    values = {
        "last_heartbeat": now,
        "status": evaluation.status,
        "heartbeat_source": source,
        "heartbeat_reason": reason or evaluation.reason,
    }
    if source == HEARTBEAT_SOURCE_ALERTMANAGER:
        values["last_alert_at"] = now
    stmt = (
        models.Cluster.__table__.update()
        .where(models.Cluster.id == cluster_id)
        .values(**values)
    )
    await db.execute(stmt)
    await db.commit()

async def reconcile_cluster_heartbeats(db: AsyncSession) -> int:
    """Reclassify cluster status from stored heartbeats without refreshing them."""
    from sre_agent.cluster_heartbeat import evaluate_heartbeat

    result = await db.execute(select(models.Cluster))
    clusters = result.scalars().all()
    updated = 0
    now = datetime.now(timezone.utc)
    for cluster in clusters:
        if cluster.status == models.ClusterStatus.MAINTENANCE:
            continue
        evaluation = evaluate_heartbeat(
            cluster.last_heartbeat,
            source=cluster.heartbeat_source,
            now=now,
        )
        if (
            cluster.status == evaluation.status
            and (cluster.heartbeat_reason or None) == evaluation.reason
        ):
            continue
        cluster.status = evaluation.status
        cluster.heartbeat_reason = evaluation.reason
        updated += 1
    if updated:
        await db.commit()
    return updated

_ACTIVE_INCIDENT_STATUSES = (
    models.IncidentStatus.OPEN,
    models.IncidentStatus.INVESTIGATING,
    models.IncidentStatus.INVESTIGATED,
    models.IncidentStatus.AWAITING_APPROVAL,
    models.IncidentStatus.REMEDIATION_IN_PROGRESS,
    models.IncidentStatus.REMEDIATION_FAILED,
    models.IncidentStatus.VERIFICATION_UNKNOWN,
    models.IncidentStatus.PENDING_ACKNOWLEDGMENT,
)


# Namespaces the advisory-lock keyspace so an unrelated feature that also
# takes advisory locks can never collide with incident dedup.
_INCIDENT_DEDUP_LOCK_NAMESPACE = b"sentinel.incident_dedup.v1"


def incident_dedup_lock_key(cluster_id: Any, title: str) -> int:
    """A stable signed 64-bit advisory-lock key for one (cluster, alert title).

    Keyed in Python rather than with Postgres' ``hashtext`` so the value is
    reproducible in a test and does not depend on an undocumented server
    builtin.
    """
    digest = hashlib.blake2b(
        f"{cluster_id}\x00{title}".encode("utf-8"),
        key=_INCIDENT_DEDUP_LOCK_NAMESPACE,
        digest_size=8,
    ).digest()
    return int.from_bytes(digest, "big", signed=True)


def _dialect_name(db: AsyncSession) -> str:
    try:
        bind = db.get_bind()
    except Exception:  # a fake/unbound session in a unit test
        return ""
    return getattr(getattr(bind, "dialect", None), "name", "") or ""


async def lock_incident_dedup(db: AsyncSession, cluster_id: Any, title: str) -> bool:
    """Serialize "is this alert already open?" against concurrent webhooks.

    ``find_duplicate_incident`` followed by ``create_incident`` is a
    check-then-create, and Alertmanager can land the same alert group on the
    API more than once at a time. Sequentially the dedup is airtight; run
    concurrently, every request's lookup returns nothing before any of them
    commits, and each opens its own incident. That is how one
    a slow-query alert firing produced three incidents 330 ms apart —
    three Slack war rooms, three investigations and three approval prompts for
    one condition, on a product where Slack is the only channel.

    A transaction-scoped advisory lock closes the window without a schema
    change or a backfill: it is released by the very commit that makes the new
    incident visible, so the next waiter's lookup finds it. Call it
    immediately before the lookup and let ``create_incident``'s commit end it —
    nothing slow (correlation, job enqueue) should run while it is held.

    Returns True when the lock was really taken. Non-Postgres binds have no
    advisory locks, so they keep today's best-effort behaviour rather than
    failing; the caller is told, and must not report a guarantee it lacks.
    """
    if _dialect_name(db) != "postgresql":
        return False
    await db.execute(
        text("SELECT pg_advisory_xact_lock(:key)"),
        {"key": incident_dedup_lock_key(cluster_id, title)},
    )
    return True


async def find_duplicate_incident(
    db: AsyncSession,
    cluster_id: uuid.UUID,
    title: str,
    window_minutes: Optional[int] = None,
) -> Optional[models.Incident]:
    """Return an existing open-lifecycle incident with the same title, if any.

    Dedup collapses a re-firing alert into the incident already tracking it for as
    long as that incident stays active — not just within a short window — so a
    long-running condition never spawns duplicates. Resolved incidents don't
    match, so a genuinely new occurrence after resolution opens a fresh incident.
    (window_minutes is optional and only narrows the lookback if explicitly set.)
    """
    return await find_active_incident_by_title(
        db, cluster_id, title, window_minutes=window_minutes
    )


async def find_active_incident_by_title(
    db: AsyncSession,
    cluster_id: uuid.UUID,
    title: str,
    window_minutes: Optional[int] = None,
) -> Optional[models.Incident]:
    """Return the newest non-resolved incident with the same title, if any."""
    filters = [
        models.Incident.cluster_id == cluster_id,
        models.Incident.title == title,
        models.Incident.status.in_(_ACTIVE_INCIDENT_STATUSES),
    ]
    if window_minutes:
        filters.append(
            models.Incident.created_at
            >= datetime.now(timezone.utc) - timedelta(minutes=window_minutes)
        )
    result = await db.execute(
        select(models.Incident)
        .filter(*filters)
        .order_by(models.Incident.created_at.desc())
        .limit(1)
    )
    return result.scalars().first()


async def find_active_incident_with_folded_alert(
    db: AsyncSession,
    cluster_id: uuid.UUID,
    title: str,
) -> Optional[models.Incident]:
    """The newest non-resolved incident that `title` was folded into, if any.

    A folded alert has no incident of its own, so title dedup cannot see it;
    the fold's timeline event is the only record that it already belongs
    somewhere. Matched on the serialized payload, which
    `create_incident_timeline_event` writes with `json.dumps` defaults — the
    same encoding used for the needle here.
    """
    needle = f'"folded_title": {json.dumps(title)}'
    result = await db.execute(
        select(models.Incident)
        .join(
            models.IncidentTimelineEvent,
            models.IncidentTimelineEvent.incident_id == models.Incident.id,
        )
        .filter(
            models.Incident.cluster_id == cluster_id,
            models.Incident.status.in_(_ACTIVE_INCIDENT_STATUSES),
            models.IncidentTimelineEvent.event_type == "correlated_alert_folded",
            models.IncidentTimelineEvent.payload_json.contains(
                needle, autoescape=True
            ),
        )
        .order_by(models.IncidentTimelineEvent.created_at.desc())
        .limit(1)
    )
    return result.scalars().first()


async def list_active_incidents_for_cluster(
    db: AsyncSession,
    cluster_id: uuid.UUID,
    exclude_incident_id: Optional[uuid.UUID] = None,
) -> List[models.Incident]:
    """Every non-resolved incident in a cluster — the candidate pool for
    `src/sre_agent/incident_correlation.py::correlate` when a new incident fires.
    """
    filters = [
        models.Incident.cluster_id == cluster_id,
        models.Incident.status.in_(_ACTIVE_INCIDENT_STATUSES),
    ]
    if exclude_incident_id is not None:
        filters.append(models.Incident.id != exclude_incident_id)
    result = await db.execute(
        select(models.Incident).filter(*filters).order_by(models.Incident.created_at.asc())
    )
    return list(result.scalars().all())


async def create_incident(
    db: AsyncSession, incident: schemas.IncidentCreate, cluster_id: uuid.UUID
):
    db_incident = models.Incident(
        title=incident.title,
        description=incident.description,
        severity=incident.severity,
        cluster_id=cluster_id,
    )
    db.add(db_incident)
    await db.commit()
    await db.refresh(db_incident)
    return db_incident


async def get_incident_by_id(db: AsyncSession, incident_id: uuid.UUID):
    result = await db.execute(
        select(models.Incident).filter(models.Incident.id == incident_id)
    )
    return result.scalars().first()




def _serialize_timeline_payload(payload: Any) -> Optional[str]:
    if payload is None:
        return None
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, default=str)


async def _get_next_timeline_sequence(db: AsyncSession, incident_id: uuid.UUID) -> int:
    # The lock the insert's foreign key takes anyway, taken before a number is
    # chosen: otherwise a writer that owns the next number and waits for the
    # incident deadlocks with the incident's holder, who wants that number.
    await db.execute(
        select(models.Incident.id)
        .where(models.Incident.id == incident_id)
        .with_for_update(read=True, key_share=True)
    )
    result = await db.execute(
        select(func.coalesce(func.max(models.IncidentTimelineEvent.sequence), 0)).where(
            models.IncidentTimelineEvent.incident_id == incident_id
        )
    )
    return int(result.scalar_one()) + 1


# Each refusal means another writer got in, so this bounds the queue, not time.
_TIMELINE_SEQUENCE_ATTEMPTS = 50


async def latest_code_fix_step(
    db: AsyncSession, incident_id: uuid.UUID
) -> Optional[tuple[str, str, datetime]]:
    """The code fix's newest (gate, status, when), or None if it has no fix."""
    event = models.IncidentTimelineEvent
    result = await db.execute(
        select(event.payload_json, event.created_at)
        .where(event.incident_id == incident_id, event.event_type == "act")
        .order_by(event.sequence.desc())
        .limit(20)
    )
    for payload_json, created_at in result.all():
        payload = json.loads(payload_json or "{}")
        if payload.get("source") == "incident_remediation_workflow":
            return str(payload.get("gate")), str(payload.get("status")), created_at
    return None


async def create_incident_timeline_event(
    db: AsyncSession,
    incident_id: uuid.UUID,
    event_type: str,
    speaker_role: str,
    content: str,
    title: Optional[str] = None,
    payload: Optional[Any] = None,
    pending_supervisor: bool = False,
    handled_at: Optional[datetime] = None,
) -> models.IncidentTimelineEvent:
    # Two writers can read the same highest sequence: the agent and a Slack
    # reply, or two lanes. The unique constraint refuses the second, and used
    # to cost that event entirely. The savepoint keeps the caller's own work.
    # An exclusive row lock would hang a caller that has updated the incident
    # and emits through a second session before committing.
    for attempt in range(_TIMELINE_SEQUENCE_ATTEMPTS):
        db_event = models.IncidentTimelineEvent(
            incident_id=incident_id,
            sequence=await _get_next_timeline_sequence(db, incident_id),
            event_type=event_type,
            speaker_role=speaker_role,
            title=title,
            content=content,
            payload_json=_serialize_timeline_payload(payload),
            pending_supervisor=pending_supervisor,
            handled_at=handled_at,
        )
        try:
            async with db.begin_nested():
                db.add(db_event)
            break
        except IntegrityError as exc:
            if (
                models.TIMELINE_SEQUENCE_CONSTRAINT not in str(exc.orig)
                or attempt + 1 == _TIMELINE_SEQUENCE_ATTEMPTS
            ):
                raise

    if event_type == "summary":
        incident = await db.get(models.Incident, incident_id)
        if incident is not None:
            incident.summary = content

    await db.commit()
    await db.refresh(db_event)
    return db_event


async def get_incident_timeline_events(
    db: AsyncSession, incident_id: uuid.UUID
) -> List[models.IncidentTimelineEvent]:
    result = await db.execute(
        select(models.IncidentTimelineEvent)
        .filter(models.IncidentTimelineEvent.incident_id == incident_id)
        .order_by(
            models.IncidentTimelineEvent.sequence.asc(),
            models.IncidentTimelineEvent.created_at.asc(),
        )
    )
    return result.scalars().all()


async def investigation_stopped(db: AsyncSession, incident_id: uuid.UUID) -> bool:
    """Whether the incident's newest investigation ended without finishing."""
    newest = await db.scalar(
        select(models.Job.status)
        .where(
            models.Job.incident_id == incident_id,
            models.Job.job_type == models.JobType.INVESTIGATION,
        )
        .order_by(models.Job.created_at.desc())
        .limit(1)
    )
    return newest in (
        models.JobStatus.CANCELLED,
        models.JobStatus.FAILED,
        models.JobStatus.DEAD_LETTER,
    )


async def get_pending_human_timeline_events(
    db: AsyncSession,
    incident_id: uuid.UUID,
    limit: int = 1,
) -> List[models.IncidentTimelineEvent]:
    result = await db.execute(
        select(models.IncidentTimelineEvent)
        .filter(
            models.IncidentTimelineEvent.incident_id == incident_id,
            models.IncidentTimelineEvent.event_type == "human_message",
            models.IncidentTimelineEvent.pending_supervisor.is_(True),
        )
        .order_by(models.IncidentTimelineEvent.sequence.asc())
        .limit(limit)
    )
    return result.scalars().all()


async def mark_incident_timeline_event_handled(
    db: AsyncSession,
    event_id: uuid.UUID,
    handled_at: Optional[datetime] = None,
) -> None:
    event = await db.get(models.IncidentTimelineEvent, event_id)
    if event is None:
        return

    event.pending_supervisor = False
    event.handled_at = handled_at or datetime.now(timezone.utc)
    await db.commit()


async def get_incidents_for_cluster(db: AsyncSession, cluster_id: uuid.UUID):
    result = await db.execute(
        select(models.Incident)
        .filter(models.Incident.cluster_id == cluster_id)
        .order_by(models.Incident.created_at.desc())
    )
    return result.scalars().all()


async def get_incident_outcomes(
    db: AsyncSession, cluster_id: uuid.UUID
) -> Dict[uuid.UUID, Dict[str, Any]]:
    """What the act step last recorded, per incident.

    A plan posted for approval after the last act event belongs to a later run,
    so that act event no longer says how the incident ended. The dashboard's
    timelineReports applies the same rule to a single incident.
    """
    event = models.IncidentTimelineEvent
    result = await db.execute(
        select(event.incident_id, event.event_type, event.payload_json)
        .join(models.Incident, models.Incident.id == event.incident_id)
        .filter(
            models.Incident.cluster_id == cluster_id,
            event.event_type.in_(("act", "approval")),
        )
        .order_by(event.incident_id, event.sequence)
    )
    outcomes: Dict[uuid.UUID, Dict[str, Any]] = {}
    for incident_id, event_type, payload_json in result.all():
        try:
            payload = json.loads(payload_json or "{}")
            report = payload.get("act_report")
        except (ValueError, AttributeError):
            continue
        if payload.get("status") == "PR_CREATED":
            # A code fix's workflow records its steps, not an act report.
            outcomes.setdefault(incident_id, {})["pull_request"] = True
        if not isinstance(report, dict):
            continue
        if event_type == "approval":
            outcomes.pop(incident_id, None)
            continue
        ran = report.get("live_results")
        check = report.get("verification")
        outcomes[incident_id] = {
            "live_results": [
                {key: _text(row.get(key)) for key in ("action_type", "target", "status")}
                for row in (ran if isinstance(ran, list) else [])
                # The executor found the target already in place: nothing changed.
                if isinstance(row, dict) and not str(row.get("detail") or "").startswith("no write:")
            ],
            "verification": (
                {"status": _text(check.get("status"))} if isinstance(check, dict) else None
            ),
        }
    return outcomes


def _text(value: Any) -> Optional[str]:
    return None if value is None else str(value)


async def set_incident_slack_thread(
    db: AsyncSession,
    incident_id: uuid.UUID,
    channel: str,
    thread_ts: str,
) -> None:
    incident = await db.get(models.Incident, incident_id)
    if incident is None:
        return
    incident.slack_channel = channel
    incident.slack_thread_ts = thread_ts
    await db.commit()


async def get_incidents_with_open_slack_threads(
    db: AsyncSession,
) -> List[models.Incident]:
    # Any non-terminal status may still need an in-thread reply routed to it
    # (approve/deny a gate, "approve fix", ack) — excluding just RESOLVED
    # (rather than enumerating the statuses that currently expect a reply)
    # keeps this correct as new intermediate statuses are added.
    result = await db.execute(
        select(models.Incident).filter(
            models.Incident.status != models.IncidentStatus.RESOLVED,
            models.Incident.slack_channel.isnot(None),
            models.Incident.slack_thread_ts.isnot(None),
        )
    )
    return result.scalars().all()


async def get_recent_timeline_turns(
    db: AsyncSession,
    incident_id: uuid.UUID,
    limit: int = 12,
) -> List[Dict[str, str]]:
    result = await db.execute(
        select(models.IncidentTimelineEvent)
        .filter(
            models.IncidentTimelineEvent.incident_id == incident_id,
            models.IncidentTimelineEvent.event_type.in_(
                ["human_message", "assistant_message"]
            ),
        )
        .order_by(models.IncidentTimelineEvent.sequence.desc())
        .limit(limit)
    )
    events = list(reversed(result.scalars().all()))
    return [
        {
            "role": "user" if event.event_type == "human_message" else "assistant",
            "content": event.content or "",
        }
        for event in events
    ]


# An incident in one of these states has something running against it: an
# investigation, a graph paused on an approver, or a remediation being applied.
# Each one ends on its own, so a removal refused for it can simply wait.
ACTIVE_INCIDENT_STATUSES = (
    models.IncidentStatus.INVESTIGATING.value,
    models.IncidentStatus.AWAITING_APPROVAL.value,
    models.IncidentStatus.REMEDIATION_IN_PROGRESS.value,
)
ACTIVE_JOB_STATUSES = (models.JobStatus.PENDING.value, models.JobStatus.RUNNING.value)


async def count_active_work(db: AsyncSession, cluster_id: uuid.UUID) -> tuple[int, int]:
    """(incidents being worked on, investigation jobs queued or running)."""
    incidents = await db.scalar(
        select(func.count())
        .select_from(models.Incident)
        .where(
            models.Incident.cluster_id == cluster_id,
            models.Incident.status.in_(ACTIVE_INCIDENT_STATUSES),
        )
    )
    jobs = await db.scalar(
        select(func.count())
        .select_from(models.Job)
        .where(
            models.Job.cluster_id == cluster_id,
            models.Job.status.in_(ACTIVE_JOB_STATUSES),
        )
    )
    return int(incidents or 0), int(jobs or 0)


async def delete_cluster(
    db: AsyncSession, cluster_id: uuid.UUID, org_id: uuid.UUID
) -> bool:
    """Delete a cluster and every row that belongs to it, children first.

    This used to be `db.delete(cluster)`, leaving the order to the ORM
    cascade, and that failed with a foreign-key violation (a 500) on any
    cluster with an incident and a job: jobs.incident_id,
    incident_timeline_events.incident_id and agent_audit_logs.cluster_id
    have no ON DELETE rule, nothing told the unit of work to delete jobs
    before incidents, and nothing deleted agent_audit_logs at all. Run
    manifests, evidence, approval requests and gate approvals cascade in the
    database. One transaction: a failure leaves the cluster whole.
    """
    owned = await db.scalar(
        select(models.Cluster.id).where(
            models.Cluster.id == cluster_id, models.Cluster.org_id == org_id
        )
    )
    if owned is None:
        return False
    incident_ids = select(models.Incident.id).where(models.Incident.cluster_id == cluster_id)
    for stmt in (
        delete(models.Job).where(
            or_(models.Job.cluster_id == cluster_id, models.Job.incident_id.in_(incident_ids))
        ),
        delete(models.IncidentTimelineEvent).where(
            models.IncidentTimelineEvent.incident_id.in_(incident_ids)
        ),
        delete(models.Incident).where(models.Incident.cluster_id == cluster_id),
        delete(models.SLO).where(models.SLO.cluster_id == cluster_id),
        delete(models.AuditEvent).where(models.AuditEvent.cluster_id == cluster_id),
        delete(models.AgentAuditLog).where(models.AgentAuditLog.cluster_id == cluster_id),
        delete(models.Cluster).where(models.Cluster.id == cluster_id),
    ):
        await db.execute(stmt.execution_options(synchronize_session=False))
    await db.commit()
    return True


# ----------------------------------------------------------------------
# Job CRUD
# ----------------------------------------------------------------------


async def get_pending_job_for_cluster(
    db: AsyncSession, cluster_id: uuid.UUID
) -> Optional[models.Job]:
    result = await db.execute(
        select(models.Job)
        .filter(
            models.Job.cluster_id == cluster_id,
            models.Job.status == models.JobStatus.PENDING,
            models.Job.job_type == models.JobType.TOOL_CALL,
        )
        .order_by(models.Job.created_at.asc())
        .limit(1)
    )
    return result.scalars().first()


async def get_job_by_id(db: AsyncSession, job_id: uuid.UUID) -> Optional[models.Job]:
    result = await db.execute(select(models.Job).filter(models.Job.id == job_id))
    return result.scalars().first()


# `update_job_status` lived here and set any status on any job, including a
# terminal one, with no lease check -- the one thing a job row must never
# accept. It had no callers; what it had was a convenient name in the module
# people reach into, one import away from stranding a running worker.
#
# Terminal investigation state has exactly one owner per outcome:
# `job_store.complete_job` / `fail_job` for the queue, and
# `agent_runtime.record_investigation_job_success` for the run that has the
# rich result. All three refuse a job whose lease has moved on.


async def get_jobs_for_cluster(db: AsyncSession, cluster_id: uuid.UUID):
    """Get all jobs for a cluster, ordered by most recent first."""
    result = await db.execute(
        select(models.Job)
        .filter(models.Job.cluster_id == cluster_id)
        .order_by(models.Job.created_at.desc())
    )
    return result.scalars().all()


async def get_run_manifest_for_job(
    db: AsyncSession, cluster_id: uuid.UUID, job_id: uuid.UUID
) -> Optional[models.RunManifest]:
    result = await db.execute(
        select(models.RunManifest).where(
            models.RunManifest.cluster_id == cluster_id,
            models.RunManifest.job_id == job_id,
        )
    )
    return result.scalars().first()


async def create_audit_event(
    db: AsyncSession,
    cluster_id: uuid.UUID,
    action_type: str,
    resource_target: str,
    outcome: str,
    actor_type: str = "AGENT",
    actor_id: str = "sre-agent",
    details: str = None,
):
    """Log an immutable audit event."""
    audit_event = models.AuditEvent(
        cluster_id=cluster_id,
        action_type=action_type,
        resource_target=resource_target,
        outcome=outcome,
        actor_type=actor_type,
        actor_id=actor_id,
        details=details,
    )
    db.add(audit_event)
    await db.commit()
    await db.refresh(audit_event)
    return audit_event


async def get_audit_events(db: AsyncSession, cluster_id: uuid.UUID, limit: int = 50):
    """Retrieve audit trail for a cluster."""
    result = await db.execute(
        select(models.AuditEvent)
        .filter(models.AuditEvent.cluster_id == cluster_id)
        .order_by(models.AuditEvent.timestamp.desc())
        .limit(limit)
    )
    return result.scalars().all()


# ----------------------------------------------------------------------
# SLO CRUD
# ----------------------------------------------------------------------


async def create_slo(
    db: AsyncSession, cluster_id: uuid.UUID, slo: schemas.SLOCreate
) -> models.SLO:
    db_slo = models.SLO(
        cluster_id=cluster_id,
        name=slo.name,
        sli_metric=slo.sli_metric,
        target=slo.target,
        window_days=slo.window_days,
    )
    db.add(db_slo)
    await db.commit()
    await db.refresh(db_slo)
    return db_slo


async def get_slos_for_cluster(
    db: AsyncSession, cluster_id: uuid.UUID
) -> List[models.SLO]:
    result = await db.execute(
        select(models.SLO).filter(models.SLO.cluster_id == cluster_id)
    )
    return result.scalars().all()


async def get_slo_by_id(db: AsyncSession, slo_id: uuid.UUID) -> Optional[models.SLO]:
    result = await db.execute(select(models.SLO).filter(models.SLO.id == slo_id))
    return result.scalars().first()


async def update_slo(
    db: AsyncSession, slo_id: uuid.UUID, update: "schemas.SLOUpdate"
) -> Optional[models.SLO]:
    slo = await get_slo_by_id(db, slo_id)
    if not slo:
        return None
    data = update.model_dump(exclude_unset=True)
    for field in ("name", "sli_metric", "target", "window_days"):
        if field in data:
            setattr(slo, field, data[field])
    await db.commit()
    await db.refresh(slo)
    return slo


async def update_slo_metrics(
    db: AsyncSession,
    slo_id: uuid.UUID,
    current_value: float,
    error_budget_remaining: float,
) -> Optional[models.SLO]:
    slo = await get_slo_by_id(db, slo_id)
    if not slo:
        return None
    slo.current_value = current_value
    slo.error_budget_remaining = error_budget_remaining
    slo.last_calculated = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(slo)
    return slo


async def delete_slo(db: AsyncSession, slo_id: uuid.UUID) -> bool:
    slo = await get_slo_by_id(db, slo_id)
    if not slo:
        return False
    await db.delete(slo)
    await db.commit()
    return True


# ── Refresh sessions ─────────────────────────────────────────────────────────
async def create_refresh_session(
    db: AsyncSession,
    user_id: uuid.UUID,
    token_hash: str,
    family_id: uuid.UUID,
    expires_at: datetime,
):
    session = models.RefreshSession(
        user_id=user_id,
        token_hash=token_hash,
        family_id=family_id,
        expires_at=expires_at,
    )
    db.add(session)
    await db.commit()
    await db.refresh(session)
    return session


async def get_refresh_session_by_hash(db: AsyncSession, token_hash: str):
    result = await db.execute(
        select(models.RefreshSession).filter(
            models.RefreshSession.token_hash == token_hash
        )
    )
    return result.scalars().first()


async def lock_user_sessions(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Serialise changes to one user's sessions until this transaction ends.

    A rotation reads its row, revokes it and inserts the next one. A sign-out
    landing between those steps would revoke the old row and miss the new one,
    so the session it ended would carry on. Every path that adds or revokes a
    session on an existing family takes this lock first, then reads.
    """
    await db.execute(
        select(models.User.id)
        .where(models.User.id == user_id)
        .with_for_update(key_share=True)
    )


async def revoke_refresh_session(
    db: AsyncSession, session: "models.RefreshSession"
) -> None:
    session.revoked = True
    await db.commit()


async def rotate_refresh_session(
    db: AsyncSession,
    session: "models.RefreshSession",
    token_hash: str,
    expires_at: datetime,
) -> None:
    """Replace a session's refresh token, in one commit.

    Access tokens are honoured only while their family has a live row, so a
    gap between revoking the old row and adding the new one would refuse the
    requests that land in it.
    """
    session.revoked = True
    db.add(
        models.RefreshSession(
            user_id=session.user_id,
            token_hash=token_hash,
            family_id=session.family_id,
            expires_at=expires_at,
        )
    )
    await db.commit()


async def session_is_live(
    db: AsyncSession, family_id: uuid.UUID, user_id: uuid.UUID
) -> bool:
    """Whether this user's sign-in still stands: not signed out, not expired."""
    result = await db.execute(
        select(models.RefreshSession.id)
        .where(
            models.RefreshSession.family_id == family_id,
            models.RefreshSession.user_id == user_id,
            models.RefreshSession.revoked.is_(False),
            models.RefreshSession.expires_at > datetime.now(timezone.utc),
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


async def last_rotated_session(db: AsyncSession, family_id: uuid.UUID):
    """(id of the token most recently replaced, when), or None.

    The replacement's created_at is when the rotation happened.
    """
    rows = (
        await db.execute(
            select(models.RefreshSession)
            .where(models.RefreshSession.family_id == family_id)
            .order_by(models.RefreshSession.created_at.desc())
            .limit(2)
        )
    ).scalars().all()
    if len(rows) < 2 or rows[0].revoked:
        return None
    return rows[1].id, rows[0].created_at


async def revoke_all_user_refresh_sessions(
    db: AsyncSession, user_id: uuid.UUID
) -> None:
    """Revoke every active refresh session for a user (no commit — caller commits)."""
    await lock_user_sessions(db, user_id)
    await db.execute(
        update(models.RefreshSession)
        .where(
            models.RefreshSession.user_id == user_id,
            models.RefreshSession.revoked.is_(False),
        )
        .values(revoked=True)
    )


async def revoke_refresh_family(db: AsyncSession, family_id: uuid.UUID) -> None:
    """End one sign-in: its refresh token, access tokens and live streams."""
    owner = await db.scalar(
        select(models.RefreshSession.user_id)
        .where(models.RefreshSession.family_id == family_id)
        .limit(1)
    )
    if owner is None:
        return
    await lock_user_sessions(db, owner)
    await db.execute(
        update(models.RefreshSession)
        .where(
            models.RefreshSession.family_id == family_id,
            models.RefreshSession.revoked.is_(False),
        )
        .values(revoked=True)
    )
    await db.commit()
