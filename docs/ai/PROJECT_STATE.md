# Project state

## Project objective
Sentinel: an SRE agent built to production quality — one a senior SRE would
let act on a live cluster. Truthful, tenant-isolated, reproducible, cheap.
Deterministic policy and durable state, not model prose, control writes,
approvals, status transitions and operator-facing claims.

## Current milestone
**Production-quality roadmap** (DECISIONS.md, 2026-10-19): steps 1 safe
actions, 2 spend rails, 3 $0 dry run, 4 Act 1 rehearsal (4–8 recovered),
5 burn-rate paging and 6 CI-built images are done. Step 7:
replay evals gate CI; judge calibration stays open.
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
- PRs #62–#72 merged: Jira removed (Slack only), 19-page dashboard audit,
  "Why this happened" panel, Approval card.
- PR #74: the four known bugs fixed (DECISIONS.md, 2026-12-21): alert waits
  for the rule's `for:`; failed runs write `RB-AUTO-…-negative`; memory near
  its limit floors severity (`memory_saturation_query`);
  `approval_requests.decided_by` (migration `e2f3a4b5c6d7`).
- **Replay gate** (`evals/benchmarks/replay/README.md`): 10 recorded paid runs
  replayed in CI at $0. A deliberate severity, policy, runbook or grading
  change needs `replay_eval.py accept`. Record the acceptance run into it.
- **Settings take effect** (`tests/test_settings_take_effect.py`; DECISIONS.md,
  2026-12-21): every saved cluster setting is tested; four ignored ones fixed.
- Rehearsals 4–8 VERIFIED_RECOVERED. **Dev split: 7 of 8 scenarios pass
  every gradable criterion** (`3e216fc`, `docs/ai/AI_RESULTS.md`); the leak
  scenario is blocked (meridian-shop limit).
- **Acceptance harness** (PR #78, `evals/benchmarks/acceptance.py`; DECISIONS.md,
  2026-12-21): bench trials beside dashboard, metric-query, Slack and
  second-tenant traffic. Rehearsed at $0 on the Codespace: nothing failed;
  isolation is INCOMPLETE there because a halted platform sends no live events.
- Codespace `sentinel-rehearsal-r6479vgrgj6254pj` is **SHUT DOWN** (stop
  when work pauses). Spend halted, **learning off**
  (`SENTINEL_ABLATION_ARM=full`). Runs CI release `c699e84` (boot restores
  it); `metrics_config` re-sent. Meridian saves `github_repo` only, so
  `GITHUB_REPO` names it in both `.env` files; github-exec's token is a
  placeholder, so no real PR can be raised. Preflight fails on a mismatch.
  Wake: `codespace_boot.sh` twice.

## Active problem
- **Dashboard = AI transparency (owner, 2026-12-21):** rank dashboard work by
  how it shows what the agent did and why. Audit items
  1–3 done.
- Learning on teaches the agent each run: back up and clear learned items
  first (with approval).
- Judge calibration: **no human labellers; the two-person gate stays
  unmet** (DECISIONS.md, 2026-12-20). The Haiku judge failed all 12 real
  causal chains; it opens no gate.

## Relevant files
- Dashboard: `apps/dashboard/app/(dashboard)/**/page.tsx` (19 pages; audit in
  `docs/ai/FRONTEND_AUDIT.md`),
  `components/console/` (`WhyPanel.tsx`), `lib/{auth-context,console,why}`.
- API: `src/sre_agent/api/v1/`; wiring tests `tests/test_console_wiring.py`.
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`.
- Bench: `evals/benchmarks/{acceptance,sre_bench,fault_adapter}.py`, `docs/DEMO.md`.

## Verification commands and latest results
- Full suite: 3883 passed, 3 xfailed with Postgres. Set
  `DATABASE_URL` to a scratch Postgres 15 (OrbStack, port 55432); install as
  `ci.yml` does.
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- Dashboard `tsc --noEmit`, eslint, `next build`, `npm test` (49 cases) pass.
- CI: Quality gate and Release evaluation contract fail by design on PRs
  touching prompts or models.

## Known blockers or risks
- **Saved but still ignored** (fix needs protected files; owner to decide):
  `llm_base_url`; `prometheus_url`/`loki_url` in the agent's tools.
- Writes use the deployment's target; a different saved one is refused
  (`write_target.py`).
- **One paid run, at the end** (DECISIONS.md), with approval. ≈$53.81 spent.
- Refresh prices by 2027-01-17.
- Meridian master is broken; baseline reverts `4ed89b2`, `7a6e223`.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`.
- A local-image deploy is not recorded: if it migrates the DB, boot then
  restores an older release that crash-loops. Deploy CI releases.

## Next bounded task
**No paid run until every fix and feature is done** (owner, 2026-12-21). Order:
1. Incident page: specialist evidence (stored, no route), `severity_evidence`,
   hypotheses, learning outcomes (not stored).
2. Ignored settings (protected; owner to decide).
3. Session sign-out and minor items (`FRONTEND_AUDIT.md`).
4. Leak scenario: meridian-shop memory limit.
Then `reports/codespace-acceptance-20261221/paid_run.sh PAY` (≈$11–12, cap $15).
