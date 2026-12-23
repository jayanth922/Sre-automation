"""Connecting an organization's own Slack app.

An admin pastes two tokens on the Team page (``POST /organization/slack``). The
bot token (xoxb-) posts; the app-level token (xapp-) opens the Socket Mode
connection that hears replies. Both are tried against Slack before anything is
stored, and a test message proves the bot can write in the channel, so a wrong
value fails while the admin is looking and not during an incident.

There is no process-environment fallback: a connection is always one that
someone at that organization chose.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Iterable, List, Optional

import httpx

logger = logging.getLogger(__name__)

_API = "https://slack.com/api"
_NEEDED_SCOPES = {"app_mentions:read", "chat:write", "users:read", "users:read.email"}
_HISTORY_SCOPES = {"channels:history", "groups:history"}

_PROBLEMS = {
    "invalid_auth": "Slack doesn't recognize this token. Copy it again.",
    "not_authed": "Slack doesn't recognize this token. Copy it again.",
    "token_revoked": "This token was revoked. Install the app again and copy the new one.",
    "account_inactive": "This token belongs to an app that was removed. Install the app again.",
    "not_in_channel": "The app isn't in this channel yet. Type /invite @Sentinel there, then save again.",
    "channel_not_found": (
        "The app can't see this channel. Check the name. If it is private, type "
        "/invite @Sentinel there and use the channel ID."
    ),
    "is_archived": "This channel is archived. Choose another one.",
}


class SlackOAuthError(RuntimeError):
    """Slack refused something; the message is ready to show to the admin."""


async def _call(token: str, method: str, **data: str) -> httpx.Response:
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{_API}/{method}", headers={"Authorization": f"Bearer {token}"}, data=data
            )
            resp.raise_for_status()
            resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise SlackOAuthError("Slack could not be reached. Nothing was saved. Try again.") from exc
    return resp


def _checked(resp: httpx.Response) -> Dict[str, Any]:
    payload = resp.json()
    if not payload.get("ok"):
        error = payload.get("error", "unknown_error")
        raise SlackOAuthError(_PROBLEMS.get(error, f"Slack refused this: {error}."))
    return payload


async def verify_bot_token(bot_token: str) -> Dict[str, Any]:
    """The workspace this bot token belongs to, once it can do the bot's job."""
    if not bot_token.startswith("xoxb-"):
        raise SlackOAuthError("The bot token starts with xoxb-. It is on the app's OAuth & Permissions page.")
    resp = await _call(bot_token, "auth.test")
    payload = _checked(resp)
    team_id = payload.get("team_id")
    if not team_id:
        raise SlackOAuthError("Slack did not say which workspace this token belongs to.")
    # Slack sends the granted scopes with every answer. Without
    # users:read.email no reply could ever be matched to an admin.
    granted = {s.strip() for s in resp.headers.get("x-oauth-scopes", "").split(",") if s.strip()}
    if granted:
        missing = sorted(_NEEDED_SCOPES - granted)
        if not _HISTORY_SCOPES & granted:
            missing.append("channels:history")
        if missing:
            raise SlackOAuthError(
                f"The app is missing permissions: {', '.join(missing)}. Add them, reinstall the app, then save again."
            )
    return {"team_id": team_id, "team_name": payload.get("team")}


async def verify_app_token(app_token: str) -> None:
    """Prove the app-level token can open the connection that hears replies."""
    if not app_token.startswith("xapp-"):
        raise SlackOAuthError("The app token starts with xapp-. It is on the app's Basic Information page.")
    payload = (await _call(app_token, "apps.connections.open")).json()
    if payload.get("error") == "missing_scope":
        raise SlackOAuthError("The app token needs the connections:write scope. Create a new one with it.")
    if not payload.get("ok") and payload.get("error") not in _PROBLEMS:
        raise SlackOAuthError("Slack refused the app token. Check that Socket Mode is on for this app.")
    if not payload.get("ok"):
        raise SlackOAuthError(f"App token: {_PROBLEMS[payload['error']]}")


async def announce(bot_token: str, channel: str) -> None:
    """Post in the channel, which is the only real proof that the bot can."""
    _checked(
        await _call(
            bot_token,
            "chat.postMessage",
            channel=channel,
            text="Sentinel is connected. New incidents will open a thread in this channel.",
        )
    )


def trusted_slack_email(user: Any, team_id: Optional[str]) -> Optional[str]:
    """The email of a Slack account, if it can be used to say who someone is.

    An admin is recognized by email alone, so the email has to be one Slack
    confirmed, on a live person's account in the connected workspace. A guest
    from another workspace in a shared channel could have any address there.
    """
    user = user or {}
    if user.get("deleted") or user.get("is_bot") or user.get("is_stranger"):
        return None
    if user.get("is_email_confirmed") is False:
        return None
    if team_id and user.get("team_id") != team_id:
        return None
    return (user.get("profile") or {}).get("email") or None


async def who_can_approve(
    bot_token: str, team_id: Optional[str], admin_emails: Iterable[str]
) -> List[Dict[str, Any]]:
    """For each admin, whether a Slack account carries their email.

    ``in_slack`` is None when Slack could not say; ``slack_id`` is their account.
    """

    async def look_up(email: str) -> Dict[str, Any]:
        try:
            payload = (await _call(bot_token, "users.lookupByEmail", email=email)).json()
        except SlackOAuthError:
            return {"email": email, "in_slack": None}
        if payload.get("ok"):
            account = payload.get("user") or {}
            known = (trusted_slack_email(account, team_id) or "").lower() == email.lower()
            return {
                "email": email,
                "in_slack": known,
                "slack_id": account.get("id") if known else None,
            }
        return {
            "email": email,
            "in_slack": False if payload.get("error") == "users_not_found" else None,
        }

    return list(await asyncio.gather(*(look_up(e) for e in admin_emails)))


def resolve_slack_bot_token(organization: Any) -> Optional[str]:
    """This organization's bot token, or None. Never one from the environment,
    which could point at a workspace nobody at the organization chose."""
    return getattr(organization, "slack_bot_token", None)
