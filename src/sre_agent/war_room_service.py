"""War-room forwarder — mirrors an incident's investigation into Slack.

When the incident's owning cluster's organization has a Slack bot token
configured, opening a war room posts an "incident opened" message and then
streams the agent's surfaced timeline events into that Slack thread via
war_room.forward_events. Entirely optional: without an org Slack token this
is a clean no-op, and every failure is non-fatal to incident processing.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Module-level singleton: the two Bolt event handlers (app_mention, message)
# and maybe_open_war_room all run inside this same FastAPI process, so an
# in-process registry needs no cross-process sync. It is restart-safe because
# it's rehydrated from the DB (Incident.slack_channel/slack_thread_ts) on
# first use rather than trusted to survive on its own.
_registry: Optional["WarRoomRegistry"] = None  # noqa: F821 - forward ref, imported lazily
_registry_hydrated = False
_registry_lock = asyncio.Lock()


async def _get_registry():
    """Return the shared WarRoomRegistry, rehydrating it from open Slack
    threads in the DB the first time it's needed (works whether or not the
    FastAPI startup hook has run yet)."""
    global _registry, _registry_hydrated
    from sre_agent.war_room import ThreadRef, WarRoomRegistry

    if _registry is None:
        _registry = WarRoomRegistry()

    if not _registry_hydrated:
        async with _registry_lock:
            if not _registry_hydrated:
                try:
                    from backend import crud, database

                    async with database.AsyncSessionLocal() as db:
                        incidents = await crud.get_incidents_with_open_slack_threads(db)
                    for incident in incidents:
                        _registry.open(
                            str(incident.id),
                            ThreadRef(incident.slack_channel, incident.slack_thread_ts),
                        )
                    logger.info(
                        f"war-room: rehydrated {len(incidents)} open Slack thread(s)"
                    )
                except Exception as e:
                    logger.warning(f"war-room: registry rehydration failed (non-fatal): {e}")
                _registry_hydrated = True

    return _registry


async def close_war_room(incident_id: str) -> None:
    """Best-effort: drop a resolved incident's war-room mapping from the
    registry so late Slack replies in that thread stop being routed."""
    try:
        registry = await _get_registry()
        registry.close(incident_id)
    except Exception as e:
        logger.debug(f"war-room: close skipped (non-fatal): {e}")


async def post_to_incident_thread(incident_id: str, text: str) -> bool:
    """Post one message into an incident's existing Slack thread.

    The war room's normal outbound path is `forward_events`, an asyncio task
    that `maybe_open_war_room` starts when the thread is opened. That task
    does not survive a process restart — the registry is rehydrated from the
    DB, the forwarder is not — so anything that must reach the on-call
    *after* a restart cannot go through the bus. This posts straight to the
    channel/ts persisted on the incident row, with the owning org's own
    token, and reports whether it actually reached Slack.

    Returns False (never raises) when the org has no Slack token, the
    incident has no thread, or Slack rejects the post.
    """
    from backend import crud, database, models

    try:
        async with database.AsyncSessionLocal() as db:
            incident = await db.get(models.Incident, uuid.UUID(str(incident_id)))
            if incident is None or not incident.slack_channel or not incident.slack_thread_ts:
                return False
            channel = incident.slack_channel
            thread_ts = incident.slack_thread_ts
            cluster = await crud.get_cluster_by_id(db, incident.cluster_id)
            org = await crud.get_org_by_id(db, cluster.org_id) if cluster else None
        if org is None:
            return False
        from sre_agent.multitenant.slack_oauth import resolve_slack_bot_token

        token = resolve_slack_bot_token(org)
        if not token:
            return False
        from slack_bolt.async_app import AsyncApp

        app = AsyncApp(token=token)
        await app.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text)
        return True
    except Exception as exc:
        logger.warning("war-room: thread post failed for %s (non-fatal): %s", incident_id, exc)
        return False


def investigation_failed_text(error: str) -> str:
    """The message a dead investigation leaves in its Slack thread.

    Silence is the wrong default here. A thread that says "Incident opened"
    and then stops reads, to the person watching it, exactly like an
    investigation still in progress — so the notice has to say all three
    things: that it failed, that nothing was diagnosed or remediated, and
    what went wrong. The error is truncated because provider exceptions
    arrive with whole JSON bodies in them and Slack is not a log viewer.
    """
    detail = error if len(error) <= 500 else error[:500] + "…"
    return (
        ":x: *Investigation failed — no findings were produced.*\n"
        "This incident is still open and nothing has been diagnosed or "
        "remediated; it needs a human.\n"
        f"```{detail}```"
    )


async def admin_emails(db: Any, organization_id: Any) -> list:
    """The active admins: the only people whose decisions count."""
    from backend import crud, models

    return [
        user.email
        for user in await crud.get_users_for_org(db, organization_id)
        if user.is_active and user.role == models.UserRole.ADMIN
    ]


async def _admin_mentions(organization: Any, emails: list) -> str:
    """Mention each admin found in Slack, so whoever can decide is notified."""
    from sre_agent.multitenant.slack_oauth import who_can_approve

    try:
        found = await who_can_approve(
            organization.slack_bot_token, getattr(organization, "slack_team_id", None), emails
        )
    except Exception as exc:  # never block opening the thread
        logger.warning("war-room: could not look up admins in Slack (%s)", exc)
        return ""
    return " ".join(f"<@{a['slack_id']}>" for a in found if a.get("slack_id"))


def _opening_text(summary: str, admins: str = "") -> str:
    """Compose the Slack open message, naming who can approve a fix."""
    who = f"\nCan approve a fix: {admins}" if admins else ""
    return f":rotating_light: *Incident opened*\n{summary}{who}"


async def post_deferred_fold_notices(incident_id: str, post) -> int:
    """Post the fold notices that were waiting for this incident's thread.

    A sibling alert folded while this incident's investigation was still queued
    had no thread to announce itself in (`api/v1/alerts.py::_fold_ahead_of_war_room`),
    so its notice rides in the fold's timeline payload until now. Called only
    after the thread mapping is persisted: a fold committed after this read sees
    the thread and posts its own notice. Returns how many were posted; never
    raises, since the thread itself is already open.
    """
    import json

    posted = 0
    try:
        from sqlalchemy import select

        from backend import database, models

        async with database.AsyncSessionLocal() as db:
            result = await db.execute(
                select(models.IncidentTimelineEvent)
                .filter(
                    models.IncidentTimelineEvent.incident_id == uuid.UUID(str(incident_id)),
                    models.IncidentTimelineEvent.event_type == "correlated_alert_folded",
                )
                .order_by(models.IncidentTimelineEvent.sequence)
            )
            events = list(result.scalars().all())
    except Exception as e:
        logger.warning(f"war-room: deferred fold notice lookup failed for {incident_id}: {e}")
        return 0
    for event in events:
        try:
            payload = json.loads(event.payload_json or "{}")
        except (TypeError, ValueError):
            continue
        text = payload.get("notice_text")
        if payload.get("notice") != "deferred_until_war_room" or not text:
            continue
        try:
            await post(text)
            posted += 1
        except Exception as e:
            logger.warning(f"war-room: deferred fold notice for {incident_id} not posted: {e}")
    return posted


async def maybe_open_war_room(incident_id: str, cluster_id: str, summary: str) -> None:
    """Open a Slack war-room thread for this incident and stream its events.

    No-op unless the owning cluster's organization has a Slack bot token
    connected on the Team page — there is no
    process-wide SLACK_BOT_TOKEN fallback here: each org's war-room messages
    must post with that org's own token, never another org's or the operator's."""
    token: Optional[str] = None
    channel: Optional[str] = None
    org: Any = None
    admins: list = []
    try:
        from backend import crud, database

        async with database.AsyncSessionLocal() as db:
            cluster = await crud.get_cluster_by_id(db, uuid.UUID(str(cluster_id)))
            if cluster is not None:
                org = await crud.get_org_by_id(db, cluster.org_id)
                if org is not None:
                    from sre_agent.multitenant.slack_oauth import resolve_slack_bot_token

                    token = resolve_slack_bot_token(org)
                    channel = getattr(org, "slack_channel", None)
                    if token:
                        admins = await admin_emails(db, org.id)
    except Exception as e:
        logger.debug(f"war-room: cluster/org Slack token lookup skipped ({e})")
    if not token:
        return
    try:
        from slack_bolt.async_app import AsyncApp
    except Exception:
        logger.info("war-room: slack_bolt not installed; skipping Slack forwarding")
        return

    try:
        from sre_agent.war_room import ThreadRef, forward_events

        app = AsyncApp(token=token)
        channel = channel or "#incidents"
        opened = await app.client.chat_postMessage(
            channel=channel,
            text=_opening_text(summary, await _admin_mentions(org, admins)),
        )
        thread_ts = opened.get("ts")
        resolved_channel = opened.get("channel", channel)

        registry = await _get_registry()
        registry.open(incident_id, ThreadRef(resolved_channel, thread_ts))

        try:
            from backend import crud, database

            async with database.AsyncSessionLocal() as db:
                await crud.set_incident_slack_thread(
                    db, uuid.UUID(incident_id), resolved_channel, thread_ts
                )
        except Exception as e:
            logger.warning(f"war-room: could not persist Slack thread mapping (non-fatal): {e}")

        async def poster(_thread, text: str) -> None:
            await app.client.chat_postMessage(
                channel=resolved_channel, thread_ts=thread_ts, text=text
            )

        await post_deferred_fold_notices(
            incident_id, lambda text: poster(None, text)
        )

        # Stream this incident's surfaced events into the thread (long-running).
        asyncio.create_task(forward_events(incident_id, poster, registry=registry))
        logger.info(f"war-room: opened Slack thread for incident {incident_id}")
    except Exception as e:
        logger.warning(f"war-room: could not open Slack thread (non-fatal): {e}")


# One Socket Mode connection per organization, in the API process, beside the
# registry that says which thread belongs to which incident.
_bots: Dict[str, Any] = {}
_connecting: set = set()


async def start_slack_bot(organization: Any) -> bool:
    """Listen to this organization's Slack, replacing any earlier connection.

    Returns False when it cannot: without the app-level token incidents are
    still posted, but no reply is heard.
    """
    app_token = getattr(organization, "slack_app_token", None)
    if not app_token or not getattr(organization, "slack_bot_token", None):
        return False
    from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler

    from sre_agent.integrations.slack_bot import build_slack_app

    registry = await _get_registry()
    handler = AsyncSocketModeHandler(build_slack_app(registry, organization=organization), app_token)
    key = str(organization.id)
    previous, _bots[key] = _bots.get(key), handler
    if previous is not None:
        try:
            await previous.close_async()
        except Exception as e:
            logger.warning(f"slack bot: old connection did not close cleanly: {e}")
    # Connecting retries until Slack answers, so the caller must not wait for it.
    task = asyncio.create_task(handler.connect_async())
    _connecting.add(task)
    task.add_done_callback(_connecting.discard)
    logger.info("slack bot: connecting (socket mode)")
    return True


async def slack_bot_listening(organization_id: Any) -> bool:
    """Whether replies are being heard right now."""
    handler = _bots.get(str(organization_id))
    try:
        return handler is not None and await handler.client.is_connected()
    except Exception:
        return False


async def run_slack_bot() -> None:
    """At startup, listen to every organization that connected Slack.

    Slack is the only place a fix is approved, so a failure for one
    organization is logged and must not stop the others or the API."""
    try:
        from backend import crud, database

        async with database.AsyncSessionLocal() as db:
            organizations = await crud.get_orgs_with_slack_bot_token(db)
    except Exception as e:
        logger.warning(f"slack bot: not started: {e}")
        return
    for organization in organizations:
        try:
            if not await start_slack_bot(organization):
                logger.warning("slack bot: an organization has no app-level token; replies are not heard")
        except Exception as e:
            logger.warning(f"slack bot failed to start (non-fatal): {e}")
