# Overview & Conventions — Runbook Library

**Alert Name:** All alerts
**Service:** meridian-shop — all services
**Incident Type:** overview
**Severity:** varies
**Owner Team:** Core Platform
**Escalation Channel:** #meridian-oncall

## Summary

Start here to find the right runbook. The library covers the Meridian shop: five services in the `meridian` namespace, watched by Prometheus, Alertmanager and Loki.

There is one runbook for each kind of failure: crash loops, memory, image pulls, latency, error rate, failed dependencies, CPU saturation and bad deploys.

- `api-gateway`, port 8000: the front door
- `checkout-service`, port 8001: takes orders
- `inventory-service`, port 8002: stock lookups
- `load-generator`, port 8003: sends test traffic
- `payment-service`, port 8004: charges cards through an outside provider

## Symptoms

Match what you see to a runbook.

- Pods keep restarting: Crashloop
- Memory climbs and never falls: OOM
- A new pod never starts because its image is missing: Image Pull Failure
- Requests are slow but succeed: High Latency
- Requests fail with 5xx errors: High Error Rate
- The payment provider is down: Downstream Dependency Failure
- CPU sits at the pod's limit: Resource Saturation
- Any of these began right after a rollout: Bad Deploy

## Diagnosis procedure

1. If an alert fired, open the runbook that lists its name in the Alert Name property.
2. If no alert fired, use the list above. Image pulls, CPU saturation and bad deploys have no alert rule, so confirm those with `kubectl`.
3. Follow that runbook's diagnosis from top to bottom, and confirm the cause before changing anything.

## Mitigation

1. Apply only the fix written in the branch that matched, and only to the service it names.
2. If the fault was injected for a demo, undo it the same way. Checkout, payment and inventory accept live faults at `/admin/config`; `FAULTS.md` in the shop repository lists how to start and undo each one.

## Verification

Run the check in that runbook's Verification section. Call the incident fixed only after **2 passes in a row**.

## Escalation

- Nothing in the library matches the symptoms after diagnosis.
- The runbook's fix did not clear the problem in the time it gives.
- Post in `#meridian-oncall` with what you measured and what you tried.

## Related signals

- Prometheus: `http://prometheus.meridian.svc.cluster.local:9090`
- Loki, for service logs: `http://loki.meridian.svc.cluster.local:3100`
- Grafana, on a local install: `http://localhost:3001`
