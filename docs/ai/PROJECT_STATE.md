# Project state

## Project objective
Sentinel: an SRE agent built to production quality — one a senior SRE would
let act on a live cluster. Truthful, tenant-isolated, reproducible, cheap.
Deterministic policy and durable state, not model prose, control writes,
approvals, status transitions and operator-facing claims.

## Current milestone
**Production-quality roadmap** (DECISIONS.md, 2026-10-19): steps 1 safe
actions, 2 spend rails, 3 $0 dry run, 4 Act 1 rehearsal (4–8 recovered),
5 burn-rate paging and 6 CI-built images are done. Open: 7 judge
calibration, replay evals gating CI.
Rule: batch fixes, verify offline, then spend.

## Current architecture and invariants
- `mutation_gateway.authorize_and_execute()` is the sole tenant, policy,
  idempotency and audit boundary; `policy_gate.decide` verdicts are final.
- Recovery is the scenario's Prometheus probe, never incident status.
- **Runbooks are the only fixes** (`RUNBOOK_ONLY_REMEDIATION`), else `runbook_gap`.
- **Every write is bound** in the approval hash (`rollback_binding.py`,
  `write_preconditions.py`): rollback to two template hashes, template
  writes to the live template, scale to replicas, pod recreation to its UID.
  Unbound → BLOCKED; drift → `state_drift`. `executor.write_target` alone
  picks the deployment: the one the plan names.
- **Spend rails** (`spend_guard.py`): reserve the worst case against Redis
  ledgers ($3 incident, $20 day); Redis down → refuse. Kill switch:
  `uv run python -m sre_agent.spend_guard halt --reason R|resume|status`.
- **Models/prices** (`model_catalog.py`, `model_prices.py`): retired id →
  successor; cost is usage as billed.
- Both approval surfaces resume through `resume_remediation_config` and
  `record_resumed_run`. Manifests record prices and image digests.
- `infra/observability/` is generated from `self_slis.py` (`--check` in CI).
- **Releases** (`docs/operations/releases.md`): only CI-built images by
  attested digest (`deploy_release.sh`); boot restarts the recorded release.
- New artifact fields need a round-trip test.

## Completed or verified work
- PR #62 (the whole stack) merged: master `275d281`, CI green, 10 images
  pinned. Jira removed (migration `d0e1f2a3b4c5`); Slack only.
- PRs #63 (Remove-cluster, removal-500 fix) and #64 (the 19-page audit,
  `docs/ai/FRONTEND_AUDIT.md`, and its fixes) merged: master `68d4b4d`.
- Branch `frontend-audit-batch2` (worktree `safe-rollback`, verified
  offline): Connections rows for Kubernetes writes and the LLM key (via
  executor SSARs and a free `/v1/models` call), failure reasons, the
  change-password form, and invitation list/revoke. Not yet clicked through.
- Rehearsals 4–8 all VERIFIED_RECOVERED; 8 (`7ef6b8a9`) is the reference.
- **Dev split: 7 of 8 scenarios pass every gradable criterion** (comparable,
  pinned, harness-approved; INCOMPLETE only for the missing calibrated judge).
  - 2026-12-21 batch on `3e216fc`, $7.12 (`docs/ai/AI_RESULTS.md`).
  - `checkout_leak_with_inventory_noise` is blocked (meridian-shop limit).
  - Evidence: main checkout `reports/rehearsal-20261220-v3dev/`.
- Codespace `sentinel-rehearsal-r6479vgrgj6254pj` is **SHUT DOWN** (stop it
  whenever work pauses). Spend halted, **learning off**
  (`SENTINEL_ABLATION_ARM=full`). Runs master `68d4b4d` (recorded; boot restores it). Wake: `codespace_boot.sh` twice.
  `cs_sync_deploy.sh <sha>` deploys; `cs_launch.sh --preflight` is $0.

## Active problem
- **Frontend completeness (owner, 2026-12-21):** audited; the fakes and dead
  views are fixed (master `68d4b4d`). Open half-built items are
  listed in FRONTEND_AUDIT.md; batch 2 (Connections, password,
  invitations) waits for its Codespace click-through. The write flows pass in a browser (18/18, FRONTEND_AUDIT.md).
- With learning on, each run teaches the agent: back up and clear its
  learned items, with approval, after each run. None are live.
- Judge calibration: **no human labellers; the two-person gate stays
  unmet** (DECISIONS.md, 2026-12-20). The Haiku judge catches planted errors
  but failed all 12 real causal chains: single evidence entries only, opens
  no gate. Data: main checkout `reports/judge-calibration-20261220-12cases/`.
- Not fixed: the bench alerts before the rule's hold; a failed run can
  overwrite a verified `RB-AUTO-*` page; a leak with no failed requests
  measures SEV4 (owner's call).

## Relevant files
- Dashboard: `apps/dashboard/app/(dashboard)/**/page.tsx` (19 pages; audit in
  `docs/ai/FRONTEND_AUDIT.md`),
  `components/console/`, `lib/{auth-context,console}.tsx|ts`.
- API: `src/sre_agent/api/v1/`; wiring tests `tests/test_console_wiring.py`.
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.

## Verification commands and latest results
- Full suite: 3710 passed, 10 skipped; 3720 passed with
  `DATABASE_URL` at a scratch Postgres 15 (OrbStack, port 55432),
  as CI runs it (`uv sync --frozen --python 3.12 --extra dev --extra
  temporal --extra anthropic`).
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- Dashboard `tsc --noEmit`, eslint and `next build` pass.
- CI: Quality gate and Release evaluation contract fail by design on PRs
  touching prompts or models.

## Known blockers or risks
- No paid run without pricing and approval. ≈$53.81 spent; 2026-12-21 used $8.79 of $20.
- The ApprovalRequest row has no harness marker.
- Refresh model prices by 2027-01-17.
- Meridian master's checkout is broken; baseline reverts `4ed89b2`, `7a6e223`.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`.
- A local-image deploy is not recorded: if it migrates the DB, boot then
  restores an older release that crash-loops. Deploy CI releases.

## Next bounded task
Click through `frontend-audit-batch2` on the Codespace (with approval).
Push, let CI build a release, then `cs_sync_deploy.sh <sha>`: the executor
image changed. Check Settings → Connections (both new rows), change a password
and confirm another session is signed out, and invite then revoke. Then the PR.
Optional paid: repeat dev
batch (n=3 on `3e216fc`, ≈$23); meridian-shop ~1Gi for the leak scenario.
