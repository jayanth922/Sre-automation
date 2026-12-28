"""What a run came to, which is not the same as its process having ended."""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as Row
from uuid import uuid4

import pytest

from backend.models import ApprovalStatus, IncidentStatus, JobStatus, RemediationGateApproval
from backend.schemas import RunOutcome
from sre_agent.run_outcome import classify

T0 = datetime(2026, 12, 20, 5, 0, tzinfo=timezone.utc)


def at(minutes):
    return T0 + timedelta(minutes=minutes)


def job(status=JobStatus.COMPLETED, stop=None):
    return Row(id="run-1", status=status, cancel_requested_at=stop)


def offer(status, decided=None):
    return Row(
        status=status, decided_by="human", created_at=at(3), decided_at=decided, expires_at=at(33)
    )


def event(kind, minute=6, **payload):
    return Row(event_type=kind, payload_json=json.dumps(payload), created_at=at(minute))


def act(action="rollback", status="EXECUTED", verdict=None, detail="", minute=6):
    row = {"action_type": action, "target": "checkout", "status": status, "detail": detail}
    check = {"status": verdict} if verdict else None
    return event("act", minute, act_report={"live_results": [row], "verification": check})


def outcome(run=None, *, incident=IncidentStatus.INVESTIGATED, offers=(), events=(), now=at(10)):
    result = classify(
        run or job(), incident_status=incident, approvals=offers, events=events, now=now
    )
    RunOutcome(**result)  # what the API will send
    return result


YES = offer(ApprovalStatus.APPROVED, at(5))


@pytest.mark.parametrize(
    ("report", "state"),
    [
        (act(verdict="RESOLVED"), "fixed"),
        (act(verdict="FAILED"), "fix_failed"),
        (act(status="ERROR"), "fix_failed"),
        (act(verdict="INCONCLUSIVE"), "fix_unconfirmed"),
        (act(), "fix_unconfirmed"),
        (act(detail="no write: already at target"), "nothing_ran"),
        (act(status="BLOCKED"), "nothing_ran"),
    ],
)
def test_an_approved_run_is_judged_by_what_ran_and_what_the_check_found(report, state):
    assert outcome(offers=[YES], events=[report])["state"] == state


def test_an_approved_fix_is_being_applied_until_its_report_lands():
    busy = IncidentStatus.REMEDIATION_IN_PROGRESS
    assert outcome(incident=busy, offers=[YES])["state"] == "applying"
    # A report written before the yes is about the plan, not about the fix.
    assert outcome(incident=busy, offers=[YES], events=[act(minute=4)])["state"] == "applying"
    cut = [event("remediation_interrupted")]
    assert outcome(incident=busy, offers=[YES], events=cut)["state"] == "fix_unconfirmed"


def step(gate, status, minute=6):
    return event(
        "act", minute, source="incident_remediation_workflow", gate=gate, status=status
    )


def test_a_code_fix_is_judged_by_its_own_steps():
    asked = dict(vars(YES), gate="start_fix")
    yes = [Row(**asked)]
    plan = act(action="escalate", minute=3)
    tested = [plan, step("start_fix", "APPROVED", 5), step("raise_pr", "PENDING", 7)]
    assert outcome(offers=yes, events=tested)["state"] == "code_fix_running"
    # A step nothing followed for hours belongs to a workflow that died.
    assert outcome(offers=yes, events=tested, now=at(90))["state"] == "code_fix_ended"
    closed = IncidentStatus.RESOLVED
    assert outcome(incident=closed, offers=yes, events=tested)["state"] == "code_fix_ended"

    opened = outcome(
        incident=closed, offers=yes, events=[*tested, step("raise_pr", "PR_CREATED", 9)]
    )
    assert (opened["state"], opened["acted_at"]) == ("pull_request", at(9))
    denied = [*tested, step("raise_pr", "DENIED", 9)]
    assert outcome(offers=yes, events=denied)["state"] == "code_fix_ended"


def test_a_code_fix_nobody_approved_is_not_called_ended():
    writing = [act(action="escalate", minute=3), step("generate_patch", "PENDING")]
    assert outcome(events=writing)["state"] == "code_fix_running"
    assert outcome(events=writing, now=at(90))["state"] == "handed_over"
    late = [Row(**dict(vars(offer(ApprovalStatus.EXPIRED, at(34))), gate="start_fix"))]
    expired = [step("start_fix", "EXPIRED", 34)]
    assert outcome(offers=late, events=expired, now=at(40))["state"] == "approval_expired"


def test_a_code_fix_a_person_approved_says_so():
    # The real row: it keeps the account, and has no `decided_by` of its own.
    def gate(approver):
        return RemediationGateApproval(
            gate="start_fix", status=ApprovalStatus.APPROVED, approver_user_id=approver,
            created_at=at(3), decided_at=at(5), expires_at=at(33),
        )

    assert outcome(offers=[gate(uuid4())])["approval"]["decided_by"] == "human"
    # The account was deleted since, so nothing says who it was.
    assert outcome(offers=[gate(None)])["approval"]["decided_by"] is None


def test_a_live_fix_beside_a_code_fix_says_how_the_run_ended():
    yes = [YES, Row(**dict(vars(YES), gate="start_fix", created_at=at(7), decided_at=at(8)))]
    both = [act(verdict="RESOLVED"), step("raise_pr", "PR_CREATED", 9)]
    result = outcome(offers=yes, events=both)
    assert (result["state"], result["pull_request"]) == ("fixed", True)


def test_waiting_declined_and_lapsed_are_told_apart():
    waiting = IncidentStatus.AWAITING_APPROVAL
    pending = [offer(ApprovalStatus.PENDING)]
    assert outcome(incident=waiting, offers=pending)["state"] == "waiting_approval"
    assert outcome(incident=waiting, offers=pending, now=at(40))["state"] == "approval_expired"
    assert outcome(offers=[offer(ApprovalStatus.REJECTED, at(5))])["state"] == "declined"
    assert outcome(offers=[offer(ApprovalStatus.EXPIRED, at(34))])["state"] == "approval_expired"
    # Closed by someone while the offer was still open.
    assert outcome(offers=[offer(ApprovalStatus.EXPIRED, at(9))])["state"] == "withdrawn"


def test_a_run_that_asked_for_nothing_is_not_called_a_fix():
    assert outcome(events=[act(action="escalate")])["state"] == "handed_over"
    assert outcome(events=[act(action="inspect")])["state"] == "no_fix"
    assert outcome()["state"] == "no_fix"


@pytest.mark.parametrize(
    ("events", "stop", "who"),
    [
        (
            [event("incident_resolved", resolution="harness_teardown", cancelled_jobs=["run-1"])],
            None,
            "harness",
        ),
        ([event("incident_resolved", cancelled_jobs=["run-1"])], None, "incident_closed"),
        ([event("alert_resolved"), event("investigation_cancelled")], None, "already_closed"),
        ([event("alert_resolved", mark_resolved=True)], None, "alert_cleared"),
        ([], T0, "person"),
        ([], None, "unknown"),
    ],
)
def test_a_stopped_run_says_who_stopped_it(events, stop, who):
    result = outcome(job(JobStatus.CANCELLED, stop), events=events)
    assert (result["state"], result["stopped_by"]) == ("stopped", who)


@pytest.mark.parametrize(
    ("status", "state"),
    [
        (JobStatus.PENDING, "queued"),
        (JobStatus.RUNNING, "running"),
        (JobStatus.FAILED, "error"),
    ],
)
def test_an_unfinished_or_broken_process_is_reported_as_that(status, state):
    assert outcome(job(status))["state"] == state


def test_a_damaged_payload_is_skipped():
    broken = Row(event_type="act", payload_json="{not json", created_at=at(6))
    assert outcome(offers=[YES], events=[broken])["state"] == "fix_unconfirmed"
