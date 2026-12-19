# Project state

## Project objective
Sentinel: a small-scale SRE agent built to production quality — one a senior
SRE would let act on a live cluster. Truthful, tenant-isolated, reproducible
and cost-conscious. Deterministic policy and durable state — not model prose —
control writes, approvals, status transitions and operator-facing claims.

## Current milestone
**Production-quality roadmap** (DECISIONS.md, 2026-10-19), in order:
1. **Safe actions**: done (rollback PR #61; `action-preconditions`).
2. **Spend and noise rails**: done (`spend-rails`).
3. **$0 full-path dry run**: done (`dry-run`, `tests/test_dry_run_e2e.py`).
4. Act 1 rehearsal 3 (paid, ~$1.50–2.00), then the live demo. ← next
5. **Burn-rate paging, own SLOs and dashboard**: done (`burn-rate-paging`).
6. **Reproducible delivery**: done (`ci-images`).
7. Judge calibration (`causal_chain`/`evidence_support`); replay evals gate CI.
Standing rule: batch every open fix, verify offline, then spend.

## Current architecture and invariants
- `mutation_gateway.authorize_and_execute()` is the sole tenant, policy,
  idempotency and audit boundary; `policy_gate.decide` verdicts are final.
- Recovery is the scenario's Prometheus probe, never incident status.
- **Runbooks are the only fixes** (`RUNBOOK_ONLY_REMEDIATION`): every mutating
  action needs a reviewed runbook branch naming its tool, else `runbook_gap`.
- **Every write is bound** inside the approval hash: rollback to two
  template hashes, restart/patches to the live template, scale to the replica
  count, pod recreation to its UID (`rollback_binding.py`,
  `write_preconditions.py`). Unbound → BLOCKED; executor CAS; drift →
  `state_drift`.
- **Spend rails** (`spend_guard.py`): reserve the worst case against Redis
  incident/day ledgers ($3/$20 caps), settle on the billed cost; refusal is
  terminal; Redis down → refuse. Worst case = tokenizer-scaled count, the
  dearest input rate, and any long-context tier within `TIER_REACH` (2×).
  Kill switch: `uv run python -m sre_agent.spend_guard halt|resume|status`.
- **Models** (`model_catalog.py`, 2026-12-18): retired id → successor; Claude
  ≥4.7 gets no temperature and 1.35x tokens; lines move by eval only.
- **Prices**: LiteLLM's pinned table plus a dated overlay (`model_prices.py`)
  for served models it lacks. Cost is reported usage as billed (cache TTLs,
  long-context tiers); records carry `cost_rates`/`cost_basis`.
- Resume carries run identity (`RUN_IDENTITY_KEYS`): post-approval calls share
  the run's trace and spend ledger, and `record_resumed_run` folds them into
  the paused `Job.result` (continuity hash, else `split_at_approval`).
- Manifests record route prices and image digests; budgets use the dearest
  tokenizer; only re-sent prefixes are cached.
- **Self SLOs** (`self_slis.py` → `slo_alerting.py`): intake 99.9%,
  investigation success 98%, diagnosis ≤15 min 95%; Workbook multiwindow
  tiers. `infra/observability/` is generated (`--check` gate, promtool in CI).
  Terminal job writes report their outcome after commit (AST-tested). The
  webhook drops `sentinel_self="true"` alerts.
- **Releases** (`docs/operations/releases.md`): only CI-built images, deployed
  by attested digest (`deploy_release.sh`); boot restarts the recorded release.
- Same-service alerts fold into one threaded incident.
- Console is one origin: `apps/dashboard/proxy.ts` forwards to run-time `API_URL`.
- New artifact fields need a producer→consumer round-trip test.

## Completed or verified work
- Two paid v2 campaigns: NOT_DEMONSTRATED; never quote #70's MTTR.
- Stack pushed: `safe-rollback` (PR #61) → `spend-rails` → `frontend-audit`
  → `dry-run` → `burn-rate-paging` → `ci-images` → `action-preconditions`.
- Act 1 rehearsals 2026-10-18 ($1.19, $1.37): UNRESOLVED (harness bugs fixed).

## Active problem
- PR #61 CI: green except the release-evaluation gate (and the quality gate
  needing it), which fails closed on protected paths until a real paired eval
  produces a bundle.
- No run grades better than `INCOMPLETE`: `_semantic_criterion` has no judge.
- Free follow-ups: `create_react_agent` is deprecated; greenlet's uv.lock
  marker skips macOS arm64.

## Relevant files
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`,
  `executor_real/{rollout,preconditions,server}.py`, `tests/test_write_preconditions.py`.
- Cost: `src/sre_agent/{spend_guard,model_accounting,model_prices,model_catalog,model_router}.py`.
- Dry run: `tests/test_dry_run_e2e.py`; `server` fixture in `tests/conftest.py`.
- Self SLOs: `src/sre_agent/{self_slis,slo_alerting,job_store}.py`,
  `infra/observability/README.md`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.
- Delivery: `.github/workflows/images.yml`, `scripts/deploy/{release.py,deploy_release.sh}`.

## Verification commands and latest results
- CI env (`DATABASE_URL=postgresql+asyncpg://sentinel:sentinel@localhost:5432/sentinel`,
  `LLM_PROVIDER=anthropic`, `LIVE_BUS_BACKEND=memory`) with
  `.venv/bin/python -m pytest -p no:cacheprovider -q --ignore=tests/integration`
  → 3136 passed, 6 greenlet errors (local only), 2026-12-18.
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes
  (mypy covers the cost and SLO modules; generated files current).
- `promtool test rules infra/observability/sentinel-slo-rules.test.yaml`:
  promtool 3.5.0 → SUCCESS, 7 cases; 3 seeded rule mutants all caught.
- `tests/test_release_delivery.py` → 53 passed (fake GHCR, gh, docker).
  Live: `release.py resolve a7c5d5a…` → 10 images verified anonymously; gh
  refuses a wrong commit.
- `apps/dashboard`: `npx tsc --noEmit && npm run lint && npm run build`.

## Known blockers or risks
- Budget: no paid run without explicit approval; price first. ≈$16.60 spent.
- FAST (Haiku 4.5) is past its "not sooner than" date; evaluate Haiku 5.5.
  Refresh catalog and prices by 2027-01-17.
- Spend rails are untested live (need Redis in API and worker).
- Bound writes are untested against a real apiserver.
- No Codespace: create one, then `deploy_release.sh <commit>`.
- Never stage `.agents/`, `.env.*` backups or `dashboard/`; never `git add -A`.

## Next bounded task
Step 4 prep: `spend_guard status`, price the run; the paid run needs approval
and a Codespace on a deployed release. CI runs only on PRs and master.
Follow-ups: Helm `ServiceMonitor`/`PrometheusRule`; multiwindow verdicts in
`api/v1/slos.py`; GHCR retention. User: hand-label the 25 judge cases.
