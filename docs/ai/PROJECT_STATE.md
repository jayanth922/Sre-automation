# Project state

## Project objective
Sentinel: a small-scale SRE agent built to production quality — one a senior
SRE would let act on a live cluster. Truthful, tenant-isolated, reproducible
and cost-conscious. Deterministic policy and durable state — not model prose —
control writes, approvals, status transitions and operator-facing claims.

## Current milestone
**Production-quality roadmap** (DECISIONS.md, 2026-10-19): steps 1 safe
actions, 2 spend rails, 3 $0 dry run, 5 burn-rate paging and 6 CI-built
images are done (pushed stack). 4 Act 1 rehearsal: 2 RESOLVED, 3 (later
code) did not; a resolving run on current code is next. Open: 7 judge calibration, replay evals gating CI.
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
- Both approval surfaces resume through `resume_remediation_config` (keeps run
  identity) and `record_resumed_run` (folds post-approval calls into the paused
  `Job.result`). Manifests record route prices and image digests.
- Checkpoints rebuild only `agent_state` models; list any other in
  `checkpointer.py`. A specialist whose every tool call failed is not re-run.
- Self SLOs (`self_slis.py` → `slo_alerting.py`); `infra/observability/` is
  generated (`--check`, promtool in CI).
- **Releases** (`docs/operations/releases.md`): only CI-built images by
  attested digest (`deploy_release.sh`); boot restarts the recorded release.
- New artifact fields need a producer→consumer round-trip test.
- `wrap_untrusted` cuts at 6,000 chars silently. Text already bounded where it
  is written (reports, runbooks, analysis) passes `max_len=None`.

## Completed or verified work
- Paid v2 campaigns: NOT_DEMONSTRATED.
- Stack pushed: `safe-rollback` (PR #61) → `spend-rails` → `frontend-audit`
  → `dry-run` → `burn-rate-paging` → `ci-images` → `action-preconditions`.
- **Act 1 rehearsal 2, 2026-12-19 (`e034136`): RESOLVED.** Oracle
  VERIFIED_RECOVERED, MTTR 1106 s, harness approval, manifest comparable,
  10 images pinned, $1.357. First live bound write. n=1.
- **Rehearsal 3, 2026-12-19 (`4408514`): UNRESOLVED**, $1.478, manifest
  comparable. Diagnosis and planned rollback were right; the gate misread the
  plan's dismissal of a provider outage and blocked it. The 6,000 cut hid the
  metrics report from the reflector and the rollback branch from the planner.
  The bench teardown undid the fault and wrote "Marked resolved by a human".
- Its bugs are fixed, checked offline only, not deployed.
- Runbooks: 9 Notion pages, loaded by `create_runbook_library.py`.
  `cs_launch.sh --preflight` is the $0 check.
- `4408514` is deployed, spend HALTED. Deploy with `cs_sync_deploy.sh <sha>`:
  it also syncs the benchmark's checkout.

## Active problem
- Every resolved run teaches the agent its answer (Notion `RB-AUTO-*` page,
  skill, incident memory, indexed runbook). Rehearsal 3's (runbook point,
  Notion draft, negative exemplar) are still there: back up to the main
  checkout's `reports/`, then delete with approval, or the next run starts warm.
- PR #62 (draft): the release-evaluation contract blocks by design; protected
  paths need a paired eval bundle (≥80 pairs, paid).
- Judge calibration: the 25-case set is lost. 3 real cases with AI draft
  labels in the main checkout's `reports/judge-calibration-20261219-3cases/`
  (only copy). The gate refuses `ai-` labellers; it needs 2 people on ≥20
  real cases.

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
- Full suite in CI's env: 3327 passed, 6 skipped. Build it with
  `uv sync --frozen --python 3.12 --extra dev --extra temporal --extra
  anthropic`; without the extras 8 tests fail.
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- CI: 2 checks fail by design (Quality gate, Release evaluation contract).

## Known blockers or risks
- Budget: no paid run without explicit approval; price first. ≈$20.76 spent.
- FAST (Haiku 4.5) is past its "not sooner than" date; evaluate Haiku 5.5.
  Refresh catalog and prices by 2027-01-17.
- The pasted Anthropic key needs rotating (Mac and Codespace `.env`).
- Meridian master's checkout is broken (`4ed89b2`, `7a6e223`); baseline =
  master with both reverted.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`.

## Next bounded task
1. Deploy the batch, clear learned items, then a paid run: ≈$1.5 expected, $3
   incident cap, new approval needed; watch spend past exit.
2. Collect real cases for labelling.
Remote gh: `set -a; . /workspaces/.codespaces/shared/.env; set +a`.
