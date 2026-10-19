# Project state

## Project objective
Sentinel: a small-scale SRE agent built to production quality — one a senior
SRE would let act on a live cluster. Truthful, tenant-isolated, reproducible
and cost-conscious. Deterministic policy and durable state — not model prose —
control writes, approvals, status transitions and operator-facing claims.

## Current milestone
**Production-quality roadmap** (DECISIONS.md, 2026-10-19), in order:
1. **Safe actions**: precondition-checked, idempotent remediation bound to
   the observed state. Rollback done (draft PR #61, `safe-rollback`).
2. **Spend and noise rails**: done (`spend-rails`, unpushed).
3. **$0 full-path dry run** in CI (stubbed/replayed model): inject → alert →
   approval → rollback → verify. ← next
4. Act 1 rehearsal 3 (paid, ~$1.50–2.00), then the live demo.
5. Error-budget burn-rate paging; the agent's own SLOs and dashboard.
6. Reproducible delivery: CI-built images, no `docker cp`.
7. Judge calibration (`causal_chain`/`evidence_support`); replay evals gate CI.
Standing rule: batch every open fix, verify offline, then spend.

## Current architecture and invariants
- `mutation_gateway.authorize_and_execute()` is the sole tenant, policy,
  idempotency and audit boundary. `policy_gate.decide` verdicts cannot be
  appealed; bans are judged from measured state, never the planner's risk.
- Recovery is the scenario's Prometheus probe, never incident status.
- **Runbooks are the only fixes** (`RUNBOOK_ONLY_REMEDIATION`, default on):
  a plan passes only if one reviewed runbook branch names every mutating
  action's executor tool; otherwise `runbook_gap` escalation.
- **Rollbacks are bound** (`rollback_binding.py`) to target and expected
  pod-template hashes, covered by the approval hash; unbound → BLOCKED. The
  gateway re-reads before executing: on target → no-write EXECUTED; off the
  expected template → `state_drift`, manual review.
- **Spend rails** (`spend_guard.py`, first handler on every routed model):
  reserve the worst case against Redis incident/UTC-day ledgers, refuse over
  `SPEND_CAP_INCIDENT_USD` ($3) / `SPEND_CAP_DAILY_USD` ($20), settle after.
  Refusal is terminal. Redis down → refuse.
  Kill switch: `uv run python -m sre_agent.spend_guard halt --reason …|resume|status`.
- Same-service alerts fold into a parked, threaded incident.
- Slack acts; the console observes and configures, as one origin:
  `apps/dashboard/proxy.ts` forwards `/api`, `/auth`, `/ws` to run-time
  `API_URL`, never a `NEXT_PUBLIC_*` origin.
- Fault adapters: `/admin/config` faults are in-memory;
  `k8s_deployment_env_v1` rolls out a revision only a rollback clears.
- Bench: alert posts once the probe fails; `awaiting_approval` ends a trial
  unless `BENCH_AWAIT_HUMAN_APPROVAL=1`; campaigns end with a quiesce.
- New artifact fields need a producer→consumer round-trip test.

## Completed or verified work
- v2 benchmark (22 scenarios) and two paid campaigns, both NOT_DEMONSTRATED.
  Do not quote #70's MTTR.
- PRs #57–#60 merged. Judge review set: `reports/judge-calibration/` (25);
  never label `superseded-2026-10-01/`.
- Draft PR #61 (`safe-rollback` + Act 1 bench); `spend-rails`, then
  `frontend-audit` (console fixes) on top, unpushed.
- Act 1 rehearsals 2026-10-18 ($1.19, $1.37): UNRESOLVED (harness bugs,
  fixed); #2 proposed the correct rollback.

## Active problem
Gaps found 2026-10-19 (targeted search, not a full audit):
- Restart, scale and env/limits patches lack an observed-state precondition;
  their shown inverse is a relative undo.
- No run grades better than `INCOMPLETE`: `_semantic_criterion` has no judge.

## Relevant files
- Rollback: `src/sre_agent/{rollback_binding,executor,mutation_gateway}.py`,
  `services/edge_mcp_servers/mcp_servers/executor_real/{rollout,server}.py`,
  `tests/test_{safe_rollback,executor_rollout}.py`.
- Spend: `src/sre_agent/{spend_guard,model_accounting,job_worker}.py`,
  `agent_runtime._run_graph_impl`, `api/v1/alerts.py` (`_find_fold_target`),
  `tests/test_{spend_guard,incident_fold}.py`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`,
  `evals/benchmarks/datasets/v3/`, `docs/DEMO.md`.

## Verification commands and latest results
- `.venv/bin/python -m pytest -p no:cacheprovider -q` → 2841 passed, 6 skipped
  (2026-10-19, `frontend-audit`; worktrees use the main repo's `.venv`).
- Codespace `cuddly-winner-659v67gv695hrxjw`: after a restart run
  `scripts/dev/codespace_boot.sh`, wait ≥5 min.
- `apps/dashboard`: `npx tsc --noEmit && npm run lint && npm run build` →
  clean.
- Rebuild: `docker compose -p platform -f infra/local/docker-compose.yaml
  build temporal-worker sre-agent-api dashboard`, then `up -d --no-build
  --no-deps --force-recreate`.

## Known blockers or risks
- Budget: no paid run without explicit approval; price first. ≈$16.60 spent
  through 2026-10-18. Calibration campaign (~$40+) not authorized.
- `sre-agent-api` and `sre-temporal-worker` are stopped; with the API up,
  alerts open paid investigations (capped once these rails deploy).
- FAST (haiku-4-5) untested in a paid run; `sonnet-4-5` retires 2026-11-30.
- Spend rails are untested live; the ledger needs Redis in the API and
  worker. Check `spend_guard status` before rehearsal 3; raise caps if it
  needs >$3.
- Console image unbuilt (Docker daemon down); its standalone build is
  smoke-tested.
- The executor edge image must be rebuilt and redeployed (new `rollout.py`,
  `get_rollout_state`, kubectl removed); until then every rollback is blocked
  before approval. Untested against a real apiserver.
- Never stage `.agents/`, `.env.*` backups or `dashboard/`; never `git add -A`.
  Leave meridian's staged restore files alone.

## Next bounded task
**Roadmap step 3: $0 full-path dry run** (branch `dry-run`, free, offline). Acceptance: one no-network,
no-spend test runs the real graph and gateway, executes the bound rollback
once, and resolves the incident via the probe. Seams: script the model at
`llm_utils.create_llm_with_*` (keeps the spend guard; use
`InMemorySpendLedger`); MemorySaver; resume like `decide_action_approval`
minus its DB CAS. Still to map: node output contracts, act_gate's executor
caller, `verify_live`. Push only on the user's word. User: hand-label the 25 judge cases (two blind
passes ≥48h apart).
