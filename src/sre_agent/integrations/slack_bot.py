#!/usr/bin/env python3
"""
Slack transport for the SRE agent (project #3, the actual chat integration).

This registers the SRE agent as a Slack app member. Two ways to talk to it:
- @-mention it outside a war room: routed through the ad hoc NL-query / chat
  dispatcher (`nl_query.handle_chat_message`), which answers metric questions
  cold and has no incident to act on.
- Say anything inside a war-room thread, @mention or not: routed through the
  incident's real, memory-backed conversational turn
  (`mission_control.handle_incident_message`, via `war_room.route_thread_reply`),
  after the approval commands get first refusal on the text.

Slack delivers a mention inside a channel the bot is in as *both* an
`app_mention` and a `message`, so the two handlers below funnel war-room text
through one shared body guarded by `_claim_event`: whichever event arrives
first handles the message, the other is dropped.

Design:
- `format_reply` and `process_mention` are pure/injectable and unit-tested (no
  Slack, no MCP required).
- `build_slack_app` lazily imports `slack_bolt` (a real dependency you add only
  when deploying the bot) and wires both events. If `slack_bolt` isn't
  installed the module still imports, so the logic stays testable.

The running bot is started by `war_room_service`, from the tokens an admin saves
on the Team page.
"""

from __future__ import annotations

import logging
import os
import re
from collections import OrderedDict
from functools import partial
from typing import Any, Awaitable, Callable, Dict, Optional

logger = logging.getLogger(__name__)

Handler = Callable[..., Awaitable[Dict[str, Any]]]


async def _default_handler(
    text: str,
    incident_id: Optional[str],
    session_key: Optional[str] = None,
    organization: Any = None,
) -> Dict[str, Any]:
    from ..nl_query import handle_chat_message

    return await handle_chat_message(
        text, incident_id, session_key=session_key, organization=organization
    )


def _format_reading(result: Dict[str, Any]) -> str:
    """One line per number, then the cluster and the query it came from."""
    unit = result.get("unit") or ""
    unit = unit if unit in ("", "%") else f" {unit}"
    lines = []
    for row in result.get("data") or []:
        labels = [str(v) for k, v in (row.get("metric") or {}).items() if k != "__name__"]
        name = ", ".join(labels) or result.get("service") or "All services"
        lines.append(f"{name}: {float(row['value'][1]):.4g}{unit}")
    if not lines:
        lines = ["No reading: Prometheus has nothing for that in this time window."]
    hidden = len(lines) - 20
    if hidden > 0:
        lines = lines[:20] + [f"and {hidden} more"]
    if result.get("note"):
        lines.append(str(result["note"]))
    window = f" over the last {result['window']}" if result.get("window") else ""
    lines.append(f"Read from {result.get('cluster') or 'Prometheus'}{window}: `{result.get('promql')}`")
    return "\n".join(lines)


def format_reply(result: Dict[str, Any]) -> str:
    """Turn a handle_chat_message result into a human Slack reply."""
    mode = result.get("mode")
    if mode == "greeting":
        return "👋 On-call SRE agent here — ask me for a metric or tell me how to steer the investigation."
    if mode == "query":
        if result.get("error") or not result.get("executed"):
            return f"I couldn't answer that. {result.get('error') or 'The query was not run.'}"
        return _format_reading(result)
    if mode == "steer":
        # Reached only by a caller that hands the ad hoc dispatcher an incident
        # id. That dispatcher cannot touch a running investigation — only
        # `war_room.route_thread_reply` can — and the Slack transport sends
        # war-room text straight there, so this branch no longer fires from
        # Slack at all. Say what is true instead of confirming a fold that
        # never happens.
        return (
            "I can't change a running investigation from here — post that as a reply "
            "in the incident's Slack thread and I'll pick it up there."
        )
    if mode == "chat":
        return result.get("reply") or "Sorry, I didn't understand that."
    return "Sorry, I didn't understand that."


def _strip_mention(text: str) -> str:
    return re.sub(r"<@[\w]+>", "", text or "").strip()


_CLAIM_CAPACITY = 512
_claimed_events: "OrderedDict[str, None]" = OrderedDict()


def _claim_event(channel: str, ts: str) -> bool:
    """Claim one Slack message so exactly one handler acts on it.

    A message that @-mentions the bot inside a channel the bot belongs to
    arrives twice — once as `app_mention`, once as `message` — carrying the
    same `(channel, ts)`. Both now route war-room text into the incident's
    real conversational turn, so without a claim one sentence buys two agent
    turns and two replies. Whichever event Slack delivers first wins; the
    second is dropped. That makes the outcome independent of the delivery
    order, and of whether a given workspace subscribes to both events.

    Bounded, because socket mode runs for weeks: the oldest claims are evicted
    once the table is full, which is safe because a duplicate lands within
    milliseconds of its original. A message with no `ts` is never deduplicated
    — better a rare double reply than a silently dropped question.
    """
    if not ts:
        return True
    key = f"{channel}:{ts}"
    if key in _claimed_events:
        return False
    _claimed_events[key] = None
    while len(_claimed_events) > _CLAIM_CAPACITY:
        _claimed_events.popitem(last=False)
    return True


async def process_mention(
    text: str,
    incident_id: Optional[str],
    respond: Callable[[str], Awaitable[Any]],
    handler: Optional[Handler] = None,
    session_key: Optional[str] = None,
) -> str:
    """Route a mention through the dispatcher and post the reply. Returns the reply.

    `session_key` (e.g. a stable channel+user id) enables short-term memory for
    the ad hoc 'chat' path (see nl_query._handle_ad_hoc_chat); omitted entirely
    from the handler call when not provided, so injected test handlers with the
    original 2-arg (text, incident_id) signature keep working unchanged.
    """
    handler = handler or _default_handler
    stripped = _strip_mention(text)
    if session_key is not None:
        result = await handler(stripped, incident_id, session_key=session_key)
    else:
        result = await handler(stripped, incident_id)
    reply = format_reply(result)
    await respond(reply)
    return reply


async def _slack_user_email(
    app: Any, slack_user_id: Optional[str], team_id: Optional[str] = None
) -> Optional[str]:
    """The email Slack vouches for on this account, or None.

    This email decides whether someone is an admin, so an account it cannot be
    trusted from (see `slack_oauth.trusted_slack_email`) has no email here.
    Never raises: a failed lookup is a person without the right to decide.
    """
    if not slack_user_id:
        return None
    from ..multitenant.slack_oauth import trusted_slack_email

    try:
        resp = await app.client.users_info(user=slack_user_id)
        return trusted_slack_email(resp.get("user"), team_id)
    except Exception:
        logger.warning("slack_user_email_lookup_failed", extra={"slack_user_id": slack_user_id})
        return None


def _authorize_with(token: str):
    """Answer every Slack event with this one bot token.

    With SLACK_CLIENT_ID and SLACK_CLIENT_SECRET set, which "Add to Slack"
    needs, Bolt drops the token it is given and looks for an installation file.
    There is none, so it refuses every event and the bot never answers.
    """
    identity: Any = None

    async def authorize(client, context):
        from slack_bolt.authorization import AuthorizeResult

        nonlocal identity
        if identity is None:
            identity = AuthorizeResult.from_auth_test_response(
                bot_token=token, auth_test_response=await client.auth_test(token=token)
            )
        return identity

    return authorize


def build_slack_app(registry=None, organization: Any = None, decided_by: str = "human"):
    """Build the Slack Bolt app wired to the SRE agent (lazy import).

    `registry` is the shared `WarRoomRegistry` (see `war_room_service.py`)
    mapping Slack threads to incidents. Without it, only bare @mentions work
    (ad hoc, no incident context). With it, anything said inside a tracked
    war-room thread — @mention or plain reply — reaches the incident's real,
    memory-backed conversational turn, through one shared body so the two
    entry points cannot answer the same question differently.

    `organization` (Phase 4) is the owning `Organization` row: when it has a
    manually-pasted, verified bot token (`slack_oauth.resolve_slack_bot_token`),
    that token is used instead of the static `SLACK_BOT_TOKEN` env var. Bolt's
    socket-mode `AsyncApp` is bound to one token per process either way, so
    this only changes *which* token a given process's bot uses — not whether
    one process can serve many workspaces.

    `decided_by` is written on every approval this app records. The acceptance
    harness passes "harness", so its approvals never read as a person's.
    """
    try:
        from slack_bolt.async_app import AsyncApp  # lazy; optional dependency
    except Exception as e:  # pragma: no cover - only without slack_bolt
        raise RuntimeError("slack_bolt not installed; run: pip install 'slack_bolt>=1.18'") from e

    from ..war_room import (
        ThreadRef,
        is_ack_command,
        is_fix_approval_command,
        is_fix_decline_command,
        is_resolve_command,
        parse_gate_command,
        route_ack_command,
        route_decision_near_miss,
        route_fix_approval_command,
        route_fix_decline_command,
        route_gate_command,
        route_resolve_command,
        route_thread_reply,
    )
    from ..multitenant.slack_oauth import resolve_slack_bot_token

    token = resolve_slack_bot_token(organization) if organization is not None else os.getenv("SLACK_BOT_TOKEN")
    team_id = getattr(organization, "slack_team_id", None)
    app = AsyncApp(token=token, authorize=_authorize_with(token)) if token else AsyncApp()

    async def _route_war_room_text(text, thread, event, say):
        """Handle one human message inside a tracked war-room thread.

        Shared by both events deliberately. Saying something to the bot in an
        incident thread is one act whether or not you @-mention it, and while
        the two had separate bodies they answered it differently: the mention
        went to the ad hoc dispatcher, which cannot steer an investigation and
        claimed it would anyway.

        The bot-echo guard and `_claim_event` sit here rather than in either
        caller because this is the only place both can reach. The echo guard
        matters more than it used to: the agent's own war-room posts can carry
        an @mention, and a mention in a war room now starts a real
        investigation turn rather than an inert sentence. The claim must run
        *after* the war-room filters, so ordinary channel chatter never evicts
        a real claim.
        """
        if event.get("bot_id"):
            return
        if not _claim_event(event.get("channel", ""), event.get("ts", "")):
            return

        async def poster(_thread, message):
            await say(text=message, thread_ts=thread.thread_ts)

        if is_ack_command(text):
            approver_email = await _slack_user_email(app, event.get("user"), team_id)
            await route_ack_command(text, thread, registry, approver_email, poster)
            return
        if is_resolve_command(text):
            approver_email = await _slack_user_email(app, event.get("user"), team_id)
            await route_resolve_command(
                text, thread, registry, approver_email, poster
            )
            return
        if parse_gate_command(text) is not None:
            approver_email = await _slack_user_email(app, event.get("user"), team_id)
            await route_gate_command(text, thread, registry, approver_email, poster)
            return
        if is_fix_approval_command(text):
            approver_email = await _slack_user_email(app, event.get("user"), team_id)
            await route_fix_approval_command(
                text, thread, registry, approver_email, poster, decided_by=decided_by
            )
            return
        if is_fix_decline_command(text):
            approver_email = await _slack_user_email(app, event.get("user"), team_id)
            await route_fix_decline_command(
                text, thread, registry, approver_email, poster, decided_by=decided_by
            )
            return
        # Resolve the asker the same way the approval commands resolve the
        # approver: a follow-up question is the third turn of the incident's
        # Langfuse session, and without this it lands with userId null —
        # over Slack, the only channel, that loses who asked.
        asker_email = await _slack_user_email(app, event.get("user"), team_id)
        if await route_decision_near_miss(text, thread, registry, asker_email, poster) is not None:
            return
        await route_thread_reply(
            text, thread, registry, poster, asker_email=asker_email
        )

    @app.event("app_mention")
    async def _on_mention(event, say):  # pragma: no cover - requires Slack
        thread = ThreadRef(
            channel=event.get("channel", ""),
            thread_ts=event.get("thread_ts") or event.get("ts", ""),
        )
        incident_id = registry.incident_for(thread) if registry else None
        if incident_id is not None:
            # Inside a war room the mention is just how this operator chose to
            # address the bot. The mention token itself is transport noise, so
            # it is stripped before the text reaches the incident's turn; the
            # command matchers normalize it away on their own either way.
            await _route_war_room_text(
                _strip_mention(event.get("text", "")), thread, event, say
            )
            return
        session_key = f"slack-chat:{event.get('channel', '')}:{event.get('user', 'anon')}"
        await process_mention(
            event.get("text", ""), incident_id,
            respond=lambda msg: say(text=msg, thread_ts=event.get("ts")),
            handler=partial(_default_handler, organization=organization),
            session_key=session_key,
        )

    if registry is not None:
        @app.event("message")
        async def _on_thread_message(event, say):  # pragma: no cover - requires Slack
            # Only react to replies that are actually inside a thread; the
            # shared body below drops the bot's own messages.
            if not event.get("thread_ts"):
                return
            thread = ThreadRef(channel=event.get("channel", ""), thread_ts=event.get("thread_ts", ""))
            if not registry.is_war_room(thread):
                return
            await _route_war_room_text(event.get("text", ""), thread, event, say)

    return app
