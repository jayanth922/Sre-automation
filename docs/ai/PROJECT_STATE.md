# Project state

## Project objective
Sentinel: a small-scale SRE agent built to production quality — one a senior
SRE would let act on a live cluster. Truthful, tenant-isolated, reproducible
and cost-conscious. Deterministic policy and durable state — not model prose —
control writes, approvals, status transitions and operator-facing claims.

## Current milestone
**Production-quality roadmap** (DECISIONS.md, 2026-10-19), in order:
1. **Safe actions**: rollback done (draft PR #61); other actions open.
2. **Spend and noise rails**: done (`spend-rails`).
3. **$0 full-path dry run**: done (`dry-run`, `tests/test_dry_run_e2e.py`).
4. Act 1 rehearsal 3 (paid, ~$1.50–2.00), then the live demo. ← next
5. **Burn-rate paging, own SLOs and dashboard**: done (`burn-rate-paging`).
6. Reproducible delivery: CI-built images, no `docker cp`.
7. Judge calibration (`causal_chain`/`evidence_support`); replay evals gate CI.
Standing rule: batch every open fix, verify offline, then spend.

## Current architecture and invariants
- `mutation_gateway.authorize_and_execute()` is the sole tenant, policy,
  idempotency and audit boundary; `policy_gate.decide` verdicts are final.
- Recovery is the scenario's Prometheus probe, never incident status.
- **Runbooks are the only fixes** (`RUNBOOK_ONLY_REMEDIATION`): every mutating
  action needs a reviewed runbook branch naming its tool, else `runbook_gap`.
- **Rollbacks are bound** (`rollback_binding.py`) to target and expected
  pod-template hashes inside the approval hash; unbound → BLOCKED; drift at
  execution → `state_drift`.
- **Spend rails** (`spend_guard.py`): reserve the worst case against Redis
  incident/day ledgers ($3/$20 caps), settle on the billed cost; refusal is
  terminal; Redis down → refuse. Worst case = tokenizer-scaled count, the
  dearest input rate, and any long-context tier within `TIER_REACH` (2×).
  Kill switch: `uv run python -m sre_agent.spend_guard halt|resume|status`.
- **Models** (`model_catalog.py`, 2026-12-18): retired id → successor; Claude
  ≥4.7 gets no temperature and 1.35x tokens; lines move by eval only.
- **Prices**: LiteLLM's pinned table plus a dated overlay (`model_prices.py`)
  for served models it lacks. Cost comes from reported usage, cache writes at
  their TTL, long-context tiers as billed; records carry `cost_rates`/`cost_basis`.
- Resume carries run identity (`RUN_IDENTITY_KEYS`): post-approval calls share
  the run's trace and spend ledger.
- **Self SLOs** (`self_slis.py` → `slo_alerting.py`): intake 99.9%,
  investigation success 98%, diagnosis ≤15 min 95%; Workbook multiwindow
  tiers. `infra/observability/` is generated (`--check` gate, promtool in CI).
  Terminal job writes report their outcome after commit (AST-tested). The
  webhook drops `sentinel_self="true"` alerts.
- Same-service alerts fold into one threaded incident.
- Console is one origin: `apps/dashboard/proxy.ts` forwards to run-time `API_URL`.
- New artifact fields need a producer→consumer round-trip test.

## Completed or verified work
- Two paid v2 campaigns: NOT_DEMONSTRATED; never quote #70's MTTR.
- Stack pushed 2026-12-18: `safe-rollback` (PR #61) → `spend-rails` →
  `frontend-audit` → `dry-run`; `burn-rate-paging` pushed, no PR.
- Dry run (2026-12-18): alert to runbook-licensed, approved rollback to a
  cleared probe, both model backends, only the edges faked.
- Act 1 rehearsals 2026-10-18 ($1.19, $1.37): UNRESOLVED (harness bugs fixed).

## Active problem
- PR #61 CI: all green except the release-evaluation gate (and the quality
  gate that requires it). It fails closed on protected paths (`executor.py`,
  `model_router.py`) until a real paired eval produces a bundle.
- Restart, scale and env/limits patches lack an observed-state precondition.
- No run grades better than `INCOMPLETE`: `_semantic_criterion` has no judge.
- Free follow-ups: Opus structured calls write unread cache; post-approval
  cost misses the persisted summary; compaction ignores the catalog token
  ratio; the run manifest lacks the price table; `create_react_agent` is
  deprecated; uv.lock's greenlet marker skips macOS arm64 (6 local errors).

## Relevant files
- Rollback: `src/sre_agent/{rollback_binding,executor,mutation_gateway}.py`,
  `services/edge_mcp_servers/mcp_servers/executor_real/{rollout,server}.py`.
- Cost: `src/sre_agent/{spend_guard,model_accounting,model_prices,model_catalog,model_router}.py`.
- Dry run: `tests/test_dry_run_e2e.py`; `server` fixture in `tests/conftest.py`.
- Self SLOs: `src/sre_agent/{self_slis,slo_alerting,job_store}.py`,
  `infra/observability/README.md`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.

## Verification commands and latest results
- CI env (`DATABASE_URL=postgresql+asyncpg://sentinel:sentinel@localhost:5432/sentinel`,
  `LLM_PROVIDER=anthropic`, `LIVE_BUS_BACKEND=memory`) with
  `.venv/bin/python -m pytest -p no:cacheprovider -q --ignore=tests/integration`
  → 3007 passed, 6 greenlet errors (local only), 2026-12-18.
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes
  (mypy covers the cost and SLO modules; generated files current).
- `promtool test rules infra/observability/sentinel-slo-rules.test.yaml`:
  promtool 3.5.0 → SUCCESS, 7 cases; 3 seeded rule mutants all caught.
- `apps/dashboard`: `npx tsc --noEmit && npm run lint && npm run build`.

## Known blockers or risks
- Budget: no paid run without explicit approval; price first. ≈$16.60 spent.
- FAST (Haiku 4.5) is past its "not sooner than" date; evaluate Haiku 5.5.
  Catalog and price overlay refresh due by 2027-01-17.
- Spend rails are untested live (need Redis in API and worker).
- Rebuild the executor edge image before any live rollback, else every
  rollback is blocked. Untested against a real apiserver.
- No Codespace: create one, then `scripts/dev/codespace_boot.sh`.
- Never stage `.agents/`, `.env.*` backups or `dashboard/`; never `git add -A`.

## Next bounded task
Step 6 (free): CI-built images deployed by digest, no `docker cp`. Then step 4
prep (`spend_guard status`, price the run; paid run needs approval). CI runs
only on PRs and master: a PR is needed for the `slo-rules` job. Follow-ups: a Helm
`ServiceMonitor`/`PrometheusRule`; multiwindow verdicts in `api/v1/slos.py`.
User: hand-label the 25 judge cases.
