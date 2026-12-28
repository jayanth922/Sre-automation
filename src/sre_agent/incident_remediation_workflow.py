#!/usr/bin/env python3
"""
IncidentRemediationWorkflow — the deterministic remediation pipeline
(docs/ai/PHASE5_DETERMINISTIC_PIPELINE_PLAN.md, Phase B).

Per the user's explicit requirement: an SRE can't fully rely on AI, so the
*sequencing* of detect → fix → verify → PR is a fixed Temporal state machine,
not an LLM decision. The only AI involvement is the patch itself (proposed
upstream, before this workflow ever starts) and only two things ever require
a human: starting the fix, and raising the PR. Both are hard gates — this
workflow blocks on a signal for each and takes no default-approve path.

Pipeline:
    0. (Phase F, only when the planner didn't supply a patch) generate_patch_activity
       — the pluggable actor runtime (src/sre_agent/actor_runtime.py) writes a
       patch and one check script against a throwaway clone of the incident's
       repo. The same script runs before and after the patch. Failure goes to
       the retry gate; gate 1 never opens without a real diff to show.
    1. emit_gate_event_activity("start_fix", PENDING)
    2. wait_condition on decide_start_fix signal (bounded by approval_timeout_seconds)
       - denied/expired -> terminal, no verification, no PR
    3. CodeFixVerificationWorkflow (EXISTING, unmodified) as a child workflow —
       baseline vs. patched sandbox log diff, same oracle Phase 5A already reuses.
    4. verdict != RESOLVED -> terminal (escalate via timeline event), no PR
    5. emit_gate_event_activity("raise_pr", PENDING)
    6. wait_condition on decide_raise_pr signal
       - denied/expired -> terminal, patch verified but not shipped
    7. raise_pr_activity -> edge_mcp_servers github_exec's create_fix_pr tool
       (Phase C, folded into this pass — mirrors create_revert_pr's pattern)

One workflow instance per incident/bundle (docs/ai/PHASE5_DETERMINISTIC_PIPELINE_PLAN.md's
per-issue-isolated-PR requirement) — the caller is responsible for keying
workflow_id off the incident/bundle, not raw alerts.

This module also owns ``LiveRemediationWorkflow``. Unlike the code-fix state
machine above, it accepts the already-authorized ACT plan and checkpoints one
mutation activity at a time. The two workflows deliberately share a worker,
not a business contract: live infrastructure actions have no patch-generation
or PR gates, while code fixes retain both human gates.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field, replace as _dc_replace
from datetime import timedelta
from typing import Any, Dict, List, Optional

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError

from .sandbox_workflow import CodeFixVerificationInput, CodeFixVerificationWorkflow, VerdictResult

logger = logging.getLogger(__name__)

# Decision value the old single-gate live-execution path in graph_builder.py
# mutates a *copy* of one action_report to, so its own `decision not in
# {"autonomous", "requires_approval"}` skip-logic (act_phase.py::execute_autonomous_live)
# naturally leaves that one action alone — it is now owned end-to-end by this
# workflow's own two gates instead of the old single approval.
DEFERRED_TO_DETERMINISTIC_PIPELINE = "deferred_to_deterministic_pipeline"

DEFAULT_APPROVAL_TIMEOUT_SECONDS = 1800  # matches the existing ~30min approval-expiry convention

ACTIVITY_TIMEOUT = timedelta(minutes=2)
RETRY_POLICY_ATTEMPTS = 3
DEFAULT_RETRY_POLICY = RetryPolicy(maximum_attempts=RETRY_POLICY_ATTEMPTS)
# Writing a fix costs model money, so Temporal never repeats it by itself: a
# lost attempt goes to the "retry_fix" gate like any other failed one.
PATCH_RETRY_POLICY = RetryPolicy(maximum_attempts=1)
PATCH_TIMEOUT = timedelta(minutes=30)
PATCH_HEARTBEAT_SECONDS = 60
LIVE_ACTION_RETRY_POLICY = RetryPolicy(maximum_attempts=RETRY_POLICY_ATTEMPTS)

# Max end-to-end remediation attempts (generate -> verify) before the
# workflow gives up and escalates to on-call for a manual close-out. Each
# retry beyond attempt 1 requires its own human approval (the "retry_fix"
# gate) -- this is an activity-retry-policy-independent business rule, not
# a Temporal transport retry.
RETRY_MAX_ATTEMPTS = 3

# Steps the fix writer may take, sub-agents not counted.
PATCH_MAX_STEPS = 20
# Commits cloned: enough to find and revert a recent one.
_CLONE_DEPTH = "50"
# Where the fix writer leaves its check, and how long one may be.
CHECK_SCRIPT = ".sentinel-check.sh"
_MAX_CHECK_CHARS = 20_000
# The patch reaches the sandbox Job as one environment variable, which Linux
# caps at 128 KiB.
_MAX_PATCH_BYTES = 100_000
# A gate message is cut at 1,500 characters in Slack; this leaves room for it.
_DIFF_EXCERPT_CHARS = 700


# ── Data contracts (JSON-serializable — cross the Temporal wire) ──────────────


@dataclass
class IncidentRemediationInput:
    incident_id: str
    organization_id: str
    cluster_id: str
    action_type: str
    target: str
    runner_image: str
    failure_signature: str
    repo: str = ""
    # Phase F: when patch is empty, generate_patch_activity produces patch +
    # baseline/candidate commands before gate 1 opens (docs/ai/PHASE5_DETERMINISTIC_PIPELINE_PLAN.md
    # Phase F) — the planner only has to identify a code_fix is needed, not
    # author the diff itself.
    patch: str = ""
    baseline_command: List[str] = field(default_factory=list)
    candidate_command: List[str] = field(default_factory=list)
    fix_description: str = ""
    env: Dict[str, str] = field(default_factory=dict)
    approval_timeout_seconds: int = DEFAULT_APPROVAL_TIMEOUT_SECONDS
    # Populated on attempt 2+ of the retry loop with a summary of why prior
    # attempts failed, so generate_patch_activity's actor can try something
    # different instead of repeating the same failing diff.
    retry_context: str = ""


@dataclass
class PrResult:
    status: str  # "PR_CREATED" | "PR_CREATION_FAILED"
    detail: str
    pr_url: Optional[str] = None


@dataclass
class PatchGenerationResult:
    status: str  # "GENERATED" | "FAILED"
    patch: str = ""
    baseline_command: List[str] = field(default_factory=list)
    candidate_command: List[str] = field(default_factory=list)
    detail: str = ""


@dataclass
class RemediationVerdict:
    status: str
    # "DENIED_START_FIX" | "EXPIRED_START_FIX" |
    # "VERIFICATION_REGRESSED" | "VERIFICATION_INCONCLUSIVE" |
    # "DENIED_RAISE_PR" | "EXPIRED_RAISE_PR" | "PR_CREATED" | "PR_CREATION_FAILED" |
    # "CLOSED_NEEDS_MANUAL_REVIEW" | "EXPIRED_CLOSE_INCIDENT" | "ESCALATION_UNACKNOWLEDGED"
    #
    # NOTE: "PATCH_GENERATION_FAILED" alone is no longer terminal on its own —
    # it now also flows into the retry loop like a verification failure would.
    detail: str
    pr_url: Optional[str] = None
    verification_status: Optional[str] = None


@dataclass
class LiveRemediationInput:
    """One ACT plan split into independently checkpointed action requests."""

    incident_id: str
    organization_id: str
    cluster_id: str
    action_requests: List[Dict[str, Any]] = field(default_factory=list)
    activity_timeout_seconds: int = int(ACTIVITY_TIMEOUT.total_seconds())
    heartbeat_timeout_seconds: int = 30
    # Optional safety pacing between writes. Zero in production by default;
    # workflow tests use it to hold a deterministic process-death window after
    # an action's completion has entered history.
    inter_action_delay_seconds: float = 0.0


@dataclass
class LiveRemediationResult:
    status: str  # "COMPLETED" | "SUPPRESSED_ALERT_CLEARED" | "MANUAL_REVIEW_REQUIRED"
    detail: str
    live_results: List[Dict[str, Any]] = field(default_factory=list)


# ── Activities ──────────────────────────────────────────────────────────────


async def _execution_context_for(organization_id: str, cluster_id: str):
    """Independent of sandbox_workflow's identical-shaped helper: activities in
    different workflow modules may run on different workers, so each stays
    self-sufficient rather than importing another module's private function.
    """
    import uuid as _uuid

    from backend import crud, database

    from .execution_context import ExecutionContext

    async with database.AsyncSessionLocal() as db:
        cluster = await crud.get_cluster_by_id(db, _uuid.UUID(cluster_id))
    if cluster is None or str(cluster.org_id) != str(organization_id):
        raise RuntimeError(f"Cluster {cluster_id} not found for organization {organization_id}")
    return ExecutionContext.from_cluster(cluster)


GATE_TITLES = {
    "generate_patch": "Write the fix",
    "start_fix": "Test the fix",
    "raise_pr": "Open the pull request",
    "retry_fix": "Try another fix",
    "close_incident": "Hand over to a person",
}
_GATE_EMOJI = {
    "PENDING": "⏳", "APPROVED": "✅", "DENIED": "🚫", "EXPIRED": "⌛", "ESCALATED": "🆘",
    "PR_CREATED": "✅", "PR_CREATION_FAILED": "🆘", "PR_SUPPRESSED_ALERT_CLEARED": "🚫",
}


def gate_message(gate: str, status: str, detail: str) -> str:
    """What a person reads on the timeline and in Slack. Pure, so it is testable.

    A gate that waits for an answer says how to give one. ``generate_patch`` is
    a step, not a gate: nobody can approve it.
    """
    text = f"{_GATE_EMOJI.get(status, '')} {detail}".strip()
    if status == "PENDING" and gate != "generate_patch":
        name = gate.replace("_", "-")
        text += (
            f"\n\nReply `approve {name}` in the incident's Slack thread to go ahead, or `deny {name}` "
            "to stop here. No reply means no."
        )
    return text


@activity.defn
async def emit_gate_event_activity(
    incident_id: str, workflow_id: str, gate: str, status: str, detail: str
) -> None:
    """Show a gate on the timeline and in the incident's Slack thread.

    The API forwards the events of its own process to Slack. This runs in the
    worker, so it posts the message itself: a request that only reached the
    live bus would expire without the person ever being asked.
    """
    from .incident_timeline import emit_timeline_event
    from .war_room import slack_text
    from .war_room_service import post_to_incident_thread

    title, content = GATE_TITLES.get(gate, gate), gate_message(gate, status, detail)
    in_slack = await post_to_incident_thread(incident_id, slack_text(title, content))
    await emit_timeline_event(
        incident_id,
        event_type="act",
        speaker_role="executor",
        title=title,
        content=content,
        in_slack=in_slack,
        payload={
            "source": "incident_remediation_workflow",
            "gate": gate,
            "status": status,
            "detail": detail,
            "workflow_id": workflow_id,
        },
    )


def _repo_clone_url(repo: str, token: str = "") -> str:
    """`repo` is always `owner/repo` form (as saved on the cluster). Pure so the
    credential-embedding logic is unit-testable without a real clone.
    """
    return f"https://{token}@github.com/{repo}.git" if token else f"https://github.com/{repo}.git"


def check_script_problem(script: str, failure_signature: str) -> str:
    """Why the fix writer's check cannot be trusted as a test, or "".

    The same script judges the code before and after the fix by whether the
    failure text shows up in its output. One that carries the text itself could
    print it without the bug ever happening.
    """
    from .evidence_grounding import contains_text

    if not script.strip():
        return f"it left no check in {CHECK_SCRIPT}, so the fix could not be tested"
    if len(script) > _MAX_CHECK_CHARS:
        return f"its check is over {_MAX_CHECK_CHARS:,} characters"
    if contains_text(script, failure_signature):
        return (
            "its check contains the failure text itself, so it would not prove that the "
            "code produced it"
        )
    return ""


def _diff_excerpt(patch: str) -> str:
    """The start of the change as a code block, whole lines only."""
    if len(patch) <= _DIFF_EXCERPT_CHARS:
        return f"```\n{patch.rstrip()}\n```"
    head = patch[:_DIFF_EXCERPT_CHARS].rsplit("\n", 1)[0]
    return f"```\n{head}\n```\nThis is only the start. The incident page shows more of the change."


def pr_branch(incident_id: str) -> str:
    return f"sentinel-fix/{incident_id[:8]}"


def pr_title_and_body(params: "IncidentRemediationInput") -> "tuple[str, str]":
    """What reviewers read on GitHub. Pure, so it is testable."""
    title = f"Fix {params.target}: {params.failure_signature}"
    if len(title) > 120:
        title = title[:119].rstrip() + "…"
    body = (
        "## What went wrong\n\n"
        f"{params.fix_description or params.target}\n\n"
        f"The service's logs showed: `{params.failure_signature}`\n\n"
        "## How this change was checked\n\n"
        "The same check ran twice in an isolated container. On the code as it was, it "
        "reproduced the failure. With this change applied, it finished without it.\n\n"
        "A person approved the test and approved opening this pull request. Sentinel "
        "does not merge it.\n\n"
        f"Sentinel incident `{params.incident_id}`"
    )
    return title, body


def _writer_env(home: str) -> Dict[str, str]:
    """The whole environment of the fix writer's shell. This process holds the
    model, database and GitHub credentials; none of them belong in it.
    """
    import os

    return {
        "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
        "HOME": home,
        "TMPDIR": home,
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
    }


def _writer_task(params: "IncidentRemediationInput") -> str:
    """The instructions the fix writer works from. Pure, so it is testable."""
    retry_note = (
        f"\nEarlier attempts at this incident failed:\n{params.retry_context}\n"
        "Do something different from what is described above.\n"
    ) if params.retry_context else ""
    return (
        "You are fixing a production incident in this repository. Your shell starts at "
        "its root.\n"
        f"Failure text seen in the logs: {params.failure_signature}\n"
        f"Target: {params.target}\n"
        "Root cause and desired fix, from the on-call remediation plan: "
        f"{params.fix_description or '(no description provided)'}\n"
        f"{retry_note}\n"
        "1. Make the smallest source change that fixes this. Do not commit or push.\n"
        f"2. Save one check as {CHECK_SCRIPT} in the repository root: a POSIX sh script "
        "that runs the real code the way production does when it fails. It is run twice "
        "in a separate container, from the repository root with the project's dependencies "
        "installed: once on the original code and once with your change.\n"
        "   - On the original code the failure text above must appear in the output "
        "because the code itself produces it, for example in its traceback.\n"
        "   - With your change the script must exit 0 and that text must not appear.\n"
        "   - Do not write the failure text in the script or in anything it prints, and "
        "do not just search the source.\n"
        "   - No network and no other service is reachable there. Replace calls to them "
        "with stand-ins inside the script.\n"
        "   - It must not need a file that your change adds.\n"
        "Your own shell may lack the project's dependencies, so the check may not run "
        "here. Read the code to be sure of it instead.\n"
        "Leave no other files behind. Report done once both are in place. You have at "
        f"most {PATCH_MAX_STEPS} steps."
    )


async def _run_git(
    args: List[str], cwd: str, redact: str = "", env: Optional[Dict[str, str]] = None
) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git", *args, cwd=cwd, env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        err = stderr.decode(errors="replace")[:2000]
        if redact:
            err = err.replace(redact, "***")
        command = " ".join(args)
        raise RuntimeError(
            f"git {command.replace(redact, '***') if redact else command} failed: {err}"
        )
    return stdout.decode(errors="replace")


@activity.defn
async def generate_patch_activity(params: IncidentRemediationInput) -> PatchGenerationResult:
    """Write the missing patch before gate 1, with the actor runtime
    (src/sre_agent/actor_runtime.py) in a throwaway clone of the incident's repo.

    The runner image and failure signature come from the caller. Only the patch
    and its check script come from the agent, and the script is refused when it
    could not prove anything (``check_script_problem``).
    """
    from pathlib import Path
    import shutil
    import tempfile
    import uuid as _uuid

    from .actor_runtime import get_agent_runtime
    from .cluster_context import cluster_llm
    from .incident_timeline import emit_trace_step_event, truncate_for_timeline

    workflow_id = activity.info().workflow_id

    async def _finish(result: PatchGenerationResult) -> PatchGenerationResult:
        await emit_trace_step_event(
            params.incident_id,
            workflow_id,
            source="generate_patch_activity",
            step="generate_patch",
            status="SUCCEEDED" if result.status == "GENERATED" else "FAILED",
            detail=result.detail,
            diff=truncate_for_timeline(result.patch) if result.patch else "",
        )
        return result

    if not params.repo:
        return await _finish(
            PatchGenerationResult("FAILED", detail="No GitHub repository is saved for this cluster, so no patch can be made. Save one in the cluster's settings.")
        )

    from .write_target import changed_write_target, missing_write_credentials

    # Before any model call: a fix with nowhere to go could not be raised.
    context = await _execution_context_for(params.organization_id, params.cluster_id)
    missing = missing_write_credentials("code_fix", context)
    if missing:
        return await _finish(PatchGenerationResult("FAILED", detail=f"target_not_saved: {missing}"))
    changed = changed_write_target(params.repo, "code_fix", context)
    if changed:
        return await _finish(PatchGenerationResult("FAILED", detail=f"target_changed: {changed}"))

    token = context.credentials["github_token"]
    repo_url = _repo_clone_url(params.repo, token)

    workspace = tempfile.mkdtemp(prefix=f"sentinel-patchgen-{_uuid.uuid4().hex[:8]}-")
    clone_dir = str(Path(workspace) / "repo")
    writer_env = _writer_env(str(Path(workspace) / "home"))
    Path(writer_env["HOME"]).mkdir()
    stop_heartbeats = asyncio.Event()

    async def _heartbeat_until_done() -> None:
        while not stop_heartbeats.is_set():
            activity.heartbeat("writing the fix")
            try:
                await asyncio.wait_for(
                    stop_heartbeats.wait(), timeout=PATCH_HEARTBEAT_SECONDS / 4
                )
            except asyncio.TimeoutError:
                pass

    heartbeats = asyncio.create_task(_heartbeat_until_done())
    try:
        await emit_trace_step_event(
            params.incident_id, workflow_id, source="generate_patch_activity",
            step="clone_repo", status="STARTED", detail=f"Cloning {params.repo}",
        )
        await _run_git(
            ["clone", "--depth", _CLONE_DEPTH, repo_url, clone_dir], cwd=workspace, redact=token
        )
        # The clone's settings hold the token in its address.
        await _run_git(["remote", "remove", "origin"], cwd=clone_dir)
        base = (await _run_git(["rev-parse", "HEAD"], cwd=clone_dir)).strip()

        await emit_trace_step_event(
            params.incident_id, workflow_id, source="generate_patch_activity",
            step="run_actor", status="STARTED", detail=f"Target: {params.target}",
        )
        runtime = get_agent_runtime(
            workdir=clone_dir,
            max_steps=PATCH_MAX_STEPS,
            env=writer_env,
            metadata={"incident_id": params.incident_id},
        )
        with cluster_llm(context):
            result = await asyncio.to_thread(runtime.run, _writer_task(params))

        if result.status not in ("SOLVED", "DONE"):
            return await _finish(PatchGenerationResult(
                "FAILED",
                detail=f"The fix writer stopped without a fix ({result.status}): "
                f"{result.detail or result.output[:500]}",
            ))

        check_file = Path(clone_dir) / CHECK_SCRIPT
        script = ""
        if check_file.is_file() and not check_file.is_symlink():
            script = check_file.read_text(errors="replace")
        problem = check_script_problem(script, params.failure_signature)
        if problem:
            return await _finish(
                PatchGenerationResult("FAILED", detail=f"The fix writer was refused: {problem}")
            )
        check_file.unlink()

        # Everything the writer left, new files and its own commits included. It
        # could have changed the clone's git settings, so git gets its
        # environment, not ours, and runs none of the helpers they can name.
        await _run_git(["add", "-A"], cwd=clone_dir, env=writer_env)
        patch = await _run_git(
            ["diff", "--cached", "--binary", "--no-ext-diff", "--no-textconv", base],
            cwd=clone_dir, env=writer_env,
        )
        if not patch.strip():
            return await _finish(PatchGenerationResult(
                "FAILED", detail="The fix writer finished without changing any file."
            ))
        if len(patch.encode()) > _MAX_PATCH_BYTES:
            return await _finish(PatchGenerationResult(
                "FAILED",
                detail=f"The change is over {_MAX_PATCH_BYTES:,} bytes, too large to test.",
            ))

        check = ["sh", "-c", script]
        return await _finish(PatchGenerationResult(
            "GENERATED",
            patch=patch,
            baseline_command=check,
            candidate_command=check,
            detail="The fix is written, with a check that will run on the code before and after it.",
        ))
    except Exception as exc:
        logger.error(f"generate_patch_activity failed: {exc}")
        return await _finish(PatchGenerationResult("FAILED", detail=str(exc)))
    finally:
        stop_heartbeats.set()
        await asyncio.gather(heartbeats, return_exceptions=True)
        shutil.rmtree(workspace, ignore_errors=True)


@activity.defn
async def raise_pr_activity(params: IncidentRemediationInput) -> PrResult:
    """Phase C, folded into Phase B: mirrors create_revert_pr's pattern
    (services/edge_mcp_servers/mcp_servers/github_exec/server.py) but for an arbitrary
    AI-generated, sandbox-verified patch instead of a revert.
    """
    from .executor import _structured_payload, build_github_exec_tool_caller
    from .mutation_gateway import MutationRejected, _incident_mutation_guard
    from .write_target import changed_write_target, missing_write_credentials

    try:
        ctx = await _execution_context_for(params.organization_id, params.cluster_id)
        missing = missing_write_credentials("code_fix", ctx)
        if missing:
            return PrResult("PR_CREATION_FAILED", f"target_not_saved: {missing}")
        changed = changed_write_target(params.repo, "code_fix", ctx)
        if changed:
            return PrResult("PR_CREATION_FAILED", f"target_changed: {changed}")
        github_caller = await build_github_exec_tool_caller(ctx)
    except Exception as exc:
        return PrResult("PR_CREATION_FAILED", f"Could not build github-exec tool caller: {exc}")

    title, body = pr_title_and_body(params)
    try:
        # A PR is a repository write just as a kubectl action is a cluster
        # write. Use the same incident-row ordering boundary so an external
        # alert clear that commits first suppresses it, including the narrow
        # race after gate 2 approval but before the GitHub call starts.
        async with _incident_mutation_guard(params.incident_id, ctx):
            raw = await github_caller(
                "create_fix_pr",
                {
                    "branch_name": pr_branch(params.incident_id),
                    "patch": params.patch,
                    "title": title,
                    "body": body,
                    "dry_run": False,
                },
            )
    except MutationRejected as exc:
        if exc.code == "incident_resolved":
            return PrResult(
                "PR_SUPPRESSED_ALERT_CLEARED",
                "The source alert cleared before the repository write began; "
                "no pull request was created.",
            )
        return PrResult("PR_CREATION_FAILED", str(exc))
    except Exception as exc:
        return PrResult("PR_CREATION_FAILED", f"create_fix_pr call raised: {exc}")

    payload = _structured_payload(raw) or {}
    status = str(payload.get("status", "")).upper()
    if status == "CREATED" and payload.get("pr_url"):
        url = str(payload["pr_url"])
        return PrResult(
            "PR_CREATED",
            f"The pull request is open: {url}. Review and merge it yourself; Sentinel does not.",
            pr_url=url,
        )
    detail = (
        payload.get("note")
        or payload.get("detail")
        or payload.get("error")
        or payload.get("reason")
        or f"create_fix_pr returned status={status or 'UNKNOWN'}"
    )
    return PrResult("PR_CREATION_FAILED", str(detail))


@activity.defn
async def open_gate_activity(
    incident_id: str,
    organization_id: str,
    cluster_id: str,
    workflow_id: str,
    gate: str,
    timeout_seconds: int,
) -> None:
    """Create the durable RemediationGateApproval row a gate's PENDING state
    needs — emit_gate_event_activity only writes a timeline event, which the
    apps/dashboard/API has nothing to CAS-decide against.
    """
    from .approval_flow import create_or_reuse_pending_gate_approval

    await create_or_reuse_pending_gate_approval(
        incident_id=incident_id,
        organization_id=organization_id,
        cluster_id=cluster_id,
        workflow_id=workflow_id,
        gate=gate,
        ttl_seconds=timeout_seconds,
    )


@activity.defn
async def expire_gate_approval_activity(workflow_id: str, gate: str) -> None:
    """Reflect a workflow-driven wait_condition timeout into the DB row —
    nothing else observes that timeout.
    """
    from .approval_flow import expire_gate_approval

    await expire_gate_approval(workflow_id=workflow_id, gate=gate)


@activity.defn
async def mark_incident_needs_manual_review_activity(incident_id: str) -> None:
    """Automated remediation exhausted (retries used up or a retry was
    declined) and on-call acknowledged the close-incident gate: flag the
    incident so it stops looking like something the pipeline is still
    working. `REMEDIATION_FAILED` already exists in IncidentStatus for
    exactly this state — on-call later clears it via the manual
    mark-resolved endpoint once they've verified the fix themselves.
    """
    import uuid as _uuid

    from backend import database, models

    async with database.AsyncSessionLocal() as db:
        incident = await db.get(models.Incident, _uuid.UUID(incident_id))
        if incident is not None:
            incident.status = models.IncidentStatus.REMEDIATION_FAILED
            await db.commit()


@activity.defn
async def execute_live_action_activity(
    params: LiveRemediationInput,
    request: Dict[str, Any],
) -> Dict[str, Any]:
    """Execute one live ACT action in a worker-owned activity.

    Each activity completion becomes a Temporal history event before the next
    action is scheduled. If the API or worker process dies later, replay starts
    at the first incomplete action. The shared ACT executor still performs the
    fresh policy, tenant, incident-row, and idempotency checks.
    """
    from .act_phase import execute_live_action_request
    from .executor import (
        EXECUTOR_TOOL_MAP,
        GITHUB_EXEC_TOOL_MAP,
        NOTIFY_ONLY_ACTIONS,
        build_executor_tool_caller,
        build_github_exec_tool_caller,
    )
    from .multi_agent_langgraph import close_mcp_client
    from .mutation_gateway import MutationPreDispatchError, MutationRetryUnsafe
    from temporalio.exceptions import ApplicationError

    caller = None
    github_caller = None
    stop_heartbeats = asyncio.Event()
    action = dict(request.get("action") or {})
    action_type = str(action.get("action_type") or "").lower()

    async def _heartbeat_until_done() -> None:
        interval = max(0.2, min(10.0, params.heartbeat_timeout_seconds / 3))
        while not stop_heartbeats.is_set():
            activity.heartbeat(f"executing action {request.get('action_index', 0)}")
            try:
                await asyncio.wait_for(stop_heartbeats.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    heartbeat_task = asyncio.create_task(_heartbeat_until_done())
    try:
        try:
            context = await _execution_context_for(
                params.organization_id, params.cluster_id
            )
            if action_type in EXECUTOR_TOOL_MAP:
                caller = await build_executor_tool_caller(context)
            elif action_type in GITHUB_EXEC_TOOL_MAP:
                github_caller = await build_github_exec_tool_caller(context)
            elif action_type not in NOTIFY_ONLY_ACTIONS:
                return {
                    "action_type": action_type,
                    "target": str(action.get("target") or ""),
                    "status": "REFUSED",
                    "command": "",
                    "detail": f"unsupported_action: No live tool maps to '{action_type}'",
                    "rejection_code": "unsupported_action",
                }
        except Exception as exc:
            # No gateway call, idempotency claim, or external dispatch occurred.
            raise ApplicationError(
                "Live action setup failed before dispatch",
                type="LiveActionPreDispatchError",
            ) from exc

        try:
            return await execute_live_action_request(
                request,
                caller,
                github_caller=github_caller,
                context=context,
            )
        except MutationPreDispatchError as exc:
            raise ApplicationError(
                str(exc), type="LiveActionPreDispatchError"
            ) from exc
        except MutationRetryUnsafe as exc:
            logger.exception("Live remediation outcome requires manual review: %s", exc)
            return {
                "action_type": action_type,
                "target": str(action.get("target") or ""),
                "status": "ERROR",
                "command": "",
                "detail": str(exc),
                "failure_class": "outcome_unknown",
                "manual_review_required": True,
            }
        except Exception as exc:
            # Once execute_live_action_request is entered, notify-only delivery
            # or mutation dispatch may have happened. Never replay it blindly.
            logger.exception("Live remediation outcome is unknown: %s", exc)
            return {
                "action_type": action_type,
                "target": str(action.get("target") or ""),
                "status": "ERROR",
                "command": "",
                "detail": f"Live remediation outcome is unknown: {exc}",
                "failure_class": "outcome_unknown",
                "manual_review_required": True,
            }
    finally:
        stop_heartbeats.set()
        await asyncio.gather(heartbeat_task, return_exceptions=True)
        for tool_caller in (caller, github_caller):
            client = getattr(tool_caller, "mcp_client", None)
            if client is None:
                continue
            try:
                await close_mcp_client(client)
            except Exception:
                # Teardown happens after the activity has its business result;
                # surfacing it would make Temporal replay a successful write.
                logger.warning("Failed to close live-action MCP client", exc_info=True)


ACTIVITIES = [
    emit_gate_event_activity,
    generate_patch_activity,
    raise_pr_activity,
    open_gate_activity,
    expire_gate_approval_activity,
    mark_incident_needs_manual_review_activity,
    execute_live_action_activity,
]


# ── Workflow ───────────────────────────────────────────────────────────────


@workflow.defn
class LiveRemediationWorkflow:
    """Durably execute an ACT plan with one checkpointed activity per action."""

    def __init__(self) -> None:
        self._phase = "PENDING"

    @workflow.query
    def phase(self) -> str:
        return self._phase

    @workflow.run
    async def run(self, params: LiveRemediationInput) -> LiveRemediationResult:
        results: List[Dict[str, Any]] = []
        for position, request in enumerate(params.action_requests):
            action_index = int(request.get("action_index", len(results)))
            self._phase = f"EXECUTING_ACTION_{action_index}"
            try:
                result: Dict[str, Any] = await workflow.execute_activity(
                    execute_live_action_activity,
                    args=[params, request],
                    start_to_close_timeout=timedelta(
                        seconds=max(1, params.activity_timeout_seconds)
                    ),
                    heartbeat_timeout=timedelta(
                        seconds=max(1, params.heartbeat_timeout_seconds)
                    ),
                    retry_policy=LIVE_ACTION_RETRY_POLICY,
                )
            except ActivityError:
                result = {
                    "action_type": str(
                        (request.get("action") or {}).get("action_type") or ""
                    ).lower(),
                    "target": str(
                        (request.get("action") or {}).get("target") or ""
                    ),
                    "status": "ERROR",
                    "command": "",
                    "detail": (
                        "Live action did not complete after bounded pre-dispatch "
                        "retries; manual review is required."
                    ),
                    "failure_class": "pre_dispatch_retries_exhausted",
                    "manual_review_required": True,
                }
            results.append(result)
            if result.get("rejection_code") == "incident_resolved":
                self._phase = "SUPPRESSED_ALERT_CLEARED"
                return LiveRemediationResult(
                    status="SUPPRESSED_ALERT_CLEARED",
                    detail=(
                        "The source alert cleared; no later remediation action "
                        "was scheduled."
                    ),
                    live_results=results,
                )
            if result.get("manual_review_required") or result.get("status") == "ERROR":
                self._phase = "MANUAL_REVIEW_REQUIRED"
                detail = (
                    "A live action outcome could not be established safely; "
                    "no later remediation action was scheduled."
                )
                if result.get("failure_class") in ("state_drift", "rollout_state_unavailable"):
                    # Here the outcome is known — nothing was written — but the
                    # deployment is not where the approved plan assumed it was.
                    detail = (
                        "A rollback found the deployment in a state other than "
                        "the one it was approved against, so nothing was "
                        "written; no later remediation action was scheduled."
                    )
                elif result.get("failure_class") == "target_in_use":
                    detail = (
                        "Another open incident had just changed the same "
                        "workload, so nothing was written; no later remediation "
                        "action was scheduled."
                    )
                return LiveRemediationResult(
                    status="MANUAL_REVIEW_REQUIRED",
                    detail=detail,
                    live_results=results,
                )
            if position < len(params.action_requests) - 1:
                self._phase = f"CHECKPOINTED_ACTION_{action_index}"
                if params.inter_action_delay_seconds > 0:
                    await workflow.sleep(
                        timedelta(seconds=params.inter_action_delay_seconds)
                    )

        self._phase = "COMPLETED"
        return LiveRemediationResult(
            status="COMPLETED",
            detail=f"Completed {len(results)} live action(s).",
            live_results=results,
        )


@workflow.defn
class IncidentRemediationWorkflow:
    def __init__(self) -> None:
        self._start_fix_decision: Optional[bool] = None
        self._start_fix_actor: Optional[str] = None
        self._raise_pr_decision: Optional[bool] = None
        self._raise_pr_actor: Optional[str] = None
        self._retry_decision: Optional[bool] = None
        self._retry_actor: Optional[str] = None
        self._close_decision: Optional[bool] = None
        self._close_actor: Optional[str] = None
        self._attempt_history: List[str] = []
        self._phase = "AWAITING_START_FIX"

    @workflow.signal
    def decide_start_fix(self, approved: bool, actor: str = "") -> None:
        if self._start_fix_decision is None:
            self._start_fix_decision = bool(approved)
            self._start_fix_actor = actor or "unknown"

    @workflow.signal
    def decide_raise_pr(self, approved: bool, actor: str = "") -> None:
        if self._raise_pr_decision is None:
            self._raise_pr_decision = bool(approved)
            self._raise_pr_actor = actor or "unknown"

    @workflow.signal
    def decide_retry_fix(self, approved: bool, actor: str = "") -> None:
        if self._retry_decision is None:
            self._retry_decision = bool(approved)
            self._retry_actor = actor or "unknown"

    @workflow.signal
    def decide_close_incident(self, approved: bool, actor: str = "") -> None:
        if self._close_decision is None:
            self._close_decision = bool(approved)
            self._close_actor = actor or "unknown"

    @workflow.query
    def phase(self) -> str:
        return self._phase

    async def _emit(self, incident_id: str, workflow_id: str, gate: str, status: str, detail: str) -> None:
        await workflow.execute_activity(
            emit_gate_event_activity,
            args=[incident_id, workflow_id, gate, status, detail],
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=DEFAULT_RETRY_POLICY,
        )

    async def _open_gate(
        self, params: IncidentRemediationInput, workflow_id: str, gate: str
    ) -> None:
        await workflow.execute_activity(
            open_gate_activity,
            args=[
                params.incident_id,
                params.organization_id,
                params.cluster_id,
                workflow_id,
                gate,
                params.approval_timeout_seconds,
            ],
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=DEFAULT_RETRY_POLICY,
        )

    async def _expire_gate(self, workflow_id: str, gate: str) -> None:
        await workflow.execute_activity(
            expire_gate_approval_activity,
            args=[workflow_id, gate],
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=DEFAULT_RETRY_POLICY,
        )

    async def _maybe_retry(
        self, params: IncidentRemediationInput, workflow_id: str, attempt: int, timeout: timedelta
    ) -> bool:
        """After a failed attempt, ask a fresh 'retry_fix' gate whether to try
        again. Returns False (caller should escalate to close-out) when
        attempts are exhausted, or the gate is denied/expires; True when a
        human approved another attempt. Every retry gets its own gate —
        approving attempt 2 does not pre-approve attempt 3.
        """
        if attempt >= RETRY_MAX_ATTEMPTS:
            return False

        self._retry_decision = None
        self._retry_actor = None
        self._phase = f"AWAITING_RETRY_{attempt}"
        await self._open_gate(params, workflow_id, "retry_fix")
        await self._emit(
            params.incident_id, workflow_id, "retry_fix", "PENDING",
            f"Attempt {attempt} of {RETRY_MAX_ATTEMPTS} did not work. If you approve, "
            "Sentinel writes a different fix and tests it.",
        )
        try:
            await workflow.wait_condition(lambda: self._retry_decision is not None, timeout=timeout)
        except asyncio.TimeoutError:
            await self._expire_gate(workflow_id, "retry_fix")
            await self._emit(
                params.incident_id, workflow_id, "retry_fix", "EXPIRED",
                "Nobody answered in time, so no other fix will be tried.",
            )
            return False

        if not self._retry_decision:
            await self._emit(
                params.incident_id, workflow_id, "retry_fix", "DENIED",
                f"Denied by {self._retry_actor}.",
            )
            return False

        await self._emit(
            params.incident_id, workflow_id, "retry_fix", "APPROVED",
            f"Approved by {self._retry_actor}.",
        )
        return True

    async def _close_out(
        self, params: IncidentRemediationInput, workflow_id: str, timeout: timedelta
    ) -> RemediationVerdict:
        """Automated remediation is exhausted (retries used up, or a retry was
        declined/expired): give on-call full context on what was tried and
        why it failed, and require an explicit acknowledgement (its own gate,
        Slack-notified like every other gate) before marking the incident as
        needing manual review. Never mutates Incident.status on its own —
        only a human's APPROVED decision does that, via
        mark_incident_needs_manual_review_activity.
        """
        self._phase = "AWAITING_CLOSE_INCIDENT"
        context = "\n".join(self._attempt_history) or "No attempt details were recorded."
        summary = (
            f"Sentinel could not fix this. What it tried:\n\n{context[:900]}\n\n"
            "If you approve, the incident is marked as needing a person."
        )
        await self._open_gate(params, workflow_id, "close_incident")
        await self._emit(params.incident_id, workflow_id, "close_incident", "PENDING", summary)

        try:
            await workflow.wait_condition(lambda: self._close_decision is not None, timeout=timeout)
        except asyncio.TimeoutError:
            self._phase = "EXPIRED_CLOSE_INCIDENT"
            await self._expire_gate(workflow_id, "close_incident")
            await self._emit(
                params.incident_id, workflow_id, "close_incident", "EXPIRED",
                "Nobody answered in time, so the incident stays as it is.",
            )
            return RemediationVerdict("EXPIRED_CLOSE_INCIDENT", context)

        if not self._close_decision:
            await self._emit(
                params.incident_id, workflow_id, "close_incident", "DENIED",
                f"Denied by {self._close_actor}.",
            )
            return RemediationVerdict("ESCALATION_UNACKNOWLEDGED", context)

        self._phase = "CLOSED_NEEDS_MANUAL_REVIEW"
        await workflow.execute_activity(
            mark_incident_needs_manual_review_activity,
            params.incident_id,
            start_to_close_timeout=ACTIVITY_TIMEOUT,
            retry_policy=DEFAULT_RETRY_POLICY,
        )
        await self._emit(
            params.incident_id, workflow_id, "close_incident", "APPROVED",
            f"Approved by {self._close_actor}. The incident is marked as needing a person.",
        )
        return RemediationVerdict("CLOSED_NEEDS_MANUAL_REVIEW", context)

    @workflow.run
    async def run(self, params: IncidentRemediationInput) -> RemediationVerdict:
        workflow_id = workflow.info().workflow_id
        timeout = timedelta(seconds=params.approval_timeout_seconds)

        attempt = 1
        while True:
            current_params = params

            # ── Phase F: generate the patch upstream of gate 1. Attempt 1 may
            # reuse a caller-supplied patch (used for deterministic testing,
            # e.g. e2e drivers that hand-set baseline/candidate commands);
            # every retry (attempt 2+) always regenerates from scratch, fed
            # the accumulated history of why prior attempts failed, so the
            # actor has a real chance to try something different rather than
            # resubmitting the same failing diff. No gate is open yet — a
            # failed/refused generation never reaches a human directly, it
            # flows into the same retry decision as a verification failure.
            if attempt > 1 or not params.patch:
                self._phase = "GENERATING_PATCH"
                await self._emit(
                    params.incident_id, workflow_id, "generate_patch", "PENDING",
                    f"Attempt {attempt} of {RETRY_MAX_ATTEMPTS}: writing a fix in a copy of "
                    "the repository. You will be asked before it is tested.",
                )
                gen_params = (
                    _dc_replace(params, retry_context="\n\n".join(self._attempt_history))
                    if self._attempt_history else params
                )
                try:
                    generation: PatchGenerationResult = await workflow.execute_activity(
                        generate_patch_activity,
                        gen_params,
                        start_to_close_timeout=PATCH_TIMEOUT,
                        heartbeat_timeout=timedelta(seconds=PATCH_HEARTBEAT_SECONDS),
                        retry_policy=PATCH_RETRY_POLICY,
                    )
                except ActivityError:
                    generation = PatchGenerationResult(
                        "FAILED", detail="Writing the fix was interrupted before it finished."
                    )
                if generation.status != "GENERATED":
                    self._attempt_history.append(
                        f"Attempt {attempt}: no usable fix was written. {generation.detail}"
                    )
                    await self._emit(
                        params.incident_id, workflow_id, "generate_patch", "ESCALATED",
                        f"Attempt {attempt} of {RETRY_MAX_ATTEMPTS}: no usable fix was "
                        f"written. {generation.detail}",
                    )
                    if await self._maybe_retry(params, workflow_id, attempt, timeout):
                        attempt += 1
                        continue
                    return await self._close_out(params, workflow_id, timeout)
                current_params = _dc_replace(
                    params,
                    patch=generation.patch,
                    baseline_command=generation.baseline_command,
                    candidate_command=generation.candidate_command,
                )
                await self._emit(
                    params.incident_id, workflow_id, "generate_patch", "APPROVED",
                    generation.detail,
                )

            # ── Gate 1: approve starting the fix in Temporal (attempt 1 only —
            # retries are re-authorized via the "retry_fix" gate instead, so
            # they proceed straight to verification once approved) ─────────
            if attempt == 1:
                self._phase = "AWAITING_START_FIX"
                await self._open_gate(current_params, workflow_id, "start_fix")
                await self._emit(
                    current_params.incident_id, workflow_id, "start_fix", "PENDING",
                    "The fix is ready to test. If you approve, the same check runs in an "
                    "isolated container on the code before and after this change. Nothing "
                    f"reaches the live service.\n\n{_diff_excerpt(current_params.patch)}",
                )
                try:
                    await workflow.wait_condition(
                        lambda: self._start_fix_decision is not None, timeout=timeout
                    )
                except asyncio.TimeoutError:
                    self._phase = "EXPIRED_START_FIX"
                    await self._expire_gate(workflow_id, "start_fix")
                    await self._emit(
                        current_params.incident_id, workflow_id, "start_fix", "EXPIRED",
                        "Nobody answered in time, so the fix was not tested.",
                    )
                    return RemediationVerdict(
                        "EXPIRED_START_FIX", "Gate 1 (start fix) expired without a decision."
                    )

                if not self._start_fix_decision:
                    self._phase = "DENIED_START_FIX"
                    await self._emit(
                        current_params.incident_id, workflow_id, "start_fix", "DENIED",
                        f"Denied by {self._start_fix_actor}.",
                    )
                    return RemediationVerdict(
                        "DENIED_START_FIX", f"Gate 1 (start fix) was denied by {self._start_fix_actor}."
                    )

                self._phase = "VERIFYING"
                await self._emit(
                    current_params.incident_id, workflow_id, "start_fix", "APPROVED",
                    f"Approved by {self._start_fix_actor}. The test is running.",
                )
            else:
                self._phase = "VERIFYING"
                await self._emit(
                    current_params.incident_id, workflow_id, "retry_fix", "APPROVED",
                    f"Attempt {attempt} of {RETRY_MAX_ATTEMPTS}: the test of the new fix is "
                    "running.",
                )

            # ── Sandbox verification: EXISTING CodeFixVerificationWorkflow, unmodified,
            # now run as a child BEFORE any live/PR action (Phase 5A reordering) ──
            verification_input = CodeFixVerificationInput(
                incident_id=current_params.incident_id,
                organization_id=current_params.organization_id,
                cluster_id=current_params.cluster_id,
                runner_image=current_params.runner_image,
                baseline_command=list(current_params.baseline_command),
                candidate_command=list(current_params.candidate_command),
                patch=current_params.patch,
                failure_signature=current_params.failure_signature,
                env=dict(current_params.env),
            )
            verdict: VerdictResult = await workflow.execute_child_workflow(
                CodeFixVerificationWorkflow.run,
                verification_input,
                id=f"{workflow_id}-verify-{attempt}",
            )

            if verdict.status == "RESOLVED":
                params = current_params  # carry the winning patch forward to gate 2 / the PR
                break

            self._attempt_history.append(
                f"Attempt {attempt}: the fix did not pass its test. {verdict.detail}"
            )
            await self._emit(
                current_params.incident_id, workflow_id, "start_fix", "ESCALATED",
                f"Attempt {attempt} of {RETRY_MAX_ATTEMPTS}: the fix did not pass its test. "
                f"{verdict.detail}",
            )
            if await self._maybe_retry(current_params, workflow_id, attempt, timeout):
                attempt += 1
                continue
            return await self._close_out(current_params, workflow_id, timeout)

        # ── Gate 2: approve raising the PR (verdict is RESOLVED here) ──────
        self._phase = "AWAITING_RAISE_PR"
        await self._open_gate(params, workflow_id, "raise_pr")
        await self._emit(
            params.incident_id, workflow_id, "raise_pr", "PENDING",
            "The fix passed: the check reproduced the failure before the change and not "
            f"after it. If you approve, Sentinel pushes the branch `{pr_branch(params.incident_id)}` "
            f"to {params.repo or 'the saved repository'} and opens a pull request. It does not "
            "merge it.",
        )
        try:
            await workflow.wait_condition(lambda: self._raise_pr_decision is not None, timeout=timeout)
        except asyncio.TimeoutError:
            self._phase = "EXPIRED_RAISE_PR"
            await self._expire_gate(workflow_id, "raise_pr")
            await self._emit(
                params.incident_id, workflow_id, "raise_pr", "EXPIRED",
                "Nobody answered in time, so no pull request was opened.",
            )
            return RemediationVerdict(
                "EXPIRED_RAISE_PR", "Gate 2 (raise PR) expired without a decision.",
                verification_status="RESOLVED",
            )

        if not self._raise_pr_decision:
            self._phase = "DENIED_RAISE_PR"
            await self._emit(
                params.incident_id, workflow_id, "raise_pr", "DENIED",
                f"Denied by {self._raise_pr_actor}. No pull request was opened.",
            )
            return RemediationVerdict(
                "DENIED_RAISE_PR", f"Gate 2 (raise PR) was denied by {self._raise_pr_actor}.",
                verification_status="RESOLVED",
            )

        self._phase = "RAISING_PR"
        pr_result: PrResult = await workflow.execute_activity(
            raise_pr_activity,
            params,
            start_to_close_timeout=timedelta(minutes=3),
            retry_policy=DEFAULT_RETRY_POLICY,
        )
        self._phase = pr_result.status
        await self._emit(
            params.incident_id, workflow_id, "raise_pr", pr_result.status, pr_result.detail
        )
        return RemediationVerdict(
            pr_result.status, pr_result.detail, pr_url=pr_result.pr_url, verification_status="RESOLVED"
        )
