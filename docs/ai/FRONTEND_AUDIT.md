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
| Incident detail: source tags | H | The tags are regex heuristics, and a transcript failure reads "Incident not found". | Open (minor) |
| Services: list and detail | H | A generic "unreachable" message hid the backend's 503 reason. Detail repeats the 4 numbers, and related incidents are substring matches. | Fixed: error detail shown. The detail-page depth is open. |
| Runbooks | W | | |
| Audit | H | It showed time without a date, raw JSON details and no incident link, and was capped at 50. | Fixed: date and time, parsed gate/mode/approval, incident link, "full record", paging to 500 |
| SLOs: error budget | F | The budget came from the instantaneous value, not the window. No data read as a full budget. | Fixed: the backend averages over the window with coverage %. Null means unmeasured and the UI shows "Unknown". |
| Analytics | W | Weeks are not gap-filled, and the recommendations error ignores the detail. | Open (minor) |
| Insights: health stream sections | D | Nothing publishes `cluster_health` since the pull monitor was removed (2881989). | Fixed: sections removed |
| Insights: NL query | F | The templates were hardcoded to the demo app's metric names. | Fixed: built from the cluster's metrics profile, results shown as a table |
| Jobs | W | The header said "one still running" for any queued or running job. | Fixed: counts queued and running separately. |
| Team | W/H | Pending invitations can't be listed or revoked. The Slack token control duplicates Settings. An org load failure is silent. | Fixed on `frontend-audit-batch2`, clicked through: an admin lists pending invitations and revokes one (row-locked like accept, audited). An org load failure shows its reason. The duplicate Slack control is still open. |
| Settings: tabs, save, Slack, models, discovery, break-glass, remove | W | | |
| Settings: Connections | H | It doesn't check the Kubernetes API (the write path) or the Anthropic key, and a failed check hides its reason. | Fixed on `frontend-audit-batch2`, clicked through: "Kubernetes (writes)" asks the executor, which checks its allow-list and runs SelfSubjectAccessReviews for each write verb in the cluster's namespace. "LLM (agent model)" calls the free `/v1/models` endpoint with the key the runtime would use and says whose key it was. Failures give their reason (with URL credentials masked), and a failed check shows the API's detail. |
| Auth: login, register, setup, accept-invite | W | | |
| Auth: passwords | H | There is no change-password UI (POST /auth/password exists) and no forgot-password flow. The server didn't enforce the 8-character minimum on register or change. | Server minimum fixed. Change-password fixed on `frontend-audit-batch2`, clicked through: the Team page has a "Your account" form (the email in the rail links to it). The route now revokes every refresh session, keeps this browser signed in, refuses a password that hasn't changed, is rate-limited (5 a minute) and is audited. Access tokens are not bound to a session, so another session ends at its next refresh (a reload, or 15 minutes at most); the copy says so. Forgot-password is still open. |

The console still has no approve, acknowledge or resolve buttons, by design: approvals happen in Slack (see DECISIONS.md).

## Open, in priority order
1. PR #65 (`frontend-audit-batch2`) is open. The release-evaluation gate blocks it, with "protected prompt/model/tool change lacks release evidence" (category `tool`), because the PR changes `executor_real/server.py` (adding `executor_health`, which only the operator connections check calls). The gate fails closed until a real paired evaluation produces a candidate bundle. PR #62 merged with the same failure, and master has no branch protection. Whether to merge with the gate failing or run the paid evaluation is the user's decision.
2. Incident-page transparency, from the audit below: show why each write was allowed, the recovery probe's before and after readings, and the run's manifest, cost and trace completeness.
3. Sign other sessions out at once on a password change (and on logout): bind access tokens to their refresh family and check it in `get_current_user_and_org`.
4. Demoted under the AI-transparency direction, with item 3: forgot-password (no email channel yet), and minor items: a refresh from a session revoked by a password change answers "reuse detected" (its family is already revoked, so nothing breaks, but the reason is wrong); every signed-out page (/login, /accept-invite) logs a 401 from the boot refresh; the live stream retries a ws-ticket once after sign-out (2 s idle grace); the duplicate Slack token control on Team, analytics gap-fill, the recommendations error detail, the incident transcript error text, and service detail depth.

## Transparency audit: incident page (2026-12-21, code reading at `fc15324`)
Question: for each record of what the agent did and why, where is it stored, which route returns it, and what does the incident page draw from it? Most of the evidence already reaches the browser and is dropped there.

| Record | Stored in | Returned by | Incident page shows |
|---|---|---|---|
| Policy verdict per action: `decision`, `reason`, `calibrated_action_probability` vs `minimum_autonomy_probability`, `reversibility`; plan `severity`, `severity_rationale`, `severity_evidence`, `unknown_telemetry` | graph state `act_report`; the `act` timeline event's `payload.act_report`; a `policy` span in the run trace | `/status` (`values.act_report`), `/transcript` | action type, target, command, and EXECUTED or MANUAL_REQUIRED. None of the fields that explain the decision. |
| Write binding and preconditions: per write, bound or the reason it was left unbound, plus the observed pod (owner, phase, node, `observed_at`) | graph state `metadata.write_preconditions`; the binding inside each plan action's parameters | `/status` (`values`) | nothing |
| Approval binding: `action_hash`, status, approver, decided and expires times | `approval_requests` | the approval route checks the submitted hash against the stored one | typed in the page, rendered nowhere in the dashboard |
| Recovery probe: `status`, `original_value`, `current_value`, `threshold`, `improvement_pct`, `detail` | `act_report.verification`; a `verification` span | `/status` | everything except `original_value`, so the before reading is missing |
| Run manifest: models, prices, image digests, code SHA, prompts, fallback chain, router flags, `comparable` and its reasons, `manifest_sha256` | `run_manifests` | `/clusters/{id}/jobs/{job}/manifest`, `.../compare/{other}` | nothing; the Jobs page shows the SHA and the comparison, and the incident page has no link to it |
| Cost and trace completeness: `cost_usd`, `tokens`, `model_accounting`, `spend_ledger`, `spans`, `trace_completeness` and its reasons | in-process recorders and the per-run trace file (`TRACE_EVIDENCE_PATH`, default under `reports/`) | `/agent-metrics` | node runs, node time, errors. Cost, tokens, the spend ledger and completeness are returned and not drawn. |
| Specialist message traces | `evidence_artifacts` (hashed, size-capped payloads) | no route; `load_evidence_artifact` has no caller | nothing |

Not stored anywhere the page can reach: hypotheses and their ranking (no `hypothes` match on any dashboard page), router decisions per call beyond the manifest's flags, and learning outcomes (verified_learning, skill_store, runbook_gap). Those need backend work first.

Suggested first slice (frontend only, no protected path): a "Why this happened" panel on the incident page, fed by `/status` and `/agent-metrics`. It would show, per action, the verdict with its reason, the probability against its threshold, reversibility and binding (or the reason it is unbound), and the probe's before, after and threshold. Under that sits a run strip: manifest SHA linking to the Jobs comparison, models, cost and tokens against the spend ledger, and trace completeness with its reasons. When a field is absent, the panel says so rather than hiding it.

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
