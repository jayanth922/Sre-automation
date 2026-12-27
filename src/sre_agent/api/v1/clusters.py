import logging
import re
from typing import List, Any, Union
import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from backend import schemas, crud, models, database
from sre_agent.api.v1.auth_deps import get_current_user_and_org, require_admin
from sre_agent.api.v1.ownership import get_owned_cluster
from sre_agent.cluster_context import UnauthorizedLLMConfigError
from sre_agent.k8s_ca import InvalidCACertificate, normalize_ca_cert
from sre_agent.tenant_url import UnsafeTenantURLError, check_tenant_url

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/clusters",
    tags=["clusters"],
    dependencies=[Depends(get_current_user_and_org)],
)

_NOTION_ID = re.compile(r"[0-9a-f]{32}", re.IGNORECASE)


def _require_notion_shapes(
    body: Union[schemas.ClusterCreate, schemas.ClusterUpdate],
) -> None:
    """Refuse Notion settings that cannot be what they claim to be.

    A browser can autofill the login password into the token field, and the
    next connection check would send it to Notion as a bearer token. Blank
    still passes: that is how a setting is cleared. The message never repeats
    the value, which may be someone's password.
    """
    token = body.notion_api_key or ""
    if token and not token.startswith(("ntn_", "secret_")):
        raise HTTPException(
            status_code=422,
            detail="That is not a Notion token: it should start with ntn_ (or secret_ for an older one). Nothing was saved.",
        )
    database_id = body.notion_database_id or ""
    if database_id and not _NOTION_ID.fullmatch(database_id.replace("-", "")):
        raise HTTPException(
            status_code=422,
            detail="That is not a Notion database ID: it should be 32 letters and digits, from the database's link. Nothing was saved.",
        )


def _require_callable_urls(
    body: Union[schemas.ClusterCreate, schemas.ClusterUpdate],
) -> None:
    """Refuse URLs Sentinel would refuse to call (see ``tenant_url``).

    A name is not looked up here: what it resolves to is checked when it is
    called. Blank passes, because that is how a setting is cleared.
    """
    for value, label, login_allowed in (
        (body.prometheus_url, "Prometheus URL", True),
        (body.loki_url, "Loki URL", True),
        (body.k8s_api_server, "Kubernetes API server address", False),
        (body.llm_base_url, "LLM base URL", False),
    ):
        if not (value or "").strip():
            continue
        try:
            check_tenant_url(value, label, login_allowed=login_allowed)
        except UnsafeTenantURLError as exc:
            raise HTTPException(
                status_code=422, detail=f"{exc} Nothing was saved."
            ) from exc
    server = (body.k8s_api_server or "").strip()
    if server and not server.lower().startswith("https://"):
        raise HTTPException(
            status_code=422,
            detail="The Kubernetes API server address must start with https://, "
            "or the token would be sent unencrypted. Nothing was saved.",
        )


def _normalize_ca(body: Union[schemas.ClusterCreate, schemas.ClusterUpdate]) -> None:
    """Store the pasted CA certificate as PEM, or refuse it."""
    if not (body.k8s_ca_cert or "").strip():
        return
    try:
        body.k8s_ca_cert = normalize_ca_cert(body.k8s_ca_cert)
    except InvalidCACertificate as exc:
        raise HTTPException(status_code=422, detail=f"{exc} Nothing was saved.") from exc


@router.post("", response_model=dict, dependencies=[Depends(require_admin)])
async def create_cluster(
    cluster: schemas.ClusterCreate,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db)
):
    """Create a new cluster and return the connection token. Admin only."""
    _require_notion_shapes(cluster)
    _require_callable_urls(cluster)
    _normalize_ca(cluster)
    try:
        new_cluster, token = await crud.create_cluster(db, cluster, org_id=user.org_id)
    except UnauthorizedLLMConfigError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "id": str(new_cluster.id),
        "name": new_cluster.name,
        "token": token
    }

@router.get("", response_model=List[schemas.ClusterResponse])
async def list_clusters(
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db)
):
    """List all clusters for the user's organization."""
    return await crud.get_clusters_for_org(db, org_id=user.org_id)

# What each saved setting is called on the Settings page. The audit trail names
# the settings that changed and never their values: several are credentials.
_SETTING_NAMES = {
    "name": "cluster name",
    "namespace": "namespace",
    "approval_ttl_minutes": "minutes to approve a fix",
    "sandbox_runner_image": "test image",
    "prometheus_url": "Prometheus URL",
    "loki_url": "Loki URL",
    "k8s_api_server": "Kubernetes API server",
    "k8s_token": "Kubernetes token",
    "k8s_ca_cert": "Kubernetes CA certificate",
    "github_repo": "GitHub repository",
    "github_token": "GitHub token",
    "notion_database_id": "Notion database ID",
    "notion_api_key": "Notion integration token",
    "llm_provider": "model provider",
    "llm_api_key": "Anthropic API key",
    "llm_base_url": "API address",
    "llm_router_enabled": "choosing the model for each step",
    "llm_model": "model for every step",
    "metrics_config": "metric names and severity rules",
}


def _saved_settings(cluster) -> dict:
    saved = {field: getattr(cluster, field, None) or None for field in _SETTING_NAMES}
    # Stored as JSON text, so the same names in another order are not a change.
    if isinstance(saved["metrics_config"], str):
        saved["metrics_config"] = json.loads(saved["metrics_config"])
    return saved


@router.patch("/{cluster_id}", response_model=schemas.ClusterResponse)
async def update_cluster_endpoint(
    cluster_id: uuid.UUID,
    update: schemas.ClusterUpdate,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """Update a cluster's endpoints and observability config. Admin only."""
    await require_admin(user)
    _require_notion_shapes(update)
    _require_callable_urls(update)
    _normalize_ca(update)
    was_live = bool(getattr(owned_cluster, "live_fixes_enabled", False))
    # Read before the save: it updates this same object.
    before = _saved_settings(owned_cluster)
    try:
        cluster = await crud.update_cluster(db, cluster_id, user.org_id, update)
    except UnauthorizedLLMConfigError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not cluster:
        raise HTTPException(status_code=404, detail="Cluster not found")
    after = _saved_settings(cluster)
    changed = [label for field, label in _SETTING_NAMES.items() if after[field] != before[field]]
    if changed:
        await crud.create_audit_event(
            db=db,
            cluster_id=cluster_id,
            action_type="CLUSTER_SETTINGS_CHANGED",
            resource_target="cluster",
            outcome="SUCCESS",
            actor_type="USER",
            actor_id=user.email,
            details=f"Changed: {', '.join(changed)}",
        )
    if update.live_fixes_enabled is not None and update.live_fixes_enabled != was_live:
        await crud.create_audit_event(
            db=db,
            cluster_id=cluster_id,
            action_type="LIVE_FIXES_TOGGLE",
            resource_target="cluster",
            outcome="SUCCESS",
            actor_type="USER",
            actor_id=user.email,
            details="Turned on" if update.live_fixes_enabled else "Turned off",
        )
    return cluster

@router.post("/{cluster_id}/llm-models", dependencies=[Depends(require_admin)])
async def get_cluster_llm_models(
    cluster_id: uuid.UUID,
    body: schemas.LlmModelsRequest,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """List the models this cluster can run on, with the key its runs would use:
    the one just typed, else the saved one."""
    from sre_agent.anthropic_models import AnthropicModelsError, fetch_anthropic_models
    from sre_agent.cluster_context import allowed_llm_models

    typed = (body.api_key or "").strip()
    base_url = owned_cluster.llm_base_url
    if typed and body.base_url is not None:
        base_url = body.base_url
    api_key = typed or owned_cluster.llm_api_key
    if not api_key:
        raise HTTPException(
            status_code=400,
            detail="Enter an API key first: none is saved for this cluster.",
        )
    try:
        models_list = await fetch_anthropic_models(api_key, base_url=base_url)
    except AnthropicModelsError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))
    allowed = allowed_llm_models()
    if allowed is not None:
        models_list = [m for m in models_list if m["id"] in allowed]
    return {"models": models_list}


@router.post("/{cluster_id}/discover-metrics", dependencies=[Depends(require_admin)])
async def discover_cluster_metrics(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """Discover candidate observability-profile values from this cluster's
    saved Prometheus URL. Returns suggestions only — never writes config."""
    from sre_agent.metrics_discovery import MetricsDiscoveryError, discover_metrics_profile

    if not owned_cluster.prometheus_url:
        raise HTTPException(
            status_code=400,
            detail="Save a Prometheus URL first (Infrastructure tab)",
        )
    try:
        return await discover_metrics_profile(
            owned_cluster.prometheus_url, owned_cluster.namespace
        )
    except MetricsDiscoveryError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc))


@router.get("/{cluster_id}/health")
async def get_cluster_health(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """Get latest health status of a cluster from observed heartbeat evidence."""
    from sre_agent.cluster_heartbeat import heartbeat_payload

    return heartbeat_payload(
        owned_cluster.last_heartbeat,
        status=owned_cluster.status,
        source=getattr(owned_cluster, "heartbeat_source", None),
        reason=getattr(owned_cluster, "heartbeat_reason", None),
    )


@router.get("/{cluster_id}/incidents/awaiting-approval")
async def get_awaiting_approval(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """Incidents whose remediation is paused waiting on human approval.

    Read-only: reuses the same graph-interrupt check as the per-incident status
    endpoint, so the rail can show a persistent 'needs approval' cue that survives
    reloads without any new state to maintain."""
    incidents = await crud.get_incidents_for_cluster(db, cluster_id)
    # Only non-resolved incidents can be paused; cap the scan to bound cost.
    open_incidents = [i for i in incidents if i.status != models.IncidentStatus.RESOLVED][:50]

    pending: list[str] = []
    unchecked = 0
    if not open_incidents:
        return {
            "incident_ids": [], "count": 0, "checked": 0, "unchecked": 0,
            "degraded": False,
        }
    try:
        from sre_agent.api.v1.mission_control import get_agent_graph
        graph = await get_agent_graph(cluster_id)
    except Exception as exc:
        if isinstance(exc.__cause__, UnauthorizedLLMConfigError):
            # No usable model, so no graph can be built to read a pause from.
            # The incident row records the same pause, and answers instead.
            waiting = [
                str(i.id) for i in open_incidents
                if i.status == models.IncidentStatus.AWAITING_APPROVAL
            ]
            return {
                "incident_ids": waiting,
                "count": len(waiting),
                "checked": len(open_incidents),
                "unchecked": 0,
                "degraded": False,
            }
        # The checkpointer is *where* "paused for approval" lives, so without it
        # this endpoint has no answer. Returning 0 was indistinguishable from a
        # real "nothing is waiting", which dropped the rail cue on incidents
        # that genuinely were paused — the one state that cannot wait for
        # someone to notice, because nothing moves until a human approves.
        # Report the count as unknown and let the console say so.
        logger.exception(
            "awaiting-approval: agent graph unavailable for cluster %s", cluster_id
        )
        return {
            "incident_ids": [],
            "count": 0,
            "checked": 0,
            "unchecked": len(open_incidents),
            "degraded": True,
        }

    for inc in open_incidents:
        try:
            st = await graph.aget_state({"configurable": {"thread_id": str(inc.id)}})
        except Exception:
            # One unreadable thread is not the endpoint failing, but it is one
            # incident whose approval state nobody knows. Counting it keeps the
            # difference between "checked, not paused" and "could not check".
            logger.warning(
                "awaiting-approval: could not read graph state for incident %s",
                inc.id,
                exc_info=True,
            )
            unchecked += 1
            continue
        if st and st.tasks and st.tasks[0].interrupts:
            pending.append(str(inc.id))

    return {
        "incident_ids": pending,
        "count": len(pending),
        "checked": len(open_incidents) - unchecked,
        "unchecked": unchecked,
        "degraded": unchecked > 0,
    }


@router.get("/{cluster_id}/agent-access", dependencies=[Depends(require_admin)])
async def agent_access(
    response: Response,
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """The token another agent uses to ask this cluster's Sentinel for work.

    Admin only: whoever holds it can start investigations, which cost money."""
    from sre_agent.a2a_server import A2A_PATH, CARD_PATH, access_token

    response.headers["Cache-Control"] = "no-store"
    return {
        "token": access_token(owned_cluster.id, owned_cluster.token),
        "endpoint_path": A2A_PATH,
        "card_path": CARD_PATH,
    }


@router.delete("/{cluster_id}", status_code=204)
async def delete_cluster(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """Delete a cluster and everything recorded under it. Admin only.

    The delete cascades to the cluster's incidents, jobs, SLOs and audit
    events. It is refused while work is in flight, because a running
    investigation or remediation would go on writing to rows that are gone."""
    await require_admin(user)
    incidents, jobs = await crud.count_active_work(db, cluster_id)
    if incidents or jobs:
        busy = []
        if incidents:
            busy.append(
                f"{incidents} incident{'s' if incidents != 1 else ''} still being "
                "investigated, awaiting approval or remediated"
            )
        if jobs:
            busy.append(f"{jobs} investigation job{'s' if jobs != 1 else ''} queued or running")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Not removed: {' and '.join(busy)}. Try again once that work has finished.",
        )
    success = await crud.delete_cluster(db, cluster_id, user.org_id)
    if not success:
        raise HTTPException(status_code=404, detail="Cluster not found")
    return


# ----------------------------------------------------------------------
# Break Glass & Audit API
# ----------------------------------------------------------------------

@router.get("/{cluster_id}/lock")
async def get_cluster_lock(
    cluster_id: uuid.UUID,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """Report the emergency lock, and whether that report can be trusted.

    `is_cluster_locked` fails open: it returns False when Redis is unavailable,
    which is indistinguishable from a cluster that is genuinely unlocked. The
    mutation gateway does not have that problem -- it rejects with
    `state_unavailable` *before* it ever consults the lock -- but a console
    reading this endpoint alone would tell an operator "not locked" at the one
    moment nobody can say. So `state_available` travels with the answer and the
    caller decides what to render.
    """
    from sre_agent.redis_state_store import get_state_store
    storage = get_state_store()
    available = not hasattr(storage, "is_available") or bool(storage.is_available())
    return {
        "locked": storage.is_cluster_locked(str(cluster_id)) if available else False,
        "state_available": available,
    }

@router.post("/{cluster_id}/lock")
async def set_cluster_lock(
    cluster_id: uuid.UUID,
    payload: dict,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """Toggle Emergency Lock (Break Glass). Admin only."""
    await require_admin(user)
    locked = payload.get("locked", False)
    
    from sre_agent.redis_state_store import get_state_store
    storage = get_state_store()
    success = storage.set_cluster_lock(str(cluster_id), locked)
    
    if not success:
        raise HTTPException(status_code=500, detail="Failed to update lock state")

    # Audit this action
    await crud.create_audit_event(
        db=db,
        cluster_id=cluster_id,
        action_type="EMERGENCY_LOCK_TOGGLE",
        resource_target="cluster",
        outcome="SUCCESS",
        actor_type="USER",
        actor_id=user.email,
        details="Turned on" if locked else "Turned off",
    )
    
    return {"locked": locked}

@router.get("/{cluster_id}/audit")
async def get_cluster_audit_logs(
    cluster_id: uuid.UUID,
    # Bounded: the console pages through the trail rather than asking for all of it.
    limit: int = Query(50, ge=1, le=500),
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
    owned_cluster: models.Cluster = Depends(get_owned_cluster),
):
    """Get audit trail for cluster."""
    events = await crud.get_audit_events(db, cluster_id, limit)
    return events
