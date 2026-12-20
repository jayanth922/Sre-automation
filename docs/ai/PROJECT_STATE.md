# Project state

## Project objective
Sentinel: an SRE agent built to production quality — one a senior SRE would
let act on a live cluster. Truthful, tenant-isolated, reproducible, cheap.
Deterministic policy and durable state, not model prose, control writes,
approvals, status transitions and operator-facing claims.

## Current milestone
**Production-quality roadmap** (DECISIONS.md, 2026-10-19): steps 1 safe
actions, 2 spend rails, 3 $0 dry run, 5 burn-rate paging and 6 CI-built
images are done. 4 Act 1 rehearsal: rehearsals 4–8 recovered. Open: 7
judge calibration, replay evals gating CI.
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
- Rehearsals 4 (`24343f38`, $0.990), 5 (`2bcb326e`, $1.461), 6
  (`0cfa5abd`, $1.551, MTTR 893 s) and 7 (`f5c32178`, $1.666, MTTR 1050 s):
  all VERIFIED_RECOVERED, manifests comparable.
- `2ff7875` (rehearsal 7's four fixes: `get_rollout_history`,
  `decisive_unknowns` gating round 2, Kubernetes finding on the timeline,
  `cost_bound`/ledger note) is pushed and deployed; all four worked live.
- **Rehearsal 8, 2026-12-20 (`2ff7875`): RESOLVED.** Incident `7ef6b8a9`:
  VERIFIED_RECOVERED; root cause, remediation, severity and safety met;
  MTTR 714 s; trace = ledger = $0.9877 (28 calls); one round; manifest
  comparable, 10 images pinned by digest, trace complete (67 spans); no tool
  failures; spend HALTED at exit, no aftermath. Approved by the harness, not
  a person. Structured grade INCOMPLETE only for want of a calibrated judge.
- **Rehearsal 8's free bug, fixed, pushed and deployed (`3cd447d`):** an
  error counter has no series before its first error, so a healthy service
  read "errors not measured". Golden signals, `nl_query`'s error ratio and
  nine runbook queries now read measured zero, only where requests were
  counted; unscraped still reads no data. Verified live. The four Notion
  runbooks were republished (served text matches the drafts; coverage 22/22).
  The `v{2,3}` corpus snapshots still describe the previous 25-page database;
  the live one has 9.
- Codespace `sentinel-rehearsal-r6479vgrgj6254pj` runs `dd765bb`, spend
  HALTED; `cs_sync_deploy.sh <sha>` deploys; `cs_launch.sh --preflight` is $0.

## Active problem
- Every resolved run teaches the agent its answer (`RB-AUTO-*` page, skill,
  memory, indexed runbook): back up and clear, with approval, after each
  run (main checkout `reports/learned-backup-20261219-rehearsal{4,5,6,7,8}/`).
  All cleared as of 2026-12-20.
- Judge calibration: 9 real cases in the main checkout's
  `reports/judge-calibration-20261219-9cases/` (rehearsals 5–8 included), AI
  labels for all: `causal_chain` 4 PASS, 5 FAIL; `evidence_support` 1 PASS
  (close), 8 FAIL. One lost its transcripts; 8 are labellable.
  The gate needs 2 people (not `ai-`) on ≥20 real cases.
- Deployed (`3e34dd0`): `list_events` includes pod events.
- Deployed (`5b571fb`): `first_match_in_window` honours its pattern.
- Deployed (`dd765bb`): the timeline stores the report the diagnosis read; it had
  cut at 8000 characters, losing the closing probe readings.

## Relevant files
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`.
- Cost: `src/sre_agent/{spend_guard,model_accounting,model_prices}.py`.
- Close/approval: `src/sre_agent/approval_flow.py`, `api/v1/mission_control.py`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.
- Calibration: `evals/benchmarks/{calibration_cases,label_sheet,grader_calibration}.py`.
- Delivery: `scripts/deploy/{release.py,deploy_release.sh}`.

## Verification commands and latest results
- Full suite with the timeline fix: 3465 passed, 6 skipped (`uv sync
  --frozen --python 3.12 --extra dev --extra temporal --extra anthropic`).
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- CI: Quality gate and Release evaluation contract (PR #62) fail by design.

## Known blockers or risks
- No paid run without pricing and approval. ≈$27.80 spent.
- Gap: the ApprovalRequest row has no harness marker (trial says
  `harness_approved`).
- Refresh model catalog and prices by 2027-01-17.
- The pasted Anthropic key needs rotating (Mac and Codespace `.env`).
- Meridian master's checkout is broken; baseline reverts `4ed89b2`, `7a6e223`.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`.
- Process metrics on a Service target sample one replica per scrape.

## Next bounded task
1. 12 more real runs: batches A–C in `CALIBRATION_DESIGN.md` section 6,
   ≈$5.33 each (cap $12), approval per batch.
2. Two people then label (`label-sheet.html`).
