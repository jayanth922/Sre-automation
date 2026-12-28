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

## To confirm after the next deploy

- The new migrations and the incident outcome query, on the real Postgres.
- Langfuse links: tested only on mocks; the owner enters the keys on Team.
- Advice, parallel specialists and output stripping: never run on a live model.
- The protected agent files changed on `dashboard-flags` have no benchmark
  evidence yet (at least 80 pairs are needed).
