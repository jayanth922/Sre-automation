# Sentinel's own SLOs

Sentinel pages a human when it is failing, the same way it expects the services
it watches to: on error-budget burn rate (SRE Workbook, ch. 5), never on single
errors.

| File | What it is |
|---|---|
| `sentinel-slo-rules.yaml` | Prometheus recording and alerting rules |
| `sentinel-slo-rules.test.yaml` | `promtool` unit tests for those alerts |
| `sentinel-dashboard.json` | Grafana dashboard (uid `sentinel-slos`) |

All three are generated from `src/sre_agent/self_slis.py` by the compiler in
`src/sre_agent/slo_alerting.py`. Do not edit them by hand:

```sh
uv run python -m sre_agent.slo_alerting          # regenerate
uv run python -m sre_agent.slo_alerting --check  # what CI runs
promtool check rules infra/observability/sentinel-slo-rules.yaml
promtool test rules infra/observability/sentinel-slo-rules.test.yaml
```

CI runs both `promtool` commands (Prometheus 3.5.0 LTS, checksum-pinned) in
the `slo-rules` job.

## The objectives

| SLO | Objective (30d) | Valid events | Bad events |
|---|---|---|---|
| `alert-intake` | 99.9% | webhook POSTs answered 2xx or 5xx | 5xx |
| `investigation-success` | 98% | investigations finished completed, degraded, failed or dead-lettered | degraded, failed, dead-lettered |
| `time-to-diagnosis` | 95% | completed investigations | took longer than 15 min from enqueue |

- **4xx responses are excluded.** A bad token or a malformed payload is the
  sender's fault, and counting it would let one misconfigured Alertmanager
  spend Sentinel's budget.
- **Cancelled investigations are excluded.** An operator stopped them.
- **Degraded counts as bad.** The diagnosis arrived, but its audit record did
  not persist, and an unaudited diagnosis is not one an operator can trust.
- **Model calls have no SLO.** They are a dependency. The dashboard shows their
  error ratio and spend by tier, and their failures already count against
  `investigation-success`.
- The targets are opening positions, to be revised against real data.

The investigation counters are written where a terminal status is committed:
`job_store` and the runtime's own success and failure writes. They are not
written when a worker returns, because the runtime records failures and
returns normally. `tests/test_self_slis.py` fails if a new terminal write in
`job_store` does not report its outcome.

## The alert policy

Each SLO gets three tiers. A tier fires when the error ratio is over its
threshold on both its long window and its short window, and there were at
least 10 valid events in the long window:

| Tier | Budget spent | Long / short window | Burn factor (30d) | Routes to |
|---|---|---|---|---|
| fast | 2% | 1h / 5m | 14.4x | page |
| medium | 5% | 6h / 30m | 6x | page |
| slow | 10% | 3d / 6h | 1x | ticket |

The threshold is burn factor × (1 − objective), and the burn factor is
budget share × period / long window. Under steady traffic, a tier fires after
long window × threshold / error ratio. At that moment it has spent exactly its
budget share. The short window clears the page within one short window of
recovery, which the long window alone would take most of its length to do.
`tests/test_slo_alerting.py` checks both properties.

Two scrape alerts cover the outage the ratios cannot see:
- `SentinelAPIDown`: every target down for 5 minutes. Pages.
- `SentinelMetricsAbsent`: no target in the job for 15 minutes. Opens a ticket.

## Wiring it up

**Scrape** the API's metrics as job `sentinel-api`. The rules select on that
name.

```yaml
scrape_configs:
  - job_name: sentinel-api
    metrics_path: /platform-metrics
    static_configs:
      - targets: ["sre-agent-api:8080"]
```

**Load the rules.**
- Plain Prometheus: add `sentinel-slo-rules.yaml` to `rule_files`.
- Prometheus Operator: put its `groups` under a `PrometheusRule`'s `spec`.

**Route the alerts to people, never to Sentinel.** Every alert here carries
`sentinel_self="true"`, and Sentinel's webhook drops anything with that label.
It answers 200 with `ignored_self_alerts` and logs a warning. Investigating its
own outage would spend the budget the alert reports on. An intake outage
would page into the intake that is down.

```yaml
route:
  routes:
    - matchers: ['sentinel_self="true"', 'notify="page"']
      receiver: oncall-pager
      continue: false
    - matchers: ['sentinel_self="true"', 'notify="ticket"']
      receiver: oncall-tickets
      continue: false
    # ...then the route that sends customer alerts to Sentinel's webhook.
inhibit_rules:
  # A page already says the budget is burning; don't also open a ticket.
  - source_matchers: ['sentinel_self="true"', 'notify="page"']
    target_matchers: ['sentinel_self="true"', 'notify="ticket"']
    equal: [slo]
```

**Import the dashboard** into Grafana and choose the Prometheus data source
for its `datasource` variable.
