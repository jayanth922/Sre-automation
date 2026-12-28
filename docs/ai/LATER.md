# To do later

Agreed work that is not blocking the final paid run. Remove a line when done.

- **Own SLOs need hand-written PromQL.** Offer a form that builds the query.
- **Refresh model prices** in `model_catalog.py` by 2027-01-17.
- **Check `k8s_api_server` for SSRF** the way the other cluster URLs are checked.
- **Open the pull request after a rollback too.** A runbook may roll back a bad
  release and then open its revert, but once the alert clears Sentinel holds
  back every write, the pull request included.
- **Fix the runbook draft Sentinel writes after a fix.** It gave SEV2 for a SEV-1
  alert, adds "SEVn" as a new choice in the Severity column, shows its code fence
  as text, and promises a stored fix that runbook-only mode never proposes.
- **Let a person ask again after an approval expires.** An unanswered `approve fix`
  retires the plan for good. The incident can only be resolved, and the next alert
  pays for a whole new investigation.
- **Let an answer be given again when it could not be delivered.** If Temporal is
  down when an admin answers a code-fix request, the answer is recorded, never
  reaches the job, and cannot be repeated.
- **Count every approval in the incident page's time bar.** For a code fix it counts only
  the wait for the first approval; the later two fall under "until it was closed".
- **Restart Slack forwarding after an API restart.** An open incident's thread gets no more
  of the investigation's steps. Approval requests for a code fix do not depend on it.

## To confirm after the next deploy

- A code fix's requests and results appear in the Slack thread, once each, in a real run. A
  free test message from the deployed worker did, on 2026-12-28.
- The run list, the incident list and Trends and advice name a code fix's pull request.

- The new migrations and the incident outcome query, on the real Postgres.
- Langfuse links: tested only on mocks; the owner enters the keys on Team.
- Advice, parallel specialists and output stripping: never run on a live model.
- The protected agent files changed on `dashboard-flags` have no benchmark
  evidence yet (at least 80 pairs are needed).
