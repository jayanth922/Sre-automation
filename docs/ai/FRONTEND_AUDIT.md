# Frontend functional audit (2026-12-21)

Every control and data view on the dashboard's 19 pages was traced from the page through its API route to the backend. The screenshots are in the main checkout at `reports/dashboard-clickthrough-20261220/` (gitignored).

Each finding is classed as:
- **W** works end to end.
- **H** half-built: it works, but part of the job is missing.
- **F** fake: it shows something the data doesn't support.
- **D** dead: nothing feeds it.

The fixes are on branch `frontend-audit-fixes`.

| Page / control | Class | Finding | Status |
|---|---|---|---|
| Root: create cluster and token | W | | |
| Root: second cluster | H | With one cluster the page auto-redirects into it. The picker had no connect button, and the rail's "Switch cluster" looped back. | Fixed: `/?pick=1` plus "Connect another cluster" |
| Root: token screen | H | It gave no webhook URL and no Alertmanager config. | Fixed: URL plus receiver block, with a Watchdog note |
| Rail: status square | H/F | The square is red for anything but online. A quiet API-mode cluster drifts to "offline", and nothing said why. | Fixed: a status line under the pill ("offline · last signal from alertmanager 3h ago") |
| Overview: signals, budgets, incidents | F | A failed fetch showed as empty, "all clear" or a 100% budget. | Fixed: per-section failure notes, "—" for unknown, MTTR "nothing resolved yet" |
| Incidents: list and trigger | W | | |
| Incidents: trigger backend | F | An enqueue failure was logged and returned 200 "Investigation started". A retry hit the dedup check and still queued nothing. | Fixed: 503 with a retry hint. The dedup path queues if the incident never had a job. |
| Incident detail: origin and gate | F | It hardcoded "opened by telemetry, not by hand" and "dry-run verified". | Fixed: no origin claim; the gate line shows the act report's summary |
| Incident detail: decision evidence | H | Verdicts, bindings, the probe and run cost reached the browser and were not drawn (transparency audit below). | Fixed (PR #66, merged): a "Why this happened" panel. Clicked through at `5cf516f` (12 checks, 0 issues). |
| Incident detail: source tags | H | The tags are regex heuristics, and a transcript failure reads "Incident not found". | Open (minor) |
| Services: list and detail | H | A generic "unreachable" message hid the backend's 503 reason. Detail repeats the 4 numbers, and related incidents are substring matches. | Fixed: error detail shown. The detail-page depth is open. |
| Runbooks | W | | |
| Audit | H | It showed time without a date, raw JSON details and no incident link, and was capped at 50. | Fixed: date and time, parsed gate/mode/approval, incident link, "full record", paging to 500 |
| SLOs: error budget | F | The budget came from the instantaneous value, not the window. No data read as a full budget. | Fixed: the backend averages over the window with coverage %. Null means unmeasured and the UI shows "Unknown". |
| Analytics | W | Weeks are not gap-filled, and the recommendations error ignores the detail. | Open (minor) |
| Insights: health stream sections | D | Nothing publishes `cluster_health` since the pull monitor was removed (2881989). | Fixed: sections removed |
| Insights: NL query | F | The templates were hardcoded to the demo app's metric names. | Fixed: built from the cluster's metrics profile, results shown as a table |
| Jobs | W | The header said "one still running" for any queued or running job. | Fixed: counts queued and running separately. |
| Team | W/H | Pending invitations can't be listed or revoked. The Slack token control duplicates Settings. An org load failure is silent. | Fixed (PR #65, merged), clicked through: an admin lists pending invitations and revokes one (row-locked like accept, audited). An org load failure shows its reason. The duplicate Slack control is still open. |
| Settings: tabs, save, Slack, models, discovery, break-glass, remove | W | | |
| Settings: Connections | H | It doesn't check the Kubernetes API (the write path) or the Anthropic key, and a failed check hides its reason. | Fixed (PR #65, merged), clicked through: "Kubernetes (writes)" asks the executor, which checks its allow-list and runs SelfSubjectAccessReviews for each write verb in the cluster's namespace. "LLM (agent model)" calls the free `/v1/models` endpoint with the key the runtime would use and says whose key it was. Failures give their reason (with URL credentials masked), and a failed check shows the API's detail. |
| Auth: login, register, setup, accept-invite | W | | |
| Auth: passwords | H | There is no change-password UI (POST /auth/password exists) and no forgot-password flow. The server didn't enforce the 8-character minimum on register or change. | Server minimum fixed. Change-password fixed (PR #65, merged), clicked through: the Team page has a "Your account" form (the email in the rail links to it). The route now revokes every refresh session, keeps this browser signed in, refuses a password that hasn't changed, is rate-limited (5 a minute) and is audited. Access tokens are not bound to a session, so another session ends at its next refresh (a reload, or 15 minutes at most); the copy says so. Forgot-password is still open. |

The console still has no approve, acknowledge or resolve buttons, by design: approvals happen in Slack (see DECISIONS.md).

## Open, in priority order
1. PR #66 (the "Why this happened" panel) is merged (master `4841455`) and clicked through; PR #67 (`original_value` in the act report) is merged (master `6ce59fa`); PR #68 (the wrong-key fix, item 2) is merged (master `38a1cf4`) and confirmed on the Codespace. Real data did not reach four paths: the live-graph source, calibrated probabilities, unbound writes and runbook gaps (see the click-through below). PR #65 is merged (master `6c1dad8`).
2. **Wrong-key bug: fixed (PR #68) and confirmed on the Codespace at CI release `38a1cf4` (2026-12-22, $0, spend halted).** Of 43 incidents, 25 hold `values.metadata.act_report` and 0 a top-level copy. All 25 timeline `act` reports equal the checkpoint copy exactly, and the panel's tag reads "from the act step's record (timeline), bindings from live graph state". The plan and unconfirmed labels never arose (no paused run, no failed act step), so only unit tests cover them. Results are in the main checkout under `reports/dashboard-statuscheck-20261222/`. The panel and page read `/status` `values.act_report`, which no writer sets (every writer nests it under `metadata`: `graph_builder.py:208-211` approval_prepare, `1247-1250` act_gate), and the test fixture built the same wrong shape. Now one report feeds the whole page, chosen by `reportSource`:
   1. the timeline's `act` event (the act step's own record), unless a newer `approval` event marks a later run;
   2. else graph state's `values.metadata.act_report`, labelled as a plan when the run is paused or the act step is running, and as unconfirmed otherwise (act_gate leaves the plan there if it fails);
   3. else the `approval` event's plan.

   For a plan, the probe says "no probe yet" instead of claiming no write ran. A null `original_value` reads "Not taken"; a report with no `original_value` field reads "Not recorded".
3. Backend gaps the panel names rather than fills:
   - **Approval binding: done, PR #70 (merged, master `c2716fa`).** `GET /incidents/{id}/approvals` (`mission_control.list_incident_approvals`) reads `approval_requests`, scoped like the approve route (incident, cluster, caller's org; the approver is named only from that org), newest first. It returns `action_hash`, the stored `status` and an `effective_status` (a pending row past `expires_at` reads expired, since nothing sweeps it), the approver, and the requested, decided and expiry times. The panel's Approval card shows each request and marks the one the run names: the act report's `approval` (act_gate copies it in only on a hash match), else graph state's `pending_approval` (`metadata.approval` is never cleared, so it only confirms), else the latest `approval` event. It warns on a hash mismatch, and on a named request with no record. Chosen over durable recorders because the data was already durable: no migration and no protected path.
   - **Run figures after a restart: fixed on branch `durable-trace-recorders` (2026-12-21, offline-verified).** The recorders stay in memory, but every run already saved both summaries on its job row when it ended or paused for approval (`result`, `agent_runtime.py:2184-2186`, with the resumed half folded in by `approval_flow.fold_resumed_run`), or on failure (`last_error`). `/agent-metrics` now serves the live recorders while they hold the incident's root trace, else the newest saved summary among the incident's 20 newest jobs, and says which in `evidence_source` (`live_recorder`, `job_record` with the job, column, times, accounting scope and how many newer jobs saved none, or `none`). A run split at approval by a restart returns its second half as `after_approval`. The panel's new "Figures from" row names the source, and the cost, tokens and calls add the two halves of a split run. Rebuilding the recorders from the JSONL was rejected: the incident→root-trace index is memory-only (`trace_evidence.py:371-381`), model accounting is one shared, unbounded file (`model_accounting.py:84-89`), and the release gate relies on the completeness summary. The fix reads what the run computed while it still held every record. No migration, no protected path. Node telemetry (`nodes`, `total_runs`) is still in memory; the panel does not show it.
   - The error-rate fallback probe takes no reading before the write (adding one needs `graph_builder.py`).
4. Sign other sessions out at once on a password change (and on logout): bind access tokens to their refresh family and check it in `get_current_user_and_org`.
5. Demoted under the AI-transparency direction, with item 4: forgot-password (no email channel yet), and minor items: a refresh from a session revoked by a password change answers "reuse detected" (its family is already revoked, so nothing breaks, but the reason is wrong); every signed-out page (/login, /accept-invite) logs a 401 from the boot refresh; the live stream retries a ws-ticket once after sign-out (2 s idle grace); the duplicate Slack token control on Team, analytics gap-fill, the recommendations error detail, the incident transcript error text, and service detail depth.

## Transparency audit: incident page (2026-12-21, code reading at `fc15324`)
Question: for each record of what the agent did and why, where is it stored, which route returns it, and what does the incident page draw from it? Most of the evidence already reaches the browser and is dropped there.

| Record | Stored in | Returned by | Incident page shows |
|---|---|---|---|
| Policy verdict per action: `decision`, `reason`, `calibrated_action_probability` vs `minimum_autonomy_probability`, `reversibility`; plan `severity`, `severity_rationale`, `severity_evidence`, `unknown_telemetry` | graph state `metadata.act_report`; the `act` timeline event's `payload.act_report`; a `policy` span in the run trace | `/status` (`values.metadata.act_report`), `/transcript` (the `act` and `approval` events) | Why panel: per action the decision, reason, calibrated probability against its threshold (or why there is none), reversibility and command; plan decision and severity with its rationale. `severity_evidence` is not drawn. |
| Write binding and preconditions: per write, bound or the reason it was left unbound, plus the observed pod (owner, phase, node, `observed_at`) | graph state `metadata.write_preconditions`; the binding inside each plan action's parameters | `/status` (`values`) | Why panel: bound (what it was bound to: templates, replicas or pod UID, owner, `observed_at`), unbound with the reason, or no binding |
| Approval binding: `action_hash`, status, approver, decided and expires times | `approval_requests` | `GET /incidents/{id}/approvals` (branch `approval-binding-route`); the approve route checks the submitted hash against the stored one | Why panel, Approval card: per request the status (a pending one past its window reads expired), plan hash, approver, requested, expires and closed times; marks the request the run names and how it is bound |
| Recovery probe: `status`, `original_value`, `current_value`, `threshold`, `improvement_pct`, `detail` | `act_report.verification`; a `verification` span | `/status` | Why panel: before, after, threshold, improvement, detail and query. `verify_live` dropped `original_value` until PR #67; reports written before it read "Not recorded", a null reading "Not taken". On the alert path it is 1.0 (the alert was firing); the error-rate fallback takes no reading before the write, so it is null |
| Run manifest: models, prices, image digests, code SHA, prompts, fallback chain, router flags, `comparable` and its reasons, `manifest_sha256` | `run_manifests` | `/clusters/{id}/jobs/{job}/manifest`, `.../compare/{other}` | Why panel: SHA, comparable and its reasons, code SHA, models by route, read from `/clusters/{id}/jobs` (the only incident→job map). The SHA links to `/jobs?job=`, which opens that job's comparison. |
| Cost and trace completeness: `cost_usd`, `tokens`, `model_accounting`, `spend_ledger`, `spans`, `trace_completeness` and its reasons | in-process recorders while they hold the run; after a restart, the summaries the run saved on its job row (`jobs.result`, or `jobs.last_error` for a failed run) | `/agent-metrics` (`evidence_source` says which) | Why panel: where the figures come from, model calls, trace cost (exact or a floor, with its pricing source; both halves of a run split at approval), spend ledger, tokens, fallbacks, completeness with each reason in words and its code. Nothing saved and nothing live is explained, not drawn as $0. |
| Specialist message traces | `evidence_artifacts` (hashed, size-capped payloads) | no route; `load_evidence_artifact` has no caller | nothing |

Not stored anywhere the page can reach: hypotheses and their ranking (no `hypothes` match on any dashboard page), router decisions per call beyond the manifest's flags, and learning outcomes (verified_learning, skill_store, runbook_gap). Those need backend work first.

Built on `incident-why-panel` (frontend only, no protected path): `lib/why.ts` turns `/status`, `/agent-metrics` and the job list into fields that each hold a value or the reason it is missing, and `components/console/WhyPanel.tsx` draws them above the timeline. The live graph's act report wins; with graph state gone the timeline's `act` event (written after the probe) stands in, and the panel names its source. Tests: `lib/why.test.ts` (24 node:test cases, `npm test`, a new CI step) and 4 wiring tests in `tests/test_console_wiring.py`.

## Why-panel click-through (2026-12-21, Codespace, CI release `5cf516f`)
12 of 12 checks pass, with model spend halted ($0). The kit is read-only (GET routes and page views); it and the screenshots are in the main checkout under `reports/dashboard-clickthrough-20261221-why/` (`run.sh` from the Mac). For each check, the expected values come from the API, computed independently of `lib/why.ts`.
- **Data:** 43 incidents and 43 jobs. 25 have an act report and 18 do not. Of the act reports, 18 have a bound write, 17 an approval hold, 17 a probe and 1 a blocked action. None has an unbound write or a runbook gap.
- **Panel:** one incident of each kind. Every check matches: one card per action, the decision and bound/unbound badges, the probe or why there is none, the manifest link, and the in-memory-recorder explanation instead of $0. No field is drawn blank.
- **Deep link:** "compare in Jobs" opens the job with its manifest, scrolled into view, and the comparison returns 200. An unknown `?job=` says it is not in the list.
- **Found on real data:**
  - Every act report came from the timeline. `/status` held none for any incident. Read from the code afterwards, the cause is the key, not lost state: the checkpoint is durable Postgres and keeps the report at `values.metadata.act_report`, where the panel did not look (open item 2). Fixed by PR #68 and confirmed at `38a1cf4`.
  - No action had a calibrated probability, so the panel showed the reason (no calibration artifact) for each.
  - With no act report, the probe card claimed "nothing was written to the cluster". It now says there is no record to judge by (fixed after the run, with a test; not re-clicked).

## Batch-2 click-through (2026-12-21, Codespace, CI release `9727591`)
20 of 20 functional checks pass in run 2, with model spend halted throughout ($0). The kit and screenshots are in the main checkout under `reports/dashboard-clickthrough-20261221-batch2/`. Run 1's invite steps failed on the script's `.test` address, which email-validator refuses.
- **Connections:** "Kubernetes (writes)" OK (meridian is allow-listed; all five write verbs allowed). "LLM (agent model)" OK on the server's key. Loki fails with its reason.
- **Password:** a wrong current password and an unchanged one are refused with their reasons. A real change keeps this session, signs the second one out on reload, refuses the old password and accepts the new one. The original was restored. Audit rows were written.
- **Invitations:** create, listed as pending (no token in the API), revoke (204, audited), and the link is then refused with "Invitation revoked".
- **After the run:** the success copy was corrected to the real behavior (other sessions end at their next refresh) and now shows the server's message. Tests pass; that copy change is not clicked through.

## Write-flow click-through (2026-12-21, Codespace, `3ce43ac`)
18 of 18 steps pass, with model spend halted throughout ($0). The script and screenshots are in the main checkout under `reports/dashboard-clickthrough-20261221-writes/` (`run.sh` from the Mac).
- **Steps:** connect a second cluster (receiver block, token), save a setting and reload, create an SLO with no metrics behind it (reads "no data for this window · Unknown"), NL query on a configured and an unconfigured cluster, trigger, dedup, removal refused while a job is queued, cancel the job from the Jobs panel, remove the cluster.
- **Bug found and fixed:** removing a cluster that had an incident and a job returned 500. `crud.delete_cluster` relied on the ORM cascade, which deleted incidents before the jobs that point at them and never deleted `agent_audit_logs`. It now deletes children first. A test derives the rule from the model metadata.
