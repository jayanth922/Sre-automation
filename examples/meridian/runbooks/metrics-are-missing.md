# Metrics are missing

**Alert Name:** No alert
**Service:** any Meridian service
**Area:** Platform
**Incident Type:** missing_metrics
**Severity:** warning
**Owner Team:** Core Platform
**Escalation Channel:** #all-meridian

## Summary

Prometheus is not getting data from a service. The service may be fine or it may be down, and right now nobody can tell. Its alerts can't fire either, so treat this as urgent.

## Symptoms

- A query gives an empty result, or a chart has a gap.
- A service's alert goes quiet without a fix.

## Diagnosis procedure

**Step 1. Which services can Prometheus reach?**

```
max(up{job=~"checkout-service|payment-service|inventory-service|api-gateway"}) by (job)
```

- All four services show 1: go to **Branch A**.
- A service shows 0 or is not in the list: continue with that service.

**Step 2. Does it have a working pod?**

```
max(kube_deployment_status_replicas_available{deployment=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (deployment)
```

- 0 or empty: use the page **Service isn't running**.
- 1 or more: the service runs, but its measurements do not arrive. Go to **Branch B**.

## Branch A — Action: none, close the incident

Every service is being measured. If one query is still empty, nothing of that kind has happened since the pod started. For example, a service with no errors has no error count.

- **Do:** write down the result, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: escalate only

- **Do:** escalate to `#all-meridian` as **not measured**, with the service name and the time the data stopped.
- **Do:** use the logs to see whether customers are being served in the meantime.
- **Do NOT** report the service as healthy, and **do NOT** report it as broken. There is no measurement for either.
- **Do NOT** restart, roll back or scale it. It may be serving customers normally.

## Verification

Passes when all four services show **1**, **2 times in a row**:

```
max(up{job=~"checkout-service|payment-service|inventory-service|api-gateway"}) by (job)
```

## Escalation

- Post in `#all-meridian` right away. While data is missing, no alert protects that service.
