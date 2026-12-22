#!/usr/bin/env python3
"""Invitation security regression tests for T05."""

import ast
import inspect
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from sre_agent.invitation_rules import (
    InvitationStateError,
    invited_user_attributes,
    validate_invitation_state,
)


_ROOT = Path(__file__).resolve().parents[1]


def _invitation(**overrides):
    now = datetime.now(timezone.utc)
    values = {
        "email": "invitee@example.com",
        "organization_id": "org-a",
        "role": "member",
        "expires_at": now + timedelta(hours=1),
        "accepted_at": None,
        "revoked_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _function_source(path: Path, function_name: str) -> str:
    source = path.read_text()
    tree = ast.parse(source)
    node = next(
        item
        for item in ast.walk(tree)
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
        and item.name == function_name
    )
    lines = source.splitlines()
    return "\n".join(lines[node.lineno - 1 : node.end_lineno])


def test_live_invitation_is_acceptable():
    validate_invitation_state(_invitation())


@pytest.mark.parametrize(
    ("field", "detail"),
    [
        ("accepted_at", "Invitation already accepted"),
        ("revoked_at", "Invitation revoked"),
    ],
)
def test_replay_and_revocation_are_rejected(field, detail):
    invitation = _invitation(**{field: datetime.now(timezone.utc)})
    with pytest.raises(InvitationStateError, match=detail):
        validate_invitation_state(invitation)


def test_expired_invitation_is_rejected_with_naive_database_timestamp():
    invitation = _invitation(
        expires_at=datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(seconds=1)
    )
    with pytest.raises(InvitationStateError, match="Invitation expired"):
        validate_invitation_state(invitation)


def test_invitation_fixes_role_organization_and_email_server_side():
    invitation = _invitation(role="member")
    malicious_client_role = "admin"
    attributes = invited_user_attributes(
        invitation,
        hashed_password="hashed",
        full_name="Invited User",
    )

    assert malicious_client_role != invitation.role
    assert attributes["role"] == invitation.role
    assert attributes["org_id"] == invitation.organization_id
    assert attributes["email"] == invitation.email
    assert "requested_role" not in inspect.signature(invited_user_attributes).parameters


def test_accept_route_hashes_and_locks_token_without_using_client_role():
    path = _ROOT / "src" / "sre_agent" / "api" / "v1" / "invitations.py"
    block = _function_source(path, "accept_invitation")
    assert "auth.hash_refresh_token(payload.token)" in block
    assert ".with_for_update()" in block
    assert "validate_invitation_state(invitation, now)" in block
    assert "payload.role" not in block
    assert "invited_user_attributes(" in block


def test_creation_is_admin_only_org_scoped_and_returns_raw_token_once():
    source = (_ROOT / "src" / "sre_agent" / "api" / "v1" / "invitations.py").read_text()
    block = _function_source(
        _ROOT / "src" / "sre_agent" / "api" / "v1" / "invitations.py",
        "create_invitation",
    )
    assert "dependencies=[Depends(get_current_user_and_org)]" in source
    assert "admin: models.User = Depends(require_admin)" in block
    assert "admin.org_id != org_id" in block
    assert "token_hash=auth.hash_refresh_token(raw_token)" in block
    assert "token=raw_token" in block
    assert "ORG_INVITATION_CREATED" in block


def test_acceptance_writes_canonical_organization_audit_event():
    block = _function_source(
        _ROOT / "src" / "sre_agent" / "api" / "v1" / "invitations.py",
        "accept_invitation",
    )
    assert "models.AuditEvent" in (
        _ROOT / "src" / "sre_agent" / "api" / "v1" / "invitations.py"
    ).read_text()
    assert "ORG_INVITATION_ACCEPTED" in block
    assert "organization_id=invitation.organization_id" in block


def test_registration_always_creates_a_new_organization():
    block = _function_source(_ROOT / "src" / "backend" / "crud.py", "create_user")
    assert "get_org_by_name" not in block
    assert "models.Organization(" in block
    assert "role=models.UserRole.ADMIN" in block


def test_model_and_migration_store_only_token_hash_and_extend_audit_scope():
    models_source = (_ROOT / "src" / "backend" / "models.py").read_text()
    migration_source = (
        _ROOT
        / "src"
        / "backend"
        / "alembic"
        / "versions"
        / "9c0d1e2f3a4b_add_org_invitations.py"
    ).read_text()
    invitation_model = models_source.split("class OrgInvitation", 1)[1]
    assert "token_hash" in invitation_model
    assert "raw_token" not in invitation_model
    assert 'down_revision: Union[str, None] = "0a1b2c3d4e5f"' in migration_source
    assert '"org_invitations"' in migration_source
    assert '"organization_id"' in migration_source
    assert '"audit_events"' in migration_source
    assert "nullable=True" in migration_source


def test_invitation_routers_are_mounted():
    source = (_ROOT / "src" / "sre_agent" / "agent_runtime.py").read_text()
    assert 'app.include_router(invitations.organization_router, prefix="/api/v1")' in source
    assert 'app.include_router(invitations.router, prefix="/api/v1")' in source


def _route_set(name: str) -> str:
    """One of the dashboard's route sets, as the line that declares it."""
    dashboard = _ROOT / "apps" / "dashboard"
    for path in (dashboard / "proxy.ts", dashboard / "lib" / "public-pages.ts"):
        for line in path.read_text().splitlines():
            if line.strip().removeprefix("export ").startswith(f"const {name} = "):
                return line
    raise AssertionError(f"the dashboard no longer declares {name}")


def test_the_accept_page_is_reachable_with_or_without_a_session():
    """An invitee has no session cookie -- that is the entire point of one.

    If /accept-invite is not public the proxy redirects them to /login before
    the page renders, and the invitation is unusable. Neither the type check
    nor the production build notices: both pass on a page nobody can reach.
    Someone already signed in may open an invitation too, so the page must not
    be one of those that bounce a session back to the console.
    """
    assert '"/accept-invite"' in _route_set("PUBLIC_PAGES")
    assert '"/accept-invite"' not in _route_set("SIGNED_OUT_ONLY")


def test_the_dashboard_calls_both_invitation_endpoints():
    """Mounted routers with no caller is the state this flow was just in."""
    team_page = (
        _ROOT
        / "apps"
        / "dashboard"
        / "app"
        / "(dashboard)"
        / "clusters"
        / "[id]"
        / "team"
        / "page.tsx"
    ).read_text()
    accept_page = (
        _ROOT / "apps" / "dashboard" / "app" / "(auth)" / "accept-invite" / "page.tsx"
    ).read_text()
    assert "api.post<Invitation>(`/organizations/${orgId}/invitations`" in team_page
    assert 'fetch("/api/v1/invitations/accept"' in accept_page
    # The raw token is returned exactly once, so the page has to hand it over
    # rather than assume it can be fetched again.
    assert "It is shown only once" in team_page


def test_pending_invitations_can_be_listed_and_revoked():
    """The token is shown once and only its hash is kept, so without these an
    invitation sent to the wrong address stayed live with no way to stop it."""
    path = _ROOT / "src" / "sre_agent" / "api" / "v1" / "invitations.py"
    listing = _function_source(path, "list_invitations")
    revoke = _function_source(path, "revoke_invitation")
    for block in (listing, revoke):
        assert "admin: models.User = Depends(require_admin)" in block
        assert "admin.org_id != org_id" in block
    assert '@organization_router.get("", response_model=List[schemas.InvitationResponse])' in path.read_text()
    from backend.schemas import InvitationResponse

    assert not [f for f in InvitationResponse.model_fields if "token" in f]
    # The same lock acceptance takes, so a revoke and an accept serialise.
    assert ".with_for_update()" in revoke
    assert "models.OrgInvitation.organization_id == org_id" in revoke
    assert "ORG_INVITATION_REVOKED" in revoke

    team_page = (_ROOT / "apps" / "dashboard" / "app" / "(dashboard)" / "clusters" / "[id]" / "team" / "page.tsx").read_text()
    assert "api.get<PendingInvitation[]>(`/organizations/${orgId}/invitations`)" in team_page
    assert "api.delete(`/organizations/${orgId}/invitations/${inv.id}`)" in team_page
