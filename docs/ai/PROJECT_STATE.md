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
5. Error-budget burn-rate paging; the agent's own SLOs and dashboard.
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
- **Prices**: LiteLLM's bundled table, pinned; `model_prices.py` is a dated
  overlay only for served models it lacks, deleted row by row as LiteLLM
  catches up. Cost comes from reported usage (`usage_metadata` first), cache
  writes at the reported TTL, long-context tiers as LiteLLM bills them; each
  record carries `cost_rates` and `cost_basis`; summaries list `price_tables`.
- Resume carries run identity (`RUN_IDENTITY_KEYS`): post-approval calls share
  the run's trace and spend ledger.
- Same-service alerts fold into one threaded incident.
- Console is one origin: `apps/dashboard/proxy.ts` forwards to run-time `API_URL`.
- New artifact fields need a producer→consumer round-trip test.

## Completed or verified work
- Two paid v2 campaigns: NOT_DEMONSTRATED; never quote #70's MTTR.
- Stack, all unpushed except #61: `safe-rollback` (PR #61) → `spend-rails` →
  `frontend-audit` → `dry-run`.
- Dry run (2026-12-18): alert → investigation → runbook-licensed rollback →
  approval → Temporal workflow code → gateway → executor → probe clears, for
  LiteLLM and the anthropic SDK. Only edges are faked: a Messages API under
  httpx/aiohttp/httpx2 that enforces the request contract and simulates
  caching; `FakeApps`; in-memory stores; a virtual clock; sockets refused.
- Act 1 rehearsals 2026-10-18 ($1.19, $1.37): UNRESOLVED (harness bugs fixed).

## Active problem
- PR #61 CI: ruff fails until commit 37ca771 reaches `safe-rollback` (cherry-
  pick conflicts in `tests/conftest.py`: keep `server` and `import pytest`).
  The release-evaluation gate fails closed on protected paths (`executor.py`,
  `model_router.py`) until a real paired eval produces a bundle.
- Restart, scale and env/limits patches lack an observed-state precondition.
- No run grades better than `INCOMPLETE`: `_semantic_criterion` has no judge.
- Free follow-ups: Opus structured calls write cache never read; post-approval
  cost misses the persisted accounting summary; compaction counts cl100k
  without the catalog ratio; the run manifest lacks the price table;
  `create_react_agent` is deprecated; uv.lock's greenlet marker skips macOS
  arm64 (6 local errors in `test_first_run_claim.py`).

## Relevant files
- Rollback: `src/sre_agent/{rollback_binding,executor,mutation_gateway}.py`,
  `services/edge_mcp_servers/mcp_servers/executor_real/{rollout,server}.py`.
- Cost: `src/sre_agent/{spend_guard,model_accounting,model_prices,model_catalog,model_router}.py`.
- Dry run: `tests/test_dry_run_e2e.py`; `server` fixture in `tests/conftest.py`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.

## Verification commands and latest results
- CI env (`DATABASE_URL=postgresql+asyncpg://sentinel:sentinel@localhost:5432/sentinel`,
  `LLM_PROVIDER=anthropic`, `LIVE_BUS_BACKEND=memory`) with
  `.venv/bin/python -m pytest -p no:cacheprovider -q --ignore=tests/integration`
  → 2956 passed, 6 greenlet errors (local only), 2026-12-18.
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes;
  mypy now covers the four cost modules.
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
On the user's word: cherry-pick 37ca771 onto `safe-rollback` and push the
stack. Then roadmap step 4 prep (rebuild executor image, `spend_guard status`,
price the run); the paid run itself needs approval. If spend is not approved,
take step 5 (free). User: hand-label the 25 judge cases.
