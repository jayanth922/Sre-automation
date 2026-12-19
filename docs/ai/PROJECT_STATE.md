# Project state

## Project objective
Sentinel: a small-scale SRE agent built to production quality — one a senior
SRE would let act on a live cluster. Truthful, tenant-isolated, reproducible
and cost-conscious. Deterministic policy and durable state — not model prose —
control writes, approvals, status transitions and operator-facing claims.

## Current milestone
**Production-quality roadmap** (DECISIONS.md, 2026-10-19): steps 1 safe
actions, 2 spend rails, 3 $0 dry run, 5 burn-rate paging and 6 CI-built
images are done (pushed stack). 4 Act 1 rehearsal: rehearsal 4 RESOLVED on
`ad53779`. Open: 7 judge calibration, replay evals gating CI.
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
- An applied write moves the incident to `remediation_in_progress` inside
  the gateway's incident lock; an alert that clears then is evidence for
  verification, not an external close (`alert_resolution.py`).
- `SCOPED_TIME_ARGUMENTS` (`namespace_scope.py`) marks the time arguments the
  scope check needs as required in the model's tool schema.
- **Spend rails** (`spend_guard.py`): reserve the worst case against Redis
  ledgers ($3 incident, $20 day); Redis down → refuse. Kill switch:
  `uv run python -m sre_agent.spend_guard halt --reason R|resume|status`.
- **Models/prices** (`model_catalog.py`, `model_prices.py`): retired id →
  successor; cost is usage as billed.
- Both approval surfaces resume through `resume_remediation_config` and
  `record_resumed_run`. Manifests record prices and image digests.
- Checkpoints rebuild only `agent_state` models.
- `infra/observability/` is generated from `self_slis.py` (`--check` in CI).
- **Releases** (`docs/operations/releases.md`): only CI-built images by
  attested digest (`deploy_release.sh`); boot restarts the recorded release.
- New artifact fields need a round-trip test.
- `wrap_untrusted` cuts at 6,000 chars (`max_len=None` skips).

## Completed or verified work
- Stack pushed: `safe-rollback` (PR #61) → `spend-rails` → `frontend-audit`
  → `dry-run` → `burn-rate-paging` → `ci-images` → `action-preconditions`.
- Rehearsal 2 (`e034136`): RESOLVED, $1.357.
- Rehearsal 3 (`4408514`): UNRESOLVED, $1.478; its bugs fixed in `0b13dc3`.
- **Rehearsal 4, 2026-12-19 (`ad53779`): RESOLVED.** Incident `24343f38`:
  oracle VERIFIED_RECOVERED, MTTR 968 s, $0.990 (34 calls), manifest
  comparable, 11 images pinned by digest. Harness approval, n=1. The bound
  rollback (rev 9→8) ran at 09:58:38Z; error ratio 0.61→0.0, alert cleared
  10:04:00Z, verification RESOLVED, all before the 10:04:34Z teardown (its
  "Marked resolved by a human" row is the bench). The judge grade reads
  INCOMPLETE by design (no calibrated judge).
- Rehearsal 4's free bugs, fixed in `712941a` (deployed, no paid run yet):
  our own clear ran the external-clear side effects; refused `get_metric`/`list_commits` calls without time cost
  turns; refusals logged as "Real tool failure"; `affected_services` evidence
  recorded twice.
- 9 Notion runbooks. `cs_launch.sh --preflight` is the $0 check.
- `712941a` is deployed on Codespace `sentinel-rehearsal-r6479vgrgj6254pj`,
  spend HALTED. Deploy with `cs_sync_deploy.sh <sha>`: it also syncs the
  benchmark's checkout.

## Active problem
- Every resolved run teaches the agent its answer (Notion `RB-AUTO-*` page,
  skill, incident memory, indexed runbook). Rehearsal 4's were backed up to
  the main checkout's `reports/learned-backup-20261219-rehearsal4/` and
  deleted. Clear them, with approval, after every run.
- PR #62 (draft): the release-evaluation contract blocks by design (needs
  ≥80 paid eval pairs).
- Judge calibration: 5 real cases in the main checkout's
  `reports/judge-calibration-20261219-5cases/` (same blind key as the 3-case
  set, ids kept). AI drafts for 3; `case-c771b724` (rehearsal 3) and
  `case-48c32555` (rehearsal 4) unlabelled. The gate needs 2 people (not
  `ai-`) on ≥20 real cases. Raw evidence: `reports/rehearsal-evidence-20261219/`.

## Relevant files
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`,
  `executor_real/{rollout,preconditions,server}.py`.
- Cost: `src/sre_agent/{spend_guard,model_accounting,model_prices,model_catalog,model_router}.py`.
- Runbooks: `src/sre_agent/runbook_authority.py`, `runbooks_notion/server.py`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.
- Calibration: `evals/benchmarks/{calibration_cases,label_sheet,grader_calibration}.py`.
- Delivery: `scripts/deploy/{release.py,deploy_release.sh}`.

## Verification commands and latest results
- Full suite in CI's env: 3352 passed, 6 skipped (`uv sync --frozen --python
  3.12 --extra dev --extra temporal --extra anthropic`).
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- CI: 2 checks fail by design (Quality gate, Release evaluation contract).

## Known blockers or risks
- No paid run without pricing and approval. ≈$21.75 spent.
- FAST (Haiku 4.5) is past its "not sooner than" date; evaluate Haiku 5.5.
  Refresh catalog and prices by 2027-01-17.
- The pasted Anthropic key needs rotating (Mac and Codespace `.env`).
- Meridian master's checkout is broken; baseline reverts `4ed89b2`, `7a6e223`.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`.
- Gap: no tool reads rollout history.

## Next bounded task
1. A further paid run is optional (≈$1–1.5, $3 cap) and needs new approval.
2. Draft `ai-` labels for the two new cases from `judge-view.jsonl` (each
   ≈40k tokens: use a fresh session) into its `ai-labels-*.jsonl`. ≥15 more
   real runs needed.
Remote gh: `set -a; . /workspaces/.codespaces/shared/.env; set +a`.
