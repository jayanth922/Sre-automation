"""The approval binding reaches a route the dashboard can read.

`approval_requests` holds, per request, the exact plan hash a person was asked
to authorize, who decided it and when, and when it lapses. Only the write
paths read it, so the incident page could show the hash it submits and never
what became of it. GET /incidents/{id}/approvals is the read side.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy.dialects import postgresql

from backend import models, schemas
from sre_agent.api.v1 import mission_control

ORG, OTHER_ORG, CLUSTER, INCIDENT, APPROVER = (uuid.uuid4() for _ in range(5))
NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)
HASH = "a" * 64


def _request(**overrides):
    row = {
        "id": uuid.uuid4(),
        "action_hash": HASH,
        "status": models.ApprovalStatus.PENDING,
        "approver_user_id": None,
        "created_at": NOW - timedelta(minutes=10),
        "expires_at": NOW + timedelta(minutes=20),
        "decided_at": None,
        "decided_by": None,
    }
    row.update(overrides)
    return SimpleNamespace(**row)


def _approver():
    return SimpleNamespace(id=APPROVER, email="oncall@example.com", full_name="On Call")


def test_a_pending_request_past_its_window_reads_as_expired():
    stale = _request(expires_at=NOW - timedelta(seconds=1))
    view = mission_control.approval_view(stale, None, NOW)
    assert view["status"] == "pending"
    assert view["effective_status"] == "expired"


def test_a_pending_request_inside_its_window_stays_pending():
    view = mission_control.approval_view(_request(), None, NOW)
    assert view["status"] == view["effective_status"] == "pending"


def test_a_naive_expiry_is_read_as_utc():
    naive = _request(expires_at=(NOW - timedelta(minutes=1)).replace(tzinfo=None))
    assert mission_control.approval_view(naive, None, NOW)["effective_status"] == "expired"


def test_a_decided_request_names_its_approver_and_keeps_its_status():
    decided = _request(
        status=models.ApprovalStatus.APPROVED,
        approver_user_id=APPROVER,
        decided_at=NOW - timedelta(minutes=5),
        # Decided requests are final: a closed window does not rewrite them.
        expires_at=NOW - timedelta(minutes=1),
    )
    view = mission_control.approval_view(decided, _approver(), NOW)
    assert view["effective_status"] == "approved"
    assert view["approver"] == {
        "id": APPROVER,
        "email": "oncall@example.com",
        "full_name": "On Call",
    }
    assert view["decided_at"] == NOW - timedelta(minutes=5)


def test_a_deleted_approver_leaves_the_decision_without_a_name():
    orphan = _request(status=models.ApprovalStatus.APPROVED, decided_at=NOW)
    view = mission_control.approval_view(orphan, None, NOW)
    assert view["approver"] is None
    assert view["approver_user_id"] is None
    assert view["effective_status"] == "approved"


def test_the_view_says_whether_a_person_or_the_harness_decided():
    harness = _request(
        status=models.ApprovalStatus.APPROVED,
        approver_user_id=APPROVER,
        decided_at=NOW,
        decided_by="harness",
    )
    assert mission_control.approval_view(harness, _approver(), NOW)["decided_by"] == "harness"
    # Decided before the column existed: not recorded, not guessed.
    legacy = _request(status=models.ApprovalStatus.APPROVED, approver_user_id=APPROVER, decided_at=NOW)
    assert mission_control.approval_view(legacy, _approver(), NOW)["decided_by"] is None


def test_a_person_is_the_default_decider():
    request = schemas.ApprovalDecisionRequest(approval_request_id=uuid.uuid4(), action_hash=HASH)
    assert request.approved_by == "human"
    harness = schemas.ApprovalDecisionRequest(
        approval_request_id=uuid.uuid4(), action_hash=HASH, approved_by="harness"
    )
    assert harness.approved_by == "harness"


def test_an_unknown_decider_is_refused():
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        schemas.ApprovalDecisionRequest(
            approval_request_id=uuid.uuid4(), action_hash=HASH, approved_by="robot"
        )


def test_a_plain_string_status_is_accepted():
    view = mission_control.approval_view(_request(status="expired"), None, NOW)
    assert view["status"] == view["effective_status"] == "expired"


class _Db:
    def __init__(self, rows):
        self.rows = rows
        self.statement = None

    async def execute(self, statement):
        self.statement = statement
        return SimpleNamespace(all=lambda: self.rows)


def _list(rows):
    db = _Db(rows)
    user = SimpleNamespace(id=uuid.uuid4(), org_id=ORG)
    incident = SimpleNamespace(id=INCIDENT, cluster_id=CLUSTER)
    result = asyncio.run(
        mission_control.list_incident_approvals(
            incident_id=str(INCIDENT), user=user, db=db, owned_incident=incident
        )
    )
    return result, db.statement


def _compiled(statement):
    compiled = statement.compile(dialect=postgresql.dialect())
    return str(compiled), compiled.params


def test_the_route_is_scoped_to_incident_cluster_and_organization():
    _, statement = _list([])
    sql, params = _compiled(statement)
    where = sql.split("WHERE", 1)[1]
    for column in (
        "approval_requests.incident_id",
        "approval_requests.organization_id",
        "approval_requests.cluster_id",
    ):
        assert column in where
    assert INCIDENT in params.values()
    assert CLUSTER in params.values()
    assert ORG in params.values()


def test_the_approver_is_named_only_from_the_callers_organization():
    _, statement = _list([])
    sql, _ = _compiled(statement)
    join = sql.split("LEFT OUTER JOIN", 1)[1].split("WHERE", 1)[0]
    assert "users.id = approval_requests.approver_user_id" in join
    assert "users.org_id" in join


def test_the_route_lists_newest_first():
    _, statement = _list([])
    sql, _ = _compiled(statement)
    assert "ORDER BY approval_requests.created_at DESC" in sql


def test_every_row_satisfies_the_response_schema():
    rows = [
        (
            _request(
                status=models.ApprovalStatus.APPROVED,
                approver_user_id=APPROVER,
                decided_at=NOW,
                decided_by="harness",
            ),
            _approver(),
        ),
        (_request(expires_at=datetime.now(timezone.utc) - timedelta(hours=1)), None),
    ]
    result, _ = _list(rows)
    parsed = [schemas.ActionApprovalResponse.model_validate(item) for item in result]
    assert parsed[0].decided_by == "harness"
    assert parsed[1].decided_by is None
    assert parsed[0].approver is not None
    assert parsed[0].approver.email == "oncall@example.com"
    assert parsed[1].approver is None
    assert parsed[1].status == "pending"
    assert parsed[1].effective_status == "expired"
    assert all(p.action_hash == HASH for p in parsed)
