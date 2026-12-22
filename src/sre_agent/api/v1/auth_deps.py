"""Shared authentication dependencies for all API v1 routers."""

import os
import secrets
import uuid

from fastapi import Depends, Header, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.ext.asyncio import AsyncSession

from backend import crud, models, database
from backend.auth import decode_access_token, session_id_from_claims

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="auth/token")


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_session_id(token: str = Depends(oauth2_scheme)) -> uuid.UUID:
    """The sign-in the bearer token belongs to.

    Only names it. ``get_current_user_and_org`` is what checks it still stands.
    """
    session_id = session_id_from_claims(decode_access_token(token))
    if session_id is None:
        raise _unauthorized("Could not validate credentials")
    return session_id


async def get_current_user_and_org(
    token: str = Depends(oauth2_scheme),
    db: AsyncSession = Depends(database.get_db),
) -> models.User:
    """Validate JWT and return the authenticated user.

    The signature alone is not enough: the sign-in it names must still be live
    in the database, so signing out ends it here at once. A token carrying a
    ``purpose`` (a WebSocket ticket, which travels in a URL) is not an API
    credential.
    """
    payload = decode_access_token(token)
    session_id = session_id_from_claims(payload)
    if payload is None or session_id is None or payload.get("purpose"):
        raise _unauthorized("Could not validate credentials")
    user = await crud.get_user_by_email(db, email=payload.get("sub"))
    if user is None:
        raise HTTPException(status_code=401, detail="User not found")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="User account is deactivated")
    if not await crud.session_is_live(db, session_id, user.id):
        raise _unauthorized("This session has ended")
    return user


async def require_admin(
    user: models.User = Depends(get_current_user_and_org),
) -> models.User:
    """Require the authenticated user to be an org admin."""
    if user.role != models.UserRole.ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator privileges required",
        )
    return user


async def require_internal_token(x_internal_token: str = Header(default="")) -> None:
    """Gate legacy single-tenant endpoints in ``agent_runtime.py`` (invocation,
    agent-state, approve, metrics) that predate the multi-tenant org/user model
    and so have no ``get_current_user_and_org`` context to authenticate against.

    Unset ``INTERNAL_API_TOKEN`` denies all access rather than defaulting open.
    """
    expected = os.getenv("INTERNAL_API_TOKEN", "")
    if not expected or not secrets.compare_digest(x_internal_token, expected):
        raise HTTPException(status_code=403, detail="Internal endpoint")
