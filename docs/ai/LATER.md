# To do later

Agreed work that is not blocking the final paid run. Remove a line when done.

- **Keep 30 days of metrics** (meridian-shop, `k8s/monitoring/prometheus.yaml`).
  Prometheus stores data in an `emptyDir`, so replacing its pod loses the
  history, and no retention is set, so it would keep 15 days at most. Needs a
  persistent volume and `--storage.tsdb.retention.time=31d`. Until then the
  dashboard says "Too little history" instead of judging a 30-day budget.
- **Own SLOs need hand-written PromQL.** Offer a form that builds the query.
- **Refresh model prices** in `model_catalog.py` by 2027-01-17.
- **Check `k8s_api_server` for SSRF** the way the other cluster URLs are checked.

## To confirm after the next deploy

- The new migrations and the incident outcome query, on the real Postgres.
- Langfuse links: tested only on mocks; the owner enters the keys on Team.
- Advice, parallel specialists and output stripping: never run on a live model.
- The protected agent files changed on `dashboard-flags` have no benchmark
  evidence yet (at least 80 pairs are needed).
