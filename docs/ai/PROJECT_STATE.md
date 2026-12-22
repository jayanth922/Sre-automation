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
- PRs #63–#65 (19-page audit `docs/ai/FRONTEND_AUDIT.md`; Connections,
  password, invitations) and #66 ("Why this happened" panel; clicked through
  at `5cf516f`, $0) merged: master `4841455`.
- `why-panel-backend-gaps` (unpushed): `verify_live` returns every
  `VerificationOutcome` field; `original_value` is 1.0 on the alert path,
  null on the error-rate fallback (no pre-write read). Tested through the
  checkpoint (dry-run e2e).
- Rehearsals 4–8 VERIFIED_RECOVERED; 8 (`7ef6b8a9`) is reference.
- **Dev split: 7 of 8 scenarios pass every gradable criterion** (comparable,
  pinned, harness-approved; INCOMPLETE only for the missing calibrated judge).
  - Batch on `3e216fc`, $7.12 (`docs/ai/AI_RESULTS.md`); leak scenario
    blocked (meridian-shop limit).
- Codespace `sentinel-rehearsal-r6479vgrgj6254pj` is **SHUT DOWN** (stop
  when work pauses). Spend halted, **learning off**
  (`SENTINEL_ABLATION_ARM=full`). Runs CI release `5cf516f` (recorded; boot restores it). Wake: `codespace_boot.sh` twice.
  `cs_sync_deploy.sh <sha>` deploys; `cs_launch.sh --preflight` is $0.

## Active problem
- **Dashboard = AI transparency (owner, 2026-12-21):** rank dashboard work by
  how it shows what the agent did and why, not SaaS features. **The panel
  never reads the live act report:** it reads `/status` `values.act_report`,
  but the durable checkpoint keeps it at `values.metadata.act_report`
  (wrong key, not lost state; FRONTEND_AUDIT item 2). Also: `/agent-metrics`
  recorders are in memory; no approval-binding route.
- Learning on teaches the agent each run: back up and clear learned items
  (with approval). None are live.
- Judge calibration: **no human labellers; the two-person gate stays
  unmet** (DECISIONS.md, 2026-12-20). The Haiku judge catches planted errors
  but failed all 12 real causal chains: single evidence entries only, opens
  no gate. Data: main checkout `reports/judge-calibration-20261220-12cases/`.
- Not fixed: the bench alerts before the rule's hold; a failed run can
  overwrite a verified `RB-AUTO-*` page; a no-error leak measures SEV4.

## Relevant files
- Dashboard: `apps/dashboard/app/(dashboard)/**/page.tsx` (19 pages; audit in
  `docs/ai/FRONTEND_AUDIT.md`),
  `components/console/` (`WhyPanel.tsx`), `lib/{auth-context,console,why}`.
- API: `src/sre_agent/api/v1/`; wiring tests `tests/test_console_wiring.py`.
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.

## Verification commands and latest results
- Full suite: 3710 passed, 10 skipped; 3720 passed with
  `DATABASE_URL` at a scratch Postgres 15 (OrbStack, port 55432),
  as CI runs it (`uv sync --frozen --python 3.12 --extra dev --extra
  temporal --extra anthropic`).
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- Dashboard `tsc --noEmit`, eslint, `next build`, `npm test` (24 cases) pass.
- This branch: focused tests 91 passed, wiring 42, quality script passes.
- CI: Quality gate and Release evaluation contract fail by design on PRs
  touching prompts or models.

## Known blockers or risks
- No paid run without pricing and approval. ≈$53.81 spent; $8.79 of $20 on 2026-12-21.
- The ApprovalRequest row has no harness marker.
- Refresh model prices by 2027-01-17.
- Meridian master is broken; baseline reverts `4ed89b2`, `7a6e223`.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`.
- A local-image deploy is not recorded: if it migrates the DB, boot then
  restores an older release that crash-loops. Deploy CI releases.

## Next bounded task
1) Push this branch, open its PR (approval first). 2) Dashboard key fix: `lib/why.ts` `reportSource` and the incident page (`page.tsx` ~417)
read `values.metadata.act_report`; correct the `why.test.ts` fixture; a
paused run's copy is approval_prepare's plan-time report, so say so. Confirm
by one $0 Codespace GET of `/status` (approval first).
Optional paid: dev batch n=3 on `3e216fc` (≈$23).
