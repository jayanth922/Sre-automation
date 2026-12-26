# CPU is at its limit

**Alert Name:** No alert
**Service:** any Meridian service
**Area:** Any service
**Incident Type:** cpu_saturation
**Severity:** warning
**Owner Team:** Core Platform
**Escalation Channel:** #all-meridian

## Summary

A service is using all the CPU it is allowed, so Kubernetes slows it down. Each service may use half a CPU (500m), and the load generator may use 200m. Find out whether the work is real customer traffic or a job that is stuck.

## Symptoms

- `kubectl top` shows a service at or near its limit.
- Requests get slower, but few of them fail.
- No alert covers this. It often appears next to a slowness alert.

## Diagnosis procedure

**Step 1. Which service is busy?**

```
kubectl top pod -n meridian --sort-by=cpu
```

Below 400m on every service: go to **Branch A**.

**Step 2. Is there more traffic than usual?**

```
sum by (service) (rate(http_requests_total{service=~"checkout-service|payment-service|inventory-service|api-gateway"}[5m]))
```

Normal is 2 to 3 requests a second for checkout, payment and inventory, and about 5 for the gateway.

- Traffic is at least double: go to **Branch B**.
- Traffic is normal: go to **Branch C**.

## Branch A — Action: none, close the incident

No service is near its CPU limit.

- **Do:** write down the highest value, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: add a second copy

The work is real, so share it between two copies.

1. `scale_deployment(name="<service>", namespace="meridian", replicas=2)`
2. When traffic is normal again, ask the owner to go back to one copy.

- **Do NOT** add copies if the service is also failing requests. Use its own page first.

## Branch C — Action: restart, or undo the release

Traffic is normal, so something inside the service is stuck.

A release lines up when it went live in the 30 minutes before the problem began. Check the deployment's rollout history and the pull requests merged just before that time.

1. If a release lines up: `rollback_deployment(name="<service>", namespace="meridian")`
2. If no release lines up: `restart_deployment(name="<service>", namespace="meridian")`

- **Do NOT** scale. A second copy does not help one that is stuck.

## Verification

The service stays **below 400m**, **2 times in a row**:

```
kubectl top pod -n meridian --sort-by=cpu
```

## Escalation

- Post in `#all-meridian` if CPU stays at the limit after the branch's steps.
- Include the service, its CPU use, and the request rate.
