# Project state

## Project objective
Sentinel: a production-quality SRE agent — one a senior SRE would
let act on a live cluster. Truthful, tenant-isolated, reproducible, cheap.
Deterministic policy and durable state, not model prose, control writes,
approvals, status and operator-facing claims.

## Current milestone
**Generalize, then clear, then prove** (owner, 2026-12-22; DECISIONS.md,
2026-12-23), on branch `generalize-clusters` (it contains PR #92, which is on
hold). Tested offline; nothing on it has run on the Codespace.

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
  successor.
- Both approval surfaces resume through `resume_remediation_config` and
  `record_resumed_run`. Manifests record prices and image digests.
- `infra/observability/` is generated from `self_slis.py` (`--check` in CI).
- **Releases** (`docs/operations/releases.md`): only CI-built images by
  attested digest (`deploy_release.sh`); boot restarts the recorded release.
- **Sessions**: tokens and tickets carry `sid`; take `crud.lock_user_sessions`
  before changing a session.
- **Tenant URLs** go through `tenant_url.py` rules (edge copy identical);
  read them only with `tenant_http.tenant_client`.
- New artifact fields need a round-trip test.

## Completed or verified work
- **Incident evidence** (DECISIONS.md, 2026-12-21) on the incident page. The
  reflector prompt changed; only the paid run can judge it.
- **Replay gate** (`evals/benchmarks/replay/README.md`): 10 recorded paid runs
  replayed in CI at $0. Deliberate grading changes: `replay_eval.py accept`. Record the acceptance run into it.
- **Sign-out ends the session on the server** (DECISIONS.md, 2026-12-22;
  `tests/test_session_signout.py`), with the audit's minor items
  (PR #82).
- **Leak scenario runnable** (DECISIONS.md, 2026-12-22): the shop runs its
  master `8eec673` with checkout at 1536Mi; the leak is 320 KB. It pages about
  27-30 minutes before the OOM-kill. Never run by the agent.
- **Refused Notion reads are retried** (DECISIONS.md, 2026-12-22).
- **Dashboard redesigned** (DECISIONS.md, 2026-12-22).
- **Owner flags** (PRs #88-#90) deployed. Writes are admin only. Deferred:
  `docs/ai/LATER.md`.
- **Slack and Langfuse connect on the Team page** (DECISIONS.md, 2026-12-22;
  migration `b5c6d7e8f9a0`); only admins decide in Slack. Never run against real
  Slack.
- **Dev split: 7 of 8 pass
  every gradable criterion** (`docs/ai/AI_RESULTS.md`).
- **Acceptance harness** (PR #78, `evals/benchmarks/acceptance.py`; DECISIONS.md,
  2026-12-21). Isolation is INCOMPLETE at $0
  (halted: no live events).
- Codespace `sentinel-rehearsal-r6479vgrgj6254pj` is stopped whenever
  work pauses. Spend halted, **learning off**
  (`SENTINEL_ABLATION_ARM=full`). Boot restores the recorded CI release.
  Its cluster has no GitHub token or model key saved yet: enter both in setup.
  Wake: `codespace_boot.sh` twice.

## Active problem
- **Dashboard = AI transparency (owner, 2026-12-21):** rank dashboard work by
  how it shows what the agent did and why.
- Learning on teaches the agent each run: back up and clear learned items
  first (with approval).
- Judge calibration: **no human labellers; the two-person gate stays
  unmet** (DECISIONS.md, 2026-12-20).

## Relevant files
- Dashboard: `apps/dashboard/app/(dashboard)/**/page.tsx`,
  `components/console/` (`WhyPanel.tsx`), `lib/{account,audit,console,markdown,why}`.
- API: `src/sre_agent/api/v1/`; wiring tests `tests/test_console_wiring.py`.
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`.
- Bench: `evals/benchmarks/{acceptance,sre_bench,fault_adapter}.py`, `docs/DEMO.md`.

## Verification commands and latest results
- Full suite: 4328 passed, 2 tests of old wording then updated and passing, 33
  skipped (2026-12-23); deploy checks pass. Set
  `DATABASE_URL` to a scratch Postgres 15 (OrbStack, port 55432); install as
  `ci.yml` does.
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- Dashboard `tsc --noEmit`, eslint, `next build`, `npm test` (151 cases) pass.
- `scripts/ci/check_no_sample_names.sh` fails if a sample name returns.
- Protected prompts and tool servers changed: earlier benchmark evidence does
  not count for this version.

## Known blockers or risks
- `k8s_api_server` is not SSRF-checked.
- Not checked: Settings page changes in a browser, `install.sh`, real Slack,
  Langfuse or GitHub push, `codespace_boot.sh` namespace lookup.
- `paid_run.sh` still expects env settings; adapt it.
- **One paid run, at the end** (DECISIONS.md), with approval. ≈$53.81 spent.
- Refresh prices by 2027-01-17.
- Meridian master is broken; baseline reverts `4ed89b2`, `7a6e223`.
- Never stage `.agents/`, `deploy/`, `dashboard/`, `.env.*` backups.
- A local-image deploy is not recorded: if it migrates the DB, boot then
  restores an older release that crash-loops. Deploy CI releases.

## Next bounded task
Connect a small dummy app with different service, metric and label names at $0.
Then:
1. List everything to be cleared, accounts included, and **ask before deleting**.
2. Set Meridian up again using only the dashboard.
3. Check every component at $0, then ask approval for 1-2 full paid runs
   (about $13, cap $15).
