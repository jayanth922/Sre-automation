"""Organization member management.

Any authenticated member can view the roster. Only admins can change a
member's role or activation status. Guardrails prevent an org from locking
itself out by demoting or deactivating its last active admin.
"""
import asyncio
import json
import logging
import os
import uuid
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from backend import crud, database, models, schemas
from sre_agent import war_room_service
from sre_agent.api.v1.auth_deps import get_current_user_and_org, require_admin
from sre_agent.langfuse_run import LangfuseKeysError, check_keys
from sre_agent.multitenant import slack_oauth

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/organization/members",
    tags=["members"],
    dependencies=[Depends(get_current_user_and_org)],
)

# Separate router (same file, sibling prefix) for org-level info such as
# whether Slack is connected — kept out of the /members prefix since it's
# not member data.
organization_router = APIRouter(
    prefix="/organization",
    tags=["organization"],
    dependencies=[Depends(get_current_user_and_org)],
)


@router.get("", response_model=List[schemas.OrgMemberResponse])
async def list_members(
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
):
    """List all members of the caller's organization."""
    return await crud.get_users_for_org(db, user.org_id)


@organization_router.get("", response_model=schemas.OrgResponse)
async def get_organization(
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
):
    """Return the caller's organization, including Slack-connected status."""
    org = await crud.get_org_by_id(db, user.org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    return org


def _record_connection(
    db: AsyncSession, admin: models.User, action_type: str, details: dict
) -> None:
    """Commits with the connection itself. Never given a token or a key."""
    db.add(
        models.AuditEvent(
            organization_id=admin.org_id,
            cluster_id=None,
            actor_type="USER",
            actor_id=str(admin.id),
            action_type=action_type,
            resource_target=f"organization/{admin.org_id}",
            outcome="SUCCESS",
            details=json.dumps(details, sort_keys=True),
        )
    )


async def _slack_status(db: AsyncSession, org: models.Organization) -> dict:
    """What works, and who can approve. Never returns a token."""
    connected = bool(org.slack_bot_token)
    admins = [
        u.email
        for u in await crud.get_users_for_org(db, org.id)
        if u.is_active and u.role == models.UserRole.ADMIN
    ]
    return {
        "connected": connected,
        "listening": await war_room_service.slack_bot_listening(org.id),
        "has_app_token": bool(org.slack_app_token or os.getenv("SLACK_APP_TOKEN")),
        "team_id": org.slack_team_id,
        "channel": org.slack_channel,
        "admins": (
            await slack_oauth.who_can_approve(org.slack_bot_token, org.slack_team_id, admins)
            if connected
            else [{"email": e, "in_slack": None} for e in admins]
        ),
    }


@organization_router.get("/slack")
async def get_slack(
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
):
    org = await crud.get_org_by_id(db, user.org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    return await _slack_status(db, org)


@organization_router.post("/slack")
async def connect_slack(
    payload: schemas.SlackConnect,
    admin: models.User = Depends(require_admin),
    db: AsyncSession = Depends(database.get_db),
):
    """Check both tokens and the channel with Slack, save them, start listening."""
    org = await crud.get_org_by_id(db, admin.org_id)
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    bot_token = (payload.bot_token or "").strip() or org.slack_bot_token
    app_token = (payload.app_token or "").strip() or org.slack_app_token
    channel = payload.channel.strip()
    if not bot_token or not app_token or not channel:
        raise HTTPException(status_code=400, detail="Slack needs the bot token, the app token and a channel.")
    try:
        verified = await slack_oauth.verify_bot_token(bot_token)
        await slack_oauth.verify_app_token(app_token)
        await slack_oauth.announce(bot_token, channel)
    except slack_oauth.SlackOAuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    _record_connection(
        db, admin, "ORG_SLACK_CONNECTED", {"team_id": verified["team_id"], "channel": channel}
    )
    org = await crud.set_org_slack_installation(
        db,
        admin.org_id,
        bot_token=bot_token,
        team_id=verified["team_id"],
        app_token=app_token,
        channel=channel,
    )
    try:
        await war_room_service.start_slack_bot(org)
        for _ in range(12):  # Usually under two seconds.
            if await war_room_service.slack_bot_listening(org.id):
                break
            await asyncio.sleep(0.5)
    except Exception:
        # The page reports that replies are not heard yet.
        logger.exception("slack bot did not start after connecting")
    return await _slack_status(db, org)


@organization_router.post("/langfuse", response_model=schemas.OrgResponse)
async def set_langfuse_config(
    payload: schemas.LangfuseConfigSet,
    admin: models.User = Depends(require_admin),
    db: AsyncSession = Depends(database.get_db),
):
    """Admin pastes their own Langfuse project's public/secret key. Stored on
    Organization.langfuse_*, so tracing.py traces this org's agent runs to
    its own project instead of running untraced (no operator-wide default —
    see Organization.langfuse_public_key's docstring)."""
    public_key, secret_key = payload.public_key.strip(), payload.secret_key.strip()
    try:
        host, project = await check_keys(public_key, secret_key, payload.host)
    except LangfuseKeysError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    _record_connection(db, admin, "ORG_LANGFUSE_CONNECTED", {"project": project})
    org = await crud.set_org_langfuse_config(
        db, admin.org_id, public_key=public_key, secret_key=secret_key, host=host
    )
    if not org:
        raise HTTPException(status_code=404, detail="Organization not found")
    return schemas.OrgResponse.model_validate(org).model_copy(update={"langfuse_project": project})


async def _member_in_org(db: AsyncSession, member_id: uuid.UUID, org_id: uuid.UUID) -> models.User:
    member = await crud.get_user_by_id(db, member_id)
    if not member or member.org_id != org_id:
        raise HTTPException(status_code=404, detail="Member not found")
    return member


def _record_access_change(
    db: AsyncSession, admin: models.User, member: models.User, action_type: str, details: dict
) -> None:
    """Who may do what is part of the record. Commits with the change itself."""
    db.add(
        models.AuditEvent(
            organization_id=admin.org_id,
            cluster_id=None,
            actor_type="USER",
            actor_id=str(admin.id),
            action_type=action_type,
            resource_target=f"user/{member.id}",
            outcome="SUCCESS",
            details=json.dumps({"email": member.email, **details}, sort_keys=True),
        )
    )


@router.patch("/{member_id}/role", response_model=schemas.OrgMemberResponse)
async def update_member_role(
    member_id: uuid.UUID,
    payload: schemas.MemberRoleUpdate,
    admin: models.User = Depends(require_admin),
    db: AsyncSession = Depends(database.get_db),
):
    """Assign or revoke admin for a member (admin only)."""
    member = await _member_in_org(db, member_id, admin.org_id)

    # Prevent removing the last active admin (would lock the org out).
    if (
        member.role == models.UserRole.ADMIN
        and payload.role != models.UserRole.ADMIN
        and await crud.count_active_admins(db, admin.org_id) <= 1
    ):
        raise HTTPException(
            status_code=400,
            detail="Cannot demote the last remaining admin. Promote another member first.",
        )

    if member.role != payload.role:
        _record_access_change(
            db, admin, member, "USER_ROLE_CHANGED",
            {"from": models.UserRole(member.role).value, "to": models.UserRole(payload.role).value},
        )
    return await crud.update_user_role(db, member, payload.role)


@router.patch("/{member_id}/status", response_model=schemas.OrgMemberResponse)
async def update_member_status(
    member_id: uuid.UUID,
    payload: schemas.MemberStatusUpdate,
    admin: models.User = Depends(require_admin),
    db: AsyncSession = Depends(database.get_db),
):
    """Activate or deactivate a member (admin only). Deactivating logs them out."""
    member = await _member_in_org(db, member_id, admin.org_id)

    if member.id == admin.id and not payload.is_active:
        raise HTTPException(status_code=400, detail="You cannot deactivate your own account.")

    if (
        not payload.is_active
        and member.role == models.UserRole.ADMIN
        and await crud.count_active_admins(db, admin.org_id) <= 1
    ):
        raise HTTPException(
            status_code=400,
            detail="Cannot deactivate the last remaining admin.",
        )

    if member.is_active != payload.is_active:
        _record_access_change(
            db, admin, member, "USER_REACTIVATED" if payload.is_active else "USER_DEACTIVATED", {}
        )
    return await crud.set_user_active(db, member, payload.is_active)
