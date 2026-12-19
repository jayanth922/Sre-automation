# Project state

## Project objective
Sentinel: a small-scale SRE agent built to production quality — one a senior
SRE would let act on a live cluster. Truthful, tenant-isolated, reproducible
and cost-conscious. Deterministic policy and durable state — not model prose —
control writes, approvals, status transitions and operator-facing claims.

## Current milestone
**Production-quality roadmap** (DECISIONS.md, 2026-10-19): steps 1 safe
actions, 2 spend rails, 3 $0 dry run, 5 burn-rate paging and 6 CI-built
images are done (pushed stack). Open: **4 Act 1 rehearsal 3** (paid) ← now,
then the live demo; 7 judge calibration, replay evals gating CI.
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
- Act 1 rehearsals 2026-10-18 ($1.19, $1.37): UNRESOLVED (harness bugs fixed).

## Active problem
- PR #62 (draft, → `ci-images`): CI green but the release-evaluation and
  quality gates (fail closed until a paired eval bundle exists).
- Codespace `sentinel-rehearsal-r6479vgrgj6254pj` ready except the real
  Anthropic key (Mac `.env` holds a placeholder): release `f10423f` verified,
  k3s + Meridian healthy (error ratio 0), edge MCPs on the k3s kubeconfig,
  spend rails live and **halted**, 0 incidents. $0 probes: executor
  `get_rollout_state` reads revisions [2, 1]; metrics and Loki see checkout.
- No run grades better than `INCOMPLETE`: `_semantic_criterion` has no judge.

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
  → 3137 passed, 6 skipped (no local Postgres), 2026-12-18. Also run
  `pytest -q tests/integration -m integration` (CI does) → 20 passed.
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- `promtool test rules infra/observability/sentinel-slo-rules.test.yaml` →
  SUCCESS, 7 cases; 3 seeded rule mutants caught.
- `tests/test_release_delivery.py` → 53 passed. Live:
  `release.py resolve <sha> --out <file>` → 10 images verified.

## Known blockers or risks
- Budget: no paid run without explicit approval; price first. ≈$16.60 spent.
- FAST (Haiku 4.5) is past its "not sooner than" date; evaluate Haiku 5.5.
  Refresh catalog and prices by 2027-01-17.
- Bound writes: reads work live; writes untested.
- Step-4 batch (free, found at $0), committed locally, unpushed: `3f917c0`
  and `f2ef33b` (`crud.create_cluster` keeps `environment` and
  `approval_ttl_minutes`; `start.sh` sets both `.env` files 0600). Set live
  by hand meanwhile: cluster anthropic + router, production, TTL 30;
  `EXECUTOR_ALLOWED_NAMESPACES=meridian`.
- **The 25-case judge set is lost**: `reports/judge-calibration/` (built
  2026-10-16) lived only on a deleted Codespace; not on the Mac, worktrees,
  stash or `judge-calibration` branch. A rebuild (free) needs grades plus
  `evidence_artifacts` from new runs; locally only one smoke case remains.
- Meridian master's checkout is broken (`4ed89b2`, `7a6e223`); baseline =
  master with both reverted.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`; no `git add -A`.

## Next bounded task
Session task 2026-12-18 (user-approved steps): 1 PR ✅, 2 Codespace (all but
the key), 3 price + STOP for approval, 4 read results + one fix batch,
5 lay out the 25 judge cases for labelling.
**Blocker: no real Anthropic key on the Codespace.** The only one found
is in the Mac's `.env.local-backup-20260910`; using it needs the user's
allow, else they run `scratchpad/set_rehearsal_keys.sh`. Then: verify at $0,
`cs_launch.sh --preflight`, launch. `cs_launch.sh` defaults to harness
approval (`BENCH_AUTO_APPROVE`, stamped `harness_approved`); `APPROVAL=human`
waits for `cs_approve.py`. Step 3: expected $1.50–2.50, ceiling
$3/incident, $20/day (reserved pre-call).
Remote gh needs `set -a; . /workspaces/.codespaces/shared/.env; set +a`.
Follow-ups: Helm `ServiceMonitor`/`PrometheusRule`; `api/v1/slos.py`
multiwindow verdicts; GHCR retention.
