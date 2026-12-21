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
| Jobs | W | Minor wording on the running count. | Open (minor) |
| Team | W/H | Pending invitations can't be listed or revoked. The Slack token control duplicates Settings. An org load failure is silent. | Open |
| Settings: tabs, save, Slack, models, discovery, break-glass, remove | W | | |
| Settings: Connections | H | It doesn't check the Kubernetes API (the write path) or the Anthropic key, and a failed check hides its reason. | Open |
| Auth: login, register, setup, accept-invite | W | | |
| Auth: passwords | H | There is no change-password UI (POST /auth/password exists) and no forgot-password flow. The server didn't enforce the 8-character minimum on register or change. | Server minimum fixed. The UI is open. |

The console still has no approve, acknowledge or resolve buttons, by design: approvals happen in Slack (see DECISIONS.md).

## Open, in priority order
1. Settings → Connections: add Kubernetes API and LLM key rows, and show the failure reason.
2. A change-password form, using the existing `POST /auth/password`.
3. Team: list and revoke pending invitations.
4. Minor items: analytics gap-fill, the recommendations error detail, the incident transcript error text, and service detail depth.
5. Extend `clickthrough.py` to the write flows (trigger, settings save, NL query, connect second cluster) and re-run on the Codespace.
