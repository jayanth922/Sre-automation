import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status

from backend.rate_limit import rate_limit
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession

from backend import schemas, crud, auth, database, models
from sre_agent.api.v1.auth_deps import get_current_user_and_org

router = APIRouter(
    prefix="/auth",
    tags=["auth"],
)


_TRUTHY = {"1", "true", "yes", "on"}


def open_registration_enabled() -> bool:
    """Whether a stranger may create an organisation without an invitation.

    Off by default. A self-hosted install is claimed once by its first admin
    (see the /setup router) and everyone after that joins by invitation, which
    crud.create_user already documents as the only way into an existing
    organisation. Left open, /auth/register would let anyone who can reach the
    dashboard mint their own tenant on someone else's box. Hosted deployments
    that genuinely want public sign-up set ALLOW_OPEN_REGISTRATION=true.
    """
    return (os.getenv("ALLOW_OPEN_REGISTRATION") or "").strip().lower() in _TRUTHY


def _build_access_token(user: models.User, session_id: uuid.UUID) -> str:
    """An access token for one sign-in.

    `sid` is the refresh family. auth_deps refuses the token once that family
    has no live row, so signing out ends it at once, not when it expires.
    """
    return auth.create_access_token(
        data={
            "sub": user.email,
            "sid": str(session_id),
            "role": user.role,
            "user_id": str(user.id),
            "org_id": str(user.org_id),
            "full_name": user.full_name or "",
        },
        expires_delta=timedelta(minutes=auth.ACCESS_TOKEN_EXPIRE_MINUTES),
    )


def _set_refresh_cookie(response: Response, raw: str) -> None:
    response.set_cookie(
        key=auth.REFRESH_COOKIE_NAME,
        value=raw,
        httponly=True,
        secure=auth.COOKIE_SECURE,
        samesite="lax",
        path="/",
        max_age=auth.REFRESH_TOKEN_EXPIRE_DAYS * 24 * 3600,
    )


def _clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(auth.REFRESH_COOKIE_NAME, path="/")


def _refresh_rejected(detail: str) -> HTTPException:
    """A 401 that also expires the presented refresh cookie.

    FastAPI discards headers set on the injected Response when a handler
    raises, so the expiry has to travel on the exception. Without it a dead
    cookie outlives its session, and the console's route guard keeps
    sending the browser back from /login.
    """
    expired = Response()
    _clear_refresh_cookie(expired)
    return HTTPException(
        status_code=401,
        detail=detail,
        headers={"set-cookie": expired.headers["set-cookie"]},
    )


# Two tabs share one cookie and can refresh in the same moment. The second
# presents the token the first just replaced; for this long that is a race,
# not a replay.
_ROTATION_GRACE = timedelta(seconds=10)


def _refresh_expiry() -> datetime:
    return datetime.now(timezone.utc) + timedelta(days=auth.REFRESH_TOKEN_EXPIRE_DAYS)


async def _issue_refresh(db: AsyncSession, response: Response, user: models.User, family_id: uuid.UUID) -> None:
    raw = auth.generate_refresh_token()
    expires_at = _refresh_expiry()
    await crud.create_refresh_session(db, user.id, auth.hash_refresh_token(raw), family_id, expires_at)
    _set_refresh_cookie(response, raw)

@router.post("/register", response_model=schemas.UserResponse, dependencies=[Depends(rate_limit(3, 60))])
async def register(user: schemas.UserCreate, db: AsyncSession = Depends(database.get_db)):
    """Create an organisation and its founding admin.

    While the install is unclaimed this is simply the claim by another name, so
    it stays open; the dashboard uses /api/v1/setup/claim, which additionally
    signs the new admin in. Once a user exists it is closed, because joining an
    existing organisation is exclusively an invitation flow.
    """
    await crud.lock_for_claim(db)
    if await crud.count_users(db) > 0 and not open_registration_enabled():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Self-serve registration is closed on this installation. Ask an "
                "administrator for an invitation."
            ),
        )

    db_user = await crud.get_user_by_email(db, email=user.email)
    if db_user:
        raise HTTPException(status_code=400, detail="Email already registered")

    return await crud.create_user(db=db, user=user)


@router.post("/token", response_model=schemas.Token, dependencies=[Depends(rate_limit(5, 60))])
async def login_for_access_token(
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    response: Response,
    db: AsyncSession = Depends(database.get_db),
):
    user = await crud.get_user_by_email(db, email=form_data.username)
    if not user or not auth.verify_password(form_data.password, user.hashed_password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )

    # Only after the password matched, so it tells a stranger nothing.
    if not user.is_active:
        raise HTTPException(
            status_code=403,
            detail="This account has been deactivated. Ask an admin of your organization to reactivate it.",
        )

    # Start a fresh refresh-token family and set the httpOnly cookie.
    session_id = uuid.uuid4()
    await _issue_refresh(db, response, user, family_id=session_id)
    return {"access_token": _build_access_token(user, session_id), "token_type": "bearer"}


@router.post("/refresh", response_model=schemas.Token, dependencies=[Depends(rate_limit(30, 60))])
async def refresh_access_token(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(database.get_db),
):
    """Rotate the refresh token and mint a new access token.

    A rotated token presented again means somebody kept a copy, so the whole
    family is revoked. A token whose session has already ended is not that:
    it is an old tab, and the reason says so.
    """
    raw = request.cookies.get(auth.REFRESH_COOKIE_NAME)
    if not raw:
        raise HTTPException(status_code=401, detail="No refresh session")

    session = await crud.get_refresh_session_by_hash(db, auth.hash_refresh_token(raw))
    if not session:
        raise _refresh_rejected("Invalid refresh session")

    # A sign-out may have committed while this waited for the lock, so what
    # was read before it no longer counts.
    await crud.lock_user_sessions(db, session.user_id)
    await db.refresh(session)
    user = await db.get(models.User, session.user_id)

    now = datetime.now(timezone.utc)
    expires_at = session.expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)

    if session.revoked:
        if not await crud.session_is_live(db, session.family_id, session.user_id):
            raise _refresh_rejected("This session has ended")
        rotated = await crud.last_rotated_session(db, session.family_id)
        if rotated and rotated[0] == session.id and now - rotated[1] < _ROTATION_GRACE and user and user.is_active:
            # The other tab's response carries the new cookie; this one must
            # not overwrite it.
            return {"access_token": _build_access_token(user, session.family_id), "token_type": "bearer"}
        await crud.revoke_refresh_family(db, session.family_id)
        raise _refresh_rejected("Refresh session reuse detected")

    if expires_at <= now:
        await crud.revoke_refresh_session(db, session)
        raise _refresh_rejected("Refresh session expired")

    if not user or not user.is_active:
        await crud.revoke_refresh_family(db, session.family_id)
        raise _refresh_rejected("User inactive")

    # Rotate: revoke the presented token, issue a new one in the same family.
    replacement = auth.generate_refresh_token()
    await crud.rotate_refresh_session(db, session, auth.hash_refresh_token(replacement), _refresh_expiry())
    _set_refresh_cookie(response, replacement)
    return {"access_token": _build_access_token(user, session.family_id), "token_type": "bearer"}


@router.post("/logout")
async def logout(request: Request, response: Response, db: AsyncSession = Depends(database.get_db)):
    """End this sign-in on the server, then clear the cookie.

    Revoking the family stops its access tokens, WebSocket tickets and open
    streams too. The bearer token names the same sign-in as the cookie, and
    is honoured so that a caller without the cookie can still sign out. Other
    sign-ins, this user's included, are left alone.
    """
    ended: set[uuid.UUID] = set()
    raw = request.cookies.get(auth.REFRESH_COOKIE_NAME)
    if raw:
        session = await crud.get_refresh_session_by_hash(db, auth.hash_refresh_token(raw))
        if session:
            ended.add(session.family_id)
    scheme, _, bearer = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer":
        claims = auth.decode_access_token(bearer.strip())
        session_id = auth.session_id_from_claims(claims)
        if session_id and not (claims or {}).get("purpose"):
            ended.add(session_id)
    for family_id in ended:
        await crud.revoke_refresh_family(db, family_id)
    _clear_refresh_cookie(response)
    return {"status": "logged_out"}


@router.get("/me", response_model=schemas.UserProfileResponse)
async def read_current_user(
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
):
    organization = await crud.get_org_by_id(db, user.org_id)
    if not organization:
        raise HTTPException(status_code=404, detail="Organization not found")

    display_name = user.full_name.strip() if user.full_name and user.full_name.strip() else user.email
    return schemas.UserProfileResponse(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        display_name=display_name,
        role=user.role,
        org_id=user.org_id,
        organization_name=organization.name,
        is_active=user.is_active,
        created_at=user.created_at,
    )


@router.post("/password", dependencies=[Depends(rate_limit(5, 60))])
async def reset_password(
    payload: schemas.PasswordResetRequest,
    response: Response,
    user: models.User = Depends(get_current_user_and_org),
    db: AsyncSession = Depends(database.get_db),
):
    """Change the signed-in user's password.

    A password is changed because it may be known to someone else, so every
    session the user holds ends now, access tokens and open streams included,
    and this browser alone gets a new one: its next request finds its access
    token refused and refreshes with the new cookie.
    The rate limit is there because a stolen access token could otherwise
    guess the current password here without limit.
    """
    if not auth.verify_password(payload.current_password, user.hashed_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    if auth.verify_password(payload.new_password, user.hashed_password):
        raise HTTPException(status_code=400, detail="The new password must differ from the current one")

    user.hashed_password = auth.get_password_hash(payload.new_password)
    await crud.revoke_all_user_refresh_sessions(db, user.id)
    db.add(
        models.AuditEvent(
            organization_id=user.org_id,
            cluster_id=None,
            actor_type="USER",
            actor_id=str(user.id),
            action_type="USER_PASSWORD_CHANGED",
            resource_target=f"user/{user.id}",
            outcome="SUCCESS",
        )
    )
    await db.commit()
    await _issue_refresh(db, response, user, family_id=uuid.uuid4())
    return {"message": "Password updated. Every other session is now signed out."}
