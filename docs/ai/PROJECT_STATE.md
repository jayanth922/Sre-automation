# Project state

## Project objective
Sentinel: a small-scale SRE agent built to production quality — one a senior
SRE would let act on a live cluster. Truthful, tenant-isolated, reproducible
and cost-conscious. Deterministic policy and durable state — not model prose —
control writes, approvals, status transitions and operator-facing claims.

## Current milestone
**Production-quality roadmap** (DECISIONS.md, 2026-10-19): steps 1 safe
actions, 2 spend rails, 3 $0 dry run, 5 burn-rate paging and 6 CI-built
images are done (pushed stack). 4 Act 1 rehearsal: rehearsals 4 (`ad53779`)
and 5 (`e5eecf2`) recovered. Open: 7 judge calibration, replay evals gating
CI, and paid run 6 of `853d473` (rehearsal 5's three free bugs fixed,
deployed, checked live at $0).
Rule: batch every open fix, verify offline, then spend.

## Current architecture and invariants
- `mutation_gateway.authorize_and_execute()` is the sole tenant, policy,
  idempotency and audit boundary; `policy_gate.decide` verdicts are final.
- Recovery is the scenario's Prometheus probe, never incident status.
- **Runbooks are the only fixes** (`RUNBOOK_ONLY_REMEDIATION`), else `runbook_gap`.
- **Every write is bound** in the approval hash (`rollback_binding.py`,
  `write_preconditions.py`): rollback to two template hashes, template
  writes to the live template, scale to replicas, pod recreation to its UID.
  Unbound → BLOCKED; drift → `state_drift`.
- An alert that clears after an applied write is evidence for
  verification, not an external close (`alert_resolution.py`).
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
- **Rehearsal 4, 2026-12-19 (`ad53779`): RESOLVED.** Incident `24343f38`:
  oracle VERIFIED_RECOVERED, MTTR 968 s, $0.990, manifest comparable.
- **`8518aeb` fixes 3 repeated diagnosis mistakes**: Loki
  `first_match_in_window` (onset); `get_golden_signals` saturation fallbacks
  and `no_data` marking; `get_alert_rule` (threshold). Prompt hashes changed.
- **Rehearsal 5, 2026-12-19 (`e5eecf2`): VERIFIED_RECOVERED.** Incident
  `2bcb326e`: MTTR 1200 s, $1.461 (day ledger +$1.618, now $6.76 of $20),
  manifest comparable, 10 images pinned by digest, spend HALTED at exit, no
  aftermath incidents. App status pending_acknowledgment (by design), then
  the bench closed it. Harness approval, n=1. All three `8518aeb` fixes
  worked live, but one lane hit its 120 s limit and its digest lost the
  measured saturation.
- **`f9329dc` fixes rehearsal 5's three free bugs** (deployed in `853d473`):
  (1) `get_golden_signals` leads with a `summary` key naming every reading,
  and a digest cut says it is a cut, not absence. (2) The bench approval
  runs as a task, so the oracle keeps polling (it was blind for 5 min,
  which inflated MTTR). (3) `mark-resolved` takes `closed_by`; the harness
  close is a system event, "Closed by the benchmark harness".
- 9 Notion runbooks. `cs_launch.sh --preflight` is the $0 check.
- `853d473` (CI images, 10 signed digests) is deployed on Codespace
  `sentinel-rehearsal-r6479vgrgj6254pj`, spend HALTED, preflight PASS.
  `codespace_boot.sh` restarts k3s after a resume; `cs_sync_deploy.sh <sha>`
  deploys.

## Active problem
- Every resolved run teaches the agent its answer (`RB-AUTO-*` page, skill,
  memory, indexed runbook): back up and clear, with approval, after each run
  (rehearsal 4's: main checkout `reports/learned-backup-20261219-rehearsal4/`).
  Rehearsal 5's: `reports/learned-backup-20261219-rehearsal5/`.
- Judge calibration: 5 real cases in the main checkout's
  `reports/judge-calibration-20261219-5cases/`, AI drafts for all 5. The
  gate needs 2 people (not `ai-`) on ≥20 real cases.

## Relevant files
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`.
- Cost: `src/sre_agent/{spend_guard,model_accounting,model_prices}.py`.
- Close/approval: `src/sre_agent/approval_flow.py`, `api/v1/mission_control.py`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.
- Calibration: `evals/benchmarks/{calibration_cases,label_sheet,grader_calibration}.py`.
- Delivery: `scripts/deploy/{release.py,deploy_release.sh}`.

## Verification commands and latest results
- Full suite in CI's env at `f9329dc`: 3398 passed, 6 skipped (`uv sync --frozen --python
  3.12 --extra dev --extra temporal --extra anthropic`).
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- CI: Quality gate and Release evaluation contract (PR #62) fail by design.

## Known blockers or risks
- No paid run without pricing and approval. ≈$23.37 spent.
- Known gap: the ApprovalRequest row has no harness marker (the trial
  record says `harness_approved`).
- Evaluate Haiku 5.5 for FAST; refresh catalog and prices by 2027-01-17.
- The pasted Anthropic key needs rotating (Mac and Codespace `.env`).
- Meridian master's checkout is broken; baseline reverts `4ed89b2`, `7a6e223`.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`.
- Gap: no tool reads rollout history.
- Process metrics on a Service target sample one replica per scrape.

## Next bounded task
1. Paid run 6 of `853d473` (≈$1.0–1.7; caps $3 incident, $20 day): the
   user approves `cs_launch.sh`; then read results, clear learned items.
2. Two people label the 5 cases (`label-sheet.html`); ≥15 more real runs.
