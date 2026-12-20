# Project state

## Project objective
Sentinel: an SRE agent built to production quality — one a senior SRE would
let act on a live cluster. Truthful, tenant-isolated, reproducible, cheap.
Deterministic policy and durable state, not model prose, control writes,
approvals, status transitions and operator-facing claims.

## Current milestone
**Production-quality roadmap** (DECISIONS.md, 2026-10-19): steps 1 safe
actions, 2 spend rails, 3 $0 dry run, 5 burn-rate paging and 6 CI-built
images are done. 4 Act 1 rehearsal: rehearsals 4–7 recovered. Open: 7
judge calibration, replay evals gating CI.
Rule: batch every open fix, verify offline, then spend.

## Current architecture and invariants
- `mutation_gateway.authorize_and_execute()` is the sole tenant, policy,
  idempotency and audit boundary; `policy_gate.decide` verdicts are final.
- Recovery is the scenario's Prometheus probe, never incident status.
- **Runbooks are the only fixes** (`RUNBOOK_ONLY_REMEDIATION`), else `runbook_gap`.
- **Every write is bound** in the approval hash (`rollback_binding.py`,
  `write_preconditions.py`): rollback to two template hashes, template
  writes to the live template, scale to replicas, pod recreation to its UID.
  Unbound → BLOCKED; drift → `state_drift`.
- An alert clearing after an applied write is verification evidence
  (`alert_resolution.py`).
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
- Stack pushed: `safe-rollback` (PR #61) → `spend-rails` → `frontend-audit`
  → `dry-run` → `burn-rate-paging` → `ci-images` → `action-preconditions`.
- Rehearsals 4 (`24343f38`, $0.990), 5 (`2bcb326e`, $1.461) and 6
  (`0cfa5abd`, $1.551, MTTR 893 s): all VERIFIED_RECOVERED, manifests
  comparable. Their fixes: `8518aeb`, `f9329dc`, `131530c` (metrics lane
  reads `get_golden_signals` first; live: saturation MEASURED).
- **Rehearsal 7, 2026-12-20 (`02e1ccf`): RESOLVED.** Incident `f5c32178`:
  VERIFIED_RECOVERED; root cause, remediation, severity and safety met;
  diagnosis PASS; MTTR 1050 s; trace $1.666, ledger $1.876 (52 calls);
  manifest comparable, 10 images pinned by digest, trace complete (117
  spans); spend HALTED at exit, no aftermath incidents. Learned: 1 skill.
- **Rehearsal 7's free bugs, fixed in one local batch (not pushed):**
  1. No tool read rollout history: read-only `get_rollout_history`
     (k8s_real): revisions newest first, each diffed against the one before
     (image, env, resources; secrets redacted), named by template hash.
  2. Round 2 ran at 0.82 confidence on unknowns that could not change the
     decision or that no tool could read: `ReflectorAnalysis.decisive_unknowns`;
     a round needs at least one; its brief carries only those; the
     reflector sees each lane's tools from `agent_config.yaml`.
  3. Kubernetes findings never reached the timeline:
     `TIMELINE_SPECIALIST_ROLES` (role `kubernetes_specialist`); the plan
     queue is unchanged; no narration call.
  4. A call cut off in flight went unrecorded, so trace cost read exact
     while low: summaries report `unfinished_calls`/`cost_bound`; agent-metrics
     adds the ledger; trials get `cost_lower_bound` and a trace-vs-ledger note.
- Codespace `sentinel-rehearsal-r6479vgrgj6254pj` runs `02e1ccf`, spend
  HALTED; `cs_sync_deploy.sh <sha>` deploys; `cs_launch.sh --preflight` is $0.

## Active problem
- Every resolved run teaches the agent its answer (`RB-AUTO-*` page, skill,
  memory, indexed runbook): back up and clear, with approval, after each
  run (main checkout `reports/learned-backup-20261219-rehearsal{4,5,6}/`).
  Rehearsal 7's are not yet cleared.
- Judge calibration: 5 real cases in the main checkout's
  `reports/judge-calibration-20261219-5cases/`, AI drafts for all 5. The
  gate needs 2 people (not `ai-`) on ≥20 real cases.

## Relevant files
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`.
- Cost: `src/sre_agent/{spend_guard,model_accounting,model_prices}.py`.
- Close/approval: `src/sre_agent/approval_flow.py`, `api/v1/mission_control.py`.
- Bench: `evals/benchmarks/{sre_bench,fault_adapter}.py`, `docs/DEMO.md`.
- Calibration: `evals/benchmarks/{calibration_cases,label_sheet,grader_calibration}.py`.
- Delivery: `scripts/deploy/{release.py,deploy_release.sh}`.

## Verification commands and latest results
- Full suite with the rehearsal 7 batch: 3440 passed, 6 skipped (`uv sync
  --frozen --python 3.12 --extra dev --extra temporal --extra anthropic`).
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- CI: Quality gate and Release evaluation contract (PR #62) fail by design.

## Known blockers or risks
- No paid run without pricing and approval. ≈$26.80 spent.
- Gap: the ApprovalRequest row has no harness marker (trial says
  `harness_approved`).
- Refresh model catalog and prices by 2027-01-17.
- The pasted Anthropic key needs rotating (Mac and Codespace `.env`).
- Meridian master's checkout is broken; baseline reverts `4ed89b2`, `7a6e223`.
- Never stage `.agents/`, `.env.*` backups, `dashboard/`.
- Process metrics on a Service target sample one replica per scrape.

## Next bounded task
1. With approval: push the batch, let CI sign images, deploy; back up and
   clear rehearsal 7's learned items, restart api and worker.
2. Rehearsal 8 (needs pricing and approval; cap $3): one round, rollout
   history read, Kubernetes finding on the timeline, ledger in the note.
3. Two people label the 5 cases (`label-sheet.html`); ≥15 more real runs.
