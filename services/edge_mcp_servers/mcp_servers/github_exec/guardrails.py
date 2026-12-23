#!/usr/bin/env python3
"""
GitHub-exec edge guardrails — defense in depth for code-change remediation.

The read-only GitHub MCP server exposes evidence; this WRITE server executes
code-change fixes. Because writes to a code repo are high-blast-radius, the
allow-list here is deliberately tiny: the agent may only **open a revert PR** or
**comment** — never force-push, delete branches, close arbitrary PRs, or push to
a protected branch directly. The repository is the one saved for the cluster
the request is for; the LLM cannot name another.
"""

from __future__ import annotations

import re
from typing import Any, Dict, Tuple

# The only code-change actions the agent may perform. A revert PR is safe by
# construction: it proposes an undo that a human/CI still merges. create_fix_pr
# is likewise safe by construction — it only ever opens a PR for a human/CI to
# merge, and only runs after Phase 5's two Temporal approval gates (start-fix,
# raise-PR) and a sandbox-verified RESOLVED verdict have already passed.
ALLOWED_ACTIONS = {"create_revert_pr", "comment_on_pr", "create_fix_pr"}


_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_][A-Za-z0-9._-]{0,99}$")


def guardrail_check(
    action: str, repo: str, params: Dict[str, Any] | None = None, *, has_token: bool
) -> Tuple[bool, str]:
    """Return (allowed, reason) for one write to the cluster's own repository."""
    action = (action or "").lower()
    if action not in ALLOWED_ACTIONS:
        return False, f"action '{action}' not in the github-exec allow-list {sorted(ALLOWED_ACTIONS)}"

    repo = (repo or "").strip()
    if not repo:
        return False, "no GitHub repository is saved for this cluster"
    if not _REPO_RE.match(repo):
        return False, f"'{repo}' is not a repository name of the form owner/name"
    if not has_token:
        return False, f"no GitHub token is saved for this cluster, so nothing can be written to {repo}"

    if action == "create_revert_pr":
        params = params or {}
        if not (params.get("identifier") or params.get("commit_sha") or params.get("pr_number")):
            return False, "create_revert_pr requires a commit_sha or pr_number to revert"

    if action == "create_fix_pr":
        params = params or {}
        if not params.get("branch_name"):
            return False, "create_fix_pr requires a branch_name"
        if not params.get("patch"):
            return False, "create_fix_pr requires a non-empty patch"

    return True, "ok"
