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
- Stack pushed: `safe-rollback` (PR #61) → `spend-rails` → `frontend-audit`
  → `dry-run` → `burn-rate-paging` → `ci-images` → `action-preconditions`.
- Rehearsals 4–8 all VERIFIED_RECOVERED with comparable manifests; 8
  (`7ef6b8a9`, $0.988, MTTR 714 s) is the reference run.
- **Earlier v3 dev trials:** `inventory_slow_queries`,
  `checkout_db_connection_errors` and `payment_slow_charges_cascade` recovered.
- **Latest runs, comparable, pinned, harness-approved, no cascades:**
  - `inventory_404_traffic_surge` (`de7f5ef9`, `3e216fc`, 2026-12-21)
    HANDOFF_REQUIRED, $1.67: **every gradable criterion passes**. It looked
    up the client IP (`list_pods(pod_ip=)`), found the gateway, read its log
    and named `load-generator`.
  - `checkout_errors_and_latency` (`f25e4b92`, `0d85c3d`) VERIFIED_RECOVERED,
    MTTR 1055 s, $1.84: every gradable criterion passes.
  - Both read INCOMPLETE only because no calibrated judge exists.
  - Earlier failures (folded alert, duplicate label, wrong service) are fixed.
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
  answered, $0.91: finds planted wrong numbers (8/8),
  invented references (11/11), swaps (9/11) and overstatements (8/10), but
  failed all 12 real causal chains and is unstable. Use it on single evidence
  entries only; it opens no gate. Data: main checkout
  `reports/judge-calibration-20261220-12cases/`.
- Not fixed: the demo app logs its injected fault (`chaos=true`, "Config
  updated"); the bench posts an alert before the rule's hold has passed; a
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
- Full suite: 3647 passed, 6 skipped (`uv sync
  --frozen --python 3.12 --extra dev --extra temporal --extra anthropic`).
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- CI: Quality gate and Release evaluation contract (PR #62) fail by design.

## Known blockers or risks
- No paid run without pricing and approval. ≈$46.69 spent; 2026-12-21 used $1.67 of $20.
- Gap: the ApprovalRequest row has no harness marker (trial says
  `harness_approved`).
- Refresh model catalog and prices by 2027-01-17.
- Accepted by the owner: the Anthropic key was pasted in chat and stays.
- Meridian master's checkout is broken; baseline reverts `4ed89b2`, `7a6e223`.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`.

## Next bounded task
`3e216fc` is pushed and live. Each step needs approval:
1. Paid, priced 2026-12-21: dev batch of the five runnable scenarios not yet
   passing on this code (`inventory_slow_queries`,
   `checkout_db_connection_errors`, `payment_slow_charges_cascade`,
   `payment_outage_with_checkout_telemetry_gap`, `checkout_bad_config_deploy`):
   ≈$7.50 expected, $12 batch stop. The leak one is blocked (step 2).
2. meridian-shop: promtail collects no payment-service logs; checkout needs a
   ~1Gi limit for the two `blocked_reason` leak scenarios.
3. Open decision: severity for a leak with no failed requests.
