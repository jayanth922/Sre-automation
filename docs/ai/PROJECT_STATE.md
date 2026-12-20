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
- **Batch A, 2026-12-20 (`dd765bb`), $3.88:** `inventory_slow_queries`
  and `checkout_db_connection_errors` recovered.
- **Second payment rerun (`a45b6c5`), $2.65, learning frozen, comparable,
  pinned, not flagged as sharing memory:**
  `payment_slow_charges_cascade` (`d737eef5`) VERIFIED_RECOVERED, MTTR 735 s,
  $0.98, every gradable criterion passes.
  `payment_outage_with_checkout_telemetry_gap` (`0e784c94`)
  HANDOFF_REQUIRED, $1.01: right cause, someone paged, remediation and
  severity pass; diagnosis FAILs on the label. $0.66 went to cascades.
  Harness-approved, no human approval. Nothing was learned.
- **Its bugs, fixed and deployed (`cff3f9d`):** one choice rule for
  overlapping fault labels (unproven live); golden signals report `scrape_up`;
  a folded alert is foreign only if active before the fault.
- Codespace `sentinel-rehearsal-r6479vgrgj6254pj` runs `cff3f9d`, spend
  HALTED, all Meridian deployments 1/1. **Learning is off there**
  (`SENTINEL_ABLATION_ARM=full` in its `.env`; remove it and recreate api and
  worker to restore). `cs_sync_deploy.sh <sha>` deploys; `cs_launch.sh
  --preflight` is $0.

## Active problem
- With learning on, every run teaches the agent (`RB-AUTO-*` page, skill,
  memory, indexed runbook): back up and clear, with approval, after each run
  (main checkout `reports/learned-backup-*`). None are live.
- Judge calibration: **no human labellers, so the two-person gate stays
  unmet** (DECISIONS.md, 2026-12-20). `claude-haiku-5-5` run once, 67 of 67
  answered, $0.91: finds planted wrong numbers (8/8),
  invented references (11/11), swaps (9/11) and overstatements (8/10), but
  failed all 12 real causal chains and is unstable. Use it on single evidence
  entries only; it opens no gate. Data: main checkout
  `reports/judge-calibration-20261220-12cases/`.
- Not fixed: the demo app logs its injected fault (`chaos=true`, "Config
  updated"); the bench posts an alert before the rule's hold has passed; a
  failed run can overwrite a verified `RB-AUTO-<class>-<service>` page; the
  frozen holdout's provider outage still scores UNRESOLVED.

## Relevant files
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`.
- Cost: `src/sre_agent/{spend_guard,model_accounting,model_prices}.py`.
- Close/approval: `src/sre_agent/approval_flow.py`, `api/v1/mission_control.py`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.
- Calibration: `evals/benchmarks/{calibration_cases,label_sheet,grader_calibration}.py`.
- Delivery: `scripts/deploy/{release.py,deploy_release.sh}`.

## Verification commands and latest results
- Full suite: 3605 passed, 6 skipped (`uv sync
  --frozen --python 3.12 --extra dev --extra temporal --extra anthropic`).
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- CI: Quality gate and Release evaluation contract (PR #62) fail by design.

## Known blockers or risks
- No paid run without pricing and approval. ≈$38.56 spent.
- Gap: the ApprovalRequest row has no harness marker (trial says
  `harness_approved`).
- Refresh model catalog and prices by 2027-01-17.
- Accepted by the owner: the Anthropic key was pasted in chat and stays.
- Meridian master's checkout is broken; baseline reverts `4ed89b2`, `7a6e223`.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`.

## Next bounded task
Fix offline, then run with approval, the last three dev scenarios:
- `checkout_errors_and_latency`: injects 32% errors, probe fails past 45%.
- `checkout_leak_with_inventory_noise`: real memory, so the pod likely
  dies (256Mi) before the probe trips; `saturation_query` reads CPU only.
- `inventory_404_traffic_surge`: needs `recovery_owner: external`.
- Severity rates 32% failing checkouts SEV3 (impact 0.65, cut-off 0.66).
Price (15 trials: mean $1.32, $0.98–$1.88; cascades $0–$0.66 each): the three
≈$4.20; plus the payment outage again ≈$5.80, stop $9.
