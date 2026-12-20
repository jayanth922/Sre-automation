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
Rule: batch every open fix, verify offline, then spend.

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
- An alert clearing after an applied write is verification evidence
  (`alert_resolution.py`).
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
- Stack pushed: `safe-rollback` (PR #61) → `spend-rails` → `frontend-audit`
  → `dry-run` → `burn-rate-paging` → `ci-images` → `action-preconditions`.
- Rehearsals 4–8 all VERIFIED_RECOVERED with comparable manifests; 8
  (`7ef6b8a9`, $0.988, MTTR 714 s) is the reference run.
- **Calibration batch A, 2026-12-20 (`dd765bb`), $3.88, harness-approved:**
  `inventory_slow_queries` recovered ($1.690, MTTR 1066 s);
  `checkout_db_connection_errors` recovered ($1.040, MTTR 694 s);
  `payment_slow_charges_cascade` UNRESOLVED ($1.148): our dispatch restarted
  checkout, not the payment service the agent named. Fourth trial stopped
  before it started. Manifests comparable, images pinned by digest.
- **Batch A's bugs, fixed and deployed (`e3f217b`):** write target; replicas
  restored between trials; a failed run's record says what ran; the
  `locatable` pre-check counts the runtime's own calls. Checked live at $0:
  range samples carry UTC times, `first_match_line` shows the matched line.
  The write-target fix has only run in tests. Deploy the API and edge images
  together.
- Codespace `sentinel-rehearsal-r6479vgrgj6254pj` runs `e3f217b`, spend
  HALTED, every Meridian deployment 1/1; `cs_sync_deploy.sh <sha>` deploys;
  `cs_launch.sh --preflight` is $0.

## Active problem
- Every run teaches the agent (`RB-AUTO-*` page, skill, memory, indexed
  runbook): back up and clear, with approval, after each run (main checkout
  `reports/learned-backup-*`). None are live.
- Judge calibration: **no human labellers, so the two-person gate stays
  unmet** (DECISIONS.md, 2026-12-20). In the main checkout's
  `reports/judge-calibration-20261220-12cases/`: 12 real cases with AI draft
  labels (`causal_chain` 6 PASS, 6 FAIL; `evidence_support` 2 PASS, 10 FAIL)
  and 55 copies with a planted error (`perturbed/`). No judge harness yet.
- Not fixed: the demo app logs its injected fault (`chaos=true`, "Config
  updated"); the bench posts an alert before the rule's hold has passed; a
  failed run can overwrite a verified `RB-AUTO-<class>-<service>` page.

## Relevant files
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`.
- Cost: `src/sre_agent/{spend_guard,model_accounting,model_prices}.py`.
- Close/approval: `src/sre_agent/approval_flow.py`, `api/v1/mission_control.py`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.
- Calibration: `evals/benchmarks/{calibration_cases,label_sheet,grader_calibration}.py`.
- Delivery: `scripts/deploy/{release.py,deploy_release.sh}`.

## Verification commands and latest results
- Full suite: 3495 passed, 6 skipped (`uv sync
  --frozen --python 3.12 --extra dev --extra temporal --extra anthropic`).
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- CI: Quality gate and Release evaluation contract (PR #62) fail by design.

## Known blockers or risks
- No paid run without pricing and approval. ≈$31.70 spent.
- Gap: the ApprovalRequest row has no harness marker (trial says
  `harness_approved`).
- Refresh model catalog and prices by 2027-01-17.
- Accepted by the owner: the Anthropic key was pasted in chat and stays.
- Meridian master's checkout is broken; baseline reverts `4ed89b2`, `7a6e223`.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`.
- Process metrics on a Service target sample one replica per scrape.

## Next bounded task
1. Build the judge harness offline (not the agent's model) and price a run
   over the 55 planted errors plus the 12 real cases.
2. With approval, rerun batch A's two unfinished scenarios (split `dev`,
   ≈$2.60, cap $6) to prove the write-target fix live; preflight passes.
