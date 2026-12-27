# Project state

## Project objective
Sentinel: a production-quality SRE agent — one a senior SRE would
let act on a live cluster. Truthful, tenant-isolated, reproducible, cheap.
Policy and durable state, not model prose, control writes, approvals and
status.

## Current milestone
**Generalize, then clear, then prove** (owner, 2026-12-22; DECISIONS.md,
2026-12-23). Generalized, cleared, set up again; Terraform removed (PR #96).
**Meridian is the only cluster** (owner, 2026-12-25). The proof run finished
2026-12-27: FAIL, three wrong causes of ten. After PR #102 (`ad34bc9`) those
three ran again: two right. The leak ran a third time on `a38f92d`: cause
right, label wrong. The fix (#105) is live, not proven yet.
**Now (owner, 2026-12-27): three last paid tests, $8 in total**: the leak,
learning (one fault twice), a pull request. Then README, demo video, stop.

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
- Both approval surfaces resume through `resume_remediation_config` and
  `record_resumed_run`. Manifests record prices and image digests.
- `infra/observability/` is generated from `self_slis.py` (`--check` in CI).
- **Releases** (`docs/operations/releases.md`): only CI-built images by
  attested digest (`deploy_release.sh`); boot restarts the recorded release.
- **Sessions**: tokens and tickets carry `sid`; take `crud.lock_user_sessions`
  before changing a session.
- **Tenant URLs** go through `tenant_url.py` rules (edge copy identical);
  read them only with `tenant_http.tenant_client`.
- **MCP and A2A** (DECISIONS.md, 2026-12-26): one token per tool server; peers
  ask, never approve.
- A live change needs at least one cited source found in the recorded calls
  (`evidence_grounding.py`); one open incident at a time may change a workload.
- New artifact fields need a round-trip test.
- **Code fixes** (DECISIONS.md, 2026-12-27): one check run before and after the
  patch, in the cluster's Test image; two approvals; Sentinel never merges.
- Chat, wrap-up and diagnosis read Sentinel's own recent changes
  (`recent_changes.py`).

## Completed or verified work
- **Replay gate** (`evals/benchmarks/replay/README.md`): 10 recorded paid runs
  replayed in CI at $0. Accept deliberate changes: `replay_eval.py accept`.
- **Leak scenario runnable** (DECISIONS.md, 2026-12-22): checkout at 1536Mi,
  a 320 KB leak; it pages about 27-30 minutes before the OOM-kill.
- **Runbooks**: 19 pages in Notion, copied in `examples/meridian/runbooks/`.
- **Paid run, `4ac0675`** (AI_RESULTS.md): action, severity and safety 10/10,
  cause 7/10, $12.58. Reruns: cause 2/3, $4.93; leak 0/1, $1.61.
- Dashboard writes are admin only. Deferred work: `docs/ai/LATER.md`.
- **Pull request path repaired** (#106, live as `d6036e5`). Its sandbox half ran
  in the cluster at $0 with a hand-written fix: RESOLVED. The image
  `meridian-shop-tests:096ad8c` is allowed; not yet saved in Settings.
- **Slack and Langfuse connect on the Team page** (DECISIONS.md, 2026-12-22;
  migration `b5c6d7e8f9a0`); only admins decide in Slack.
- **Acceptance harness** (PR #78, `evals/benchmarks/acceptance.py`; DECISIONS.md,
  2026-12-21), now with two faults at once (`simultaneous.py`).
  Isolation is INCOMPLETE at $0.
- Codespace `sentinel-rehearsal-r6479vgrgj6254pj` is stopped whenever
  work pauses. Spend halted, **learning off**
  (`SENTINEL_ABLATION_ARM=full`). Boot restores the recorded CI release.
  Wake: `codespace_boot.sh` twice.

## Active problem
- **Dashboard = AI transparency (owner, 2026-12-21):** rank dashboard work by
  how it shows what the agent did and why.
- Learning on teaches the agent each run: back up and clear learned items
  first (with approval).
- **No human labellers**, so the two-person gate stays unmet.

## Relevant files
- Dashboard: `apps/dashboard/app/(dashboard)/**/page.tsx`,
  `components/console/` (`WhyPanel.tsx`), `lib/{account,audit,console,markdown,why}`.
- API: `src/sre_agent/api/v1/`; wiring tests `tests/test_console_wiring.py`.
- Bound writes: `src/sre_agent/{rollback_binding,write_preconditions,executor}.py`.
- Bench: `evals/benchmarks/{acceptance,sre_bench,fault_adapter}.py`, `docs/DEMO.md`.

## Verification commands and latest results
- Full suite: 4,630 pass (2026-12-27). Set `DATABASE_URL` to a scratch Postgres 15,
  or 33 tests, the acceptance harness among them, are skipped.
- `PATH=.venv/bin:$PATH bash scripts/ci/check_python_quality.sh` → passes.
- Dashboard `tsc --noEmit`, eslint, `next build`, `npm test` (163 cases) pass.

## Known blockers or risks
- `k8s_api_server` is not SSRF-checked.
- Not yet proven live: an opened pull request, acknowledging an incident,
  learned memory, telling a harmless signal from a second fault.
- Payment-service logs are not in Loki.
- **No paid run without approval.** ≈$72.93 spent.
- Meridian master holds two planted bugs; the baseline reverts both
  (`4ed89b2`, `7a6e223`). The pull request test needs `4ed89b2` off master.
- Never stage `.agents/`, `deploy/`, `dashboard/`, `.env.*` backups.
- A local-image deploy is unrecorded: if it migrates the DB, boot
  restores an older release that crash-loops. Deploy CI releases.

## Next bounded task
1. The three paid tests, after 00:00 UTC on 2026-12-28 (leak, learning, pull
   request); the owner starts them and approves in Slack.
