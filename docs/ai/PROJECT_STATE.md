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
- PR #62 (the whole stack) merged: master `275d281`, CI green, 10 images
  pinned. Jira removed (migration `d0e1f2a3b4c5`); Slack only.
- Branch `remove-cluster` (local, unpushed): Remove-cluster control on
  Settings → Safety (typed name, admin only); `DELETE /clusters/{id}` now
  409s while work is in flight; the dashboard restores the session before
  a load's first request. A Playwright click-through of 25 views found
  both bugs it fixes; all signed-in views now clean.
- Rehearsals 4–8 all VERIFIED_RECOVERED with comparable manifests; 8
  (`7ef6b8a9`, $0.988, MTTR 714 s) is the reference run.
- **Dev split: 7 of 8 scenarios pass every gradable criterion** (comparable,
  pinned, harness-approved; INCOMPLETE only for the missing calibrated judge).
  - 2026-12-21 batch on `3e216fc`, $7.12: `inventory_slow_queries` $1.90,
    `checkout_db_connection_errors` $1.51, `payment_slow_charges_cascade`
    $1.21, `checkout_bad_config_deploy` $0.96 (all VERIFIED_RECOVERED, MTTR
    678–1174 s); `payment_outage_with_checkout_telemetry_gap` $0.98
    HANDOFF_REQUIRED. Three cascade siblings were cancelled at teardown ($0.56).
  - `inventory_404_traffic_surge` and `checkout_errors_and_latency` passed earlier.
  - `checkout_leak_with_inventory_noise` is blocked (meridian-shop limit).
  - Evidence: main checkout `reports/rehearsal-20261220-v3dev/`.
- Codespace `sentinel-rehearsal-r6479vgrgj6254pj` is **SHUT DOWN** (stop it
  whenever work pauses). It runs `3e216fc`, spend halted, **learning off**
  (`SENTINEL_ABLATION_ARM=full`). Wake: run `codespace_boot.sh` twice.
  `cs_sync_deploy.sh <sha>` deploys; `cs_launch.sh --preflight` is $0.

## Active problem
- With learning on, every run teaches the agent (`RB-AUTO-*` page, skill,
  memory, indexed runbook): back up and clear, with approval, after each run
  (main checkout `reports/learned-backup-*`). None are live.
- Judge calibration: **no human labellers, so the two-person gate stays
  unmet** (DECISIONS.md, 2026-12-20). `claude-haiku-5-5` run once, 67 of 67
  answered, $0.91: catches planted errors (36 of 40) but
  failed all 12 real causal chains and is unstable. Use it on single evidence
  entries only; it opens no gate. Data: main checkout
  `reports/judge-calibration-20261220-12cases/`.
- Not fixed: the demo app logs its injected fault; the bench posts an alert before the rule's hold has passed; a
  failed run can overwrite a verified `RB-AUTO-<class>-<service>` page; the
  frozen holdout's provider outage still scores UNRESOLVED. A leak with no
  failed requests always measures SEV4 (severity rule unchanged: owner's call).

## Relevant files
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`.
- Cost: `src/sre_agent/{spend_guard,model_accounting,model_prices}.py`.
- Close/approval: `src/sre_agent/approval_flow.py`, `api/v1/mission_control.py`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.
- Calibration: `evals/benchmarks/{calibration_cases,label_sheet,grader_calibration}.py`.
- Delivery: `scripts/deploy/{release.py,deploy_release.sh}`.

## Verification commands and latest results
- Full suite: 3649 passed, 6 skipped (`uv sync
  --frozen --python 3.12 --extra dev --extra temporal --extra anthropic`).
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- Dashboard `tsc --noEmit` and eslint pass.
- CI: Quality gate and Release evaluation contract fail by design on PRs
  touching prompts or models.

## Known blockers or risks
- No paid run without pricing and approval. ≈$53.81 spent; 2026-12-21 used $8.79 of $20.
- Gap: the ApprovalRequest row has no harness marker (trial says
  `harness_approved`).
- Refresh model catalog and prices by 2027-01-17.
- Meridian master's checkout is broken; baseline reverts `4ed89b2`, `7a6e223`.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`.

## Next bounded task
Publish-ready (2026-12-21): results in `docs/ai/AI_RESULTS.md` and README;
history scanned, no secrets. Next: push `remove-cluster` and open its PR
(owner's approval); deploy it to the Codespace and re-run the click-through.
Owner: delete the Codespace when done. Optional paid: repeat dev
batch (n=3 on `3e216fc`, ≈$23); meridian-shop ~1Gi for the leak scenario.
