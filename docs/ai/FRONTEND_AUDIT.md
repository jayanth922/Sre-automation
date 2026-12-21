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
| Team | W/H | Pending invitations can't be listed or revoked. The Slack token control duplicates Settings. An org load failure is silent. | Fixed offline on `frontend-audit-batch2`: an admin lists pending invitations and revokes one (row-locked like accept, audited). An org load failure shows its reason. The duplicate Slack control is still open. |
| Settings: tabs, save, Slack, models, discovery, break-glass, remove | W | | |
| Settings: Connections | H | It doesn't check the Kubernetes API (the write path) or the Anthropic key, and a failed check hides its reason. | Fixed offline on `frontend-audit-batch2`: "Kubernetes (writes)" asks the executor, which checks its allow-list and runs SelfSubjectAccessReviews for each write verb in the cluster's namespace. "LLM (agent model)" calls the free `/v1/models` endpoint with the key the runtime would use and says whose key it was. Failures give their reason (with URL credentials masked), and a failed check shows the API's detail. |
| Auth: login, register, setup, accept-invite | W | | |
| Auth: passwords | H | There is no change-password UI (POST /auth/password exists) and no forgot-password flow. The server didn't enforce the 8-character minimum on register or change. | Server minimum fixed. Change-password fixed offline on `frontend-audit-batch2`: the Team page has a "Your account" form (the email in the rail links to it). The route now revokes every refresh session, keeps this browser signed in, refuses a password that hasn't changed, is rate-limited (5 a minute) and is audited. Forgot-password is still open. |

The console still has no approve, acknowledge or resolve buttons, by design: approvals happen in Slack (see DECISIONS.md).

## Open, in priority order
1. Click through batch 2 (`frontend-audit-batch2`) on the Codespace, then open the PR. The executor image changed, so deploy a CI release.
2. Forgot-password needs an email channel, and there is none yet.
3. Minor items: the duplicate Slack token control on Team, analytics gap-fill, the recommendations error detail, the incident transcript error text, and service detail depth.

## Write-flow click-through (2026-12-21, Codespace, `3ce43ac`)
18 of 18 steps pass, with model spend halted throughout ($0). The script and screenshots are in the main checkout under `reports/dashboard-clickthrough-20261221-writes/` (`run.sh` from the Mac).
- **Steps:** connect a second cluster (receiver block, token), save a setting and reload, create an SLO with no metrics behind it (reads "no data for this window · Unknown"), NL query on a configured and an unconfigured cluster, trigger, dedup, removal refused while a job is queued, cancel the job from the Jobs panel, remove the cluster.
- **Bug found and fixed:** removing a cluster that had an incident and a job returned 500. `crud.delete_cluster` relied on the ORM cascade, which deleted incidents before the jobs that point at them and never deleted `agent_audit_logs`. It now deletes children first. A test derives the rule from the model metadata.
