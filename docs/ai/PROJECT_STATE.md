# Project state

## Project objective
Sentinel: a small-scale SRE agent built to production quality — one a senior
SRE would let act on a live cluster. Truthful, tenant-isolated, reproducible
and cost-conscious. Deterministic policy and durable state — not model prose —
control writes, approvals, status transitions and operator-facing claims.

## Current milestone
**Production-quality roadmap** (DECISIONS.md, 2026-10-19): steps 1 safe
actions, 2 spend rails, 3 $0 dry run, 5 burn-rate paging and 6 CI-built
images are done (pushed stack). Open: **4 Act 1 rehearsal** (paid; the
2026-12-19 run was UNRESOLVED, its free fixes are pushed) ← now, then the live
demo; 7 judge calibration, replay evals gating CI.
Standing rule: batch every open fix, verify offline, then spend.

## Current architecture and invariants
- `mutation_gateway.authorize_and_execute()` is the sole tenant, policy,
  idempotency and audit boundary; `policy_gate.decide` verdicts are final.
- Recovery is the scenario's Prometheus probe, never incident status.
- **Runbooks are the only fixes** (`RUNBOOK_ONLY_REMEDIATION`), else `runbook_gap`.
- **Every write is bound** in the approval hash (`rollback_binding.py`,
  `write_preconditions.py`): rollback to two template hashes, template
  writes to the live template, scale to replicas, pod recreation to its UID.
  Unbound → BLOCKED; executor CAS; drift → `state_drift`.
- **Spend rails** (`spend_guard.py`): reserve the worst case against Redis
  incident/day ledgers ($3/$20), settle on billed cost; refusal is terminal;
  Redis down → refuse. Kill switch: `uv run python -m sre_agent.spend_guard
  halt --reason R|resume|status`.
- **Models/prices** (`model_catalog.py`, `model_prices.py`, 2026-12-18):
  retired id → successor; Claude ≥4.7: no temperature, 1.35x tokens. Cost is
  usage as billed; records carry `cost_rates`/`cost_basis`.
- Resume keeps run identity; `record_resumed_run` folds post-approval calls
  into the paused `Job.result` (else `split_at_approval`). Manifests record
  route prices and image digests.
- Self SLOs (`self_slis.py` → `slo_alerting.py`); `infra/observability/` is
  generated (`--check`, promtool in CI).
- **Releases** (`docs/operations/releases.md`): only CI-built images by
  attested digest (`deploy_release.sh`); boot restarts the recorded release.
- New artifact fields need a producer→consumer round-trip test.

## Completed or verified work
- Paid v2 campaigns: NOT_DEMONSTRATED; never quote #70's MTTR.
- Stack pushed: `safe-rollback` (PR #61) → `spend-rails` → `frontend-audit`
  → `dry-run` → `burn-rate-paging` → `ci-images` → `action-preconditions`.
- Act 1 rehearsals 2026-10-18 ($1.19, $1.37): UNRESOLVED.
- Act 1 rehearsal 2026-12-19 (release `f10423f`, harness approval): $1.32,
  UNRESOLVED, manifest comparable, 10 images pinned by digest; diagnosis
  PASS, remediation FAIL. Causes, fixed in `8307290`: no Notion credentials
  on the cluster, misreported as "no runbook" (now `source_unavailable`);
  `metrics_config` null, so severity UNKNOWN (profile now in
  `examples/meridian/deployment/metrics-config.json`, applied live);
  cascade alerts (per-trial settle); unclear scope refusals; a zone-less
  stamp broke the temporal grade.
- `8307290` deployed and verified on the Codespace; guard halted.

## Active problem
- **A RESOLVED run needs the cluster's runbook source**: Notion
  `notion_api_key`/`notion_database_id` (dashboard cluster settings), or
  static `NOTION_API_KEY`/`NOTION_DATABASE_ID` in the Codespace edge `.env`.
  User enters them; never ask in chat or read `.env.local-backup-*`.
- PR #62 (draft) on `8307290`: 27 checks pass; the release-evaluation
  contract blocks (since `ae5b4c0`): protected tool/model paths need a paired
  eval bundle (≥80 pairs, paid). By design.
- Judge calibration (step 7): the 25-case set is lost. Rebuilt 2026-12-19 in
  the main checkout's `reports/judge-calibration-20261219/` (untracked; blind
  key and private maps 0600; mirror on the Codespace): 2 real cases, 7
  perturbed, `label-sheet.html` for labelling. The gate needs 2 independent
  labellers on ≥20 real cases and kappa ≥0.6.

## Relevant files
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`,
  `executor_real/{rollout,preconditions,server}.py`.
- Cost: `src/sre_agent/{spend_guard,model_accounting,model_prices,model_catalog,model_router}.py`.
- Runbooks: `src/sre_agent/runbook_authority.py`, `runbooks_notion/server.py`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.
- Calibration: `evals/benchmarks/{calibration_cases,perturbations,judge_view,
  label_sheet,grader_calibration}.py`, `graders/{README,CALIBRATION_DESIGN}.md`.
- Delivery: `scripts/deploy/{release.py,deploy_release.sh}`.

## Verification commands and latest results
- CI on `8307290`: backend tests, migrations, eval smoke, images pass.
  Locally use the CI env (`ci.yml`); `uv run --extra dev` lacks
  temporalio/anthropic (8 tests fail there only).
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- Calibration tests (label-sheet export run in node) → 110 passed.
- `release.py resolve 8307290… --out <file>` → 10 images pinned and verified.

## Known blockers or risks
- Budget: no paid run without explicit approval; price first. ≈$17.92 spent.
- FAST (Haiku 4.5) is past its "not sooner than" date; evaluate Haiku 5.5.
  Refresh catalog and prices by 2027-01-17.
- Bound writes: reads work live; writes untested (the next run's rollback).
- `stale:alertmanager` heartbeat on the Codespace: unexamined, low priority.
- The pasted Anthropic key sits in the Mac and Codespace `.env`; the user
  was advised to rotate it.
- Meridian master's checkout is broken (`4ed89b2`, `7a6e223`); baseline =
  master with both reverted.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`; no `git add -A`.

## Next bounded task
1. User enters the Notion runbook source for the rehearsal cluster.
2. At $0: `search_runbooks` returns the checkout rollback runbook; severity
   reads non-UNKNOWN from the live profile.
3. Price rehearsal 2 and ask; then `cs_launch.sh --preflight`, launch,
   watch spend past exit (`cs_watch_once.sh`).
4. Calibration: two labellers fill `label-sheet.html`; join and run
   `grader_calibration.py` (needs ≥20 real cases: more graded runs).
Remote gh: `set -a; . /workspaces/.codespaces/shared/.env; set +a`.
