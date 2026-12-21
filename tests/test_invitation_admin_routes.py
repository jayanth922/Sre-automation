"""An admin can see who still holds an invitation link, and stop it working.

The raw token is shown once, at creation, and only its hash is stored, so
before these routes an invitation sent to the wrong address stayed live for
its whole lifetime with no way to find or cancel it. The list shows only
pending invitations, because those are the ones that still let someone in.

These run against a real Postgres because the list is a filtered outer join
and the revoke takes the same row lock as acceptance; a stub would pass
whatever the SQL did.
"""

from __future__ import annotations

import contextlib
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select
from test_first_run_claim import _DATABASE_URL, _postgres_reachable, _scratch_database, _server_url

from backend import database, models
from sre_agent.api.v1 import invitations
from sre_agent.api.v1.auth_deps import get_current_user_and_org

pytestmark = pytest.mark.skipif(
    not _DATABASE_URL.startswith("postgresql"),
    reason="needs a live Postgres: the list is a filtered join and revoke takes a row lock",
)


@pytest.fixture(autouse=True)
def _needs_postgres():
    if not _postgres_reachable():
        pytest.skip(f"no Postgres at {_server_url()}")


def _now():
    return datetime.now(timezone.utc)


async def _seed(session_factory):
    """Two organizations, an admin and a member in the first, and one
    invitation in every state."""
    async with session_factory() as db:
        org, other = (
            models.Organization(name="Acme", api_key=uuid.uuid4().hex),
            models.Organization(name="Other", api_key=uuid.uuid4().hex),
        )
        db.add_all([org, other])
        await db.flush()
        admin = models.User(email="admin@acme.test", hashed_password="x", org_id=org.id, role=models.UserRole.ADMIN)
        member = models.User(email="member@acme.test", hashed_password="x", org_id=org.id, role=models.UserRole.MEMBER)
        db.add_all([admin, member])
        await db.flush()

        def invite(email, org_id=org.id, **kw):
            fields = dict(
                organization_id=org_id,
                email=email,
                token_hash=uuid.uuid4().hex,
                role=models.UserRole.MEMBER,
                invited_by_user_id=admin.id,
                expires_at=_now() + timedelta(days=7),
            )
            fields.update(kw)
            return models.OrgInvitation(**fields)

        rows = {
            "pending": invite("pending@x.test"),
            "accepted": invite("accepted@x.test", accepted_at=_now()),
            "revoked": invite("revoked@x.test", revoked_at=_now()),
            "expired": invite("expired@x.test", expires_at=_now() - timedelta(minutes=1)),
            "foreign": invite("foreign@x.test", org_id=other.id),
        }
        db.add_all(rows.values())
        await db.commit()
        return org, other, admin, member, {k: v.id for k, v in rows.items()}


@contextlib.asynccontextmanager
async def _client(session_factory, user):
    async def scratch_db():
        async with session_factory() as session:
            yield session

    app = FastAPI()
    app.include_router(invitations.organization_router, prefix="/api/v1")
    app.dependency_overrides[database.get_db] = scratch_db
    app.dependency_overrides[get_current_user_and_org] = lambda: user
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://invite-test") as client:
        yield client


@pytest.mark.asyncio
async def test_the_list_holds_only_this_orgs_pending_invitations_and_no_token():
    async with _scratch_database() as sessions:
        org, _, admin, _, ids = await _seed(sessions)
        async with _client(sessions, admin) as client:
            r = await client.get(f"/api/v1/organizations/{org.id}/invitations")
    assert r.status_code == 200
    body = r.json()
    assert [row["id"] for row in body] == [str(ids["pending"])]
    assert body[0]["invited_by_email"] == "admin@acme.test"
    assert "token" not in body[0] and "token_hash" not in body[0]


@pytest.mark.asyncio
async def test_members_and_other_orgs_are_refused():
    async with _scratch_database() as sessions:
        org, other, admin, member, _ = await _seed(sessions)
        async with _client(sessions, member) as client:
            assert (await client.get(f"/api/v1/organizations/{org.id}/invitations")).status_code == 403
        async with _client(sessions, admin) as client:
            assert (await client.get(f"/api/v1/organizations/{other.id}/invitations")).status_code == 404


@pytest.mark.asyncio
async def test_revoking_stops_the_link_and_is_audited_once():
    async with _scratch_database() as sessions:
        org, _, admin, _, ids = await _seed(sessions)
        url = f"/api/v1/organizations/{org.id}/invitations/{ids['pending']}"
        async with _client(sessions, admin) as client:
            assert (await client.delete(url)).status_code == 204
            assert (await client.delete(url)).status_code == 204
            listed = (await client.get(f"/api/v1/organizations/{org.id}/invitations")).json()
        async with sessions() as db:
            invitation = await db.get(models.OrgInvitation, ids["pending"])
            events = (
                await db.execute(
                    select(models.AuditEvent).where(models.AuditEvent.action_type == "ORG_INVITATION_REVOKED")
                )
            ).scalars().all()
    assert listed == []
    assert invitation.revoked_at is not None
    assert len(events) == 1
    assert events[0].organization_id == org.id


@pytest.mark.asyncio
async def test_an_accepted_or_foreign_invitation_cannot_be_revoked():
    async with _scratch_database() as sessions:
        org, _, admin, _, ids = await _seed(sessions)
        base = f"/api/v1/organizations/{org.id}/invitations"
        async with _client(sessions, admin) as client:
            assert (await client.delete(f"{base}/{ids['accepted']}")).status_code == 409
            assert (await client.delete(f"{base}/{ids['foreign']}")).status_code == 404
            assert (await client.delete(f"{base}/{uuid.uuid4()}")).status_code == 404
