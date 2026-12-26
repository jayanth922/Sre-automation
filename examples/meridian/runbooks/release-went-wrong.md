# Release went wrong

**Alert Name:** No alert
**Service:** any Meridian service
**Area:** Any service
**Incident Type:** bad_release
**Severity:** critical
**Owner Team:** Core Platform
**Escalation Channel:** #all-meridian

## Summary

A service got worse right after a new version or a settings change went live. Going back to the last good version is the fastest safe fix. Look for the exact mistake afterwards.

## Symptoms

- Errors or slow requests begin within 30 minutes of a release.
- A release does not finish, or its new pod is not ready.
- No alert covers this by itself. Another alert usually fires first, and that alert's page comes first.

## Diagnosis procedure

**Step 1. Which services are failing requests?**

```
sum by (service) (rate(http_errors_total{service=~"checkout-service|payment-service|inventory-service|api-gateway"}[5m]))
```

A service that is missing from the result had no errors.

**Step 2. Does every service have a working pod?**

```
max(kube_deployment_status_replicas_available{deployment=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (deployment)
```

**Step 3. What changed?**

```
kubectl rollout history deployment/checkout-service -n meridian
kubectl rollout status deployment/checkout-service -n meridian
```

These examples use checkout. Put in the service that is failing, and also check the pull requests merged just before the problem began.

- The service was healthy before the change and unhealthy after it: go to **Branch A**.
- The problem began before the change: the release is not the cause. Go to **Branch B**.

## Branch A — Action: go back to the last good version

1. `rollback_deployment(name="<service>", namespace="meridian")`
2. Then open the revert of the bad commit, so the next release does not bring it back: `create_revert_pr(name="<service>")`

- **Do NOT** scale. Every copy runs the bad version.
- **Do NOT** restart. It starts the same bad version again.

## Branch B — Action: escalate only (not caused by the release)

- **Do:** return to the page for the alert that fired. If there is none, escalate to the service's owner.
- **Do NOT** roll back a release that is not the cause. It removes good work and changes nothing.

## Verification

The service's result returns to its level from before the release, **2 times in a row**. A service that is missing from the result has no errors:

```
sum by (service) (rate(http_errors_total{service=~"checkout-service|payment-service|inventory-service|api-gateway"}[5m]))
```

The service has **1 or more** working pods:

```
max(kube_deployment_status_replicas_available{deployment=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (deployment)
```

Rates cover the last 5 minutes, so a value that is above the line but falling means the fix is working. Allow up to 5 minutes.

## Escalation

- Post in `#all-meridian` if the service is still unhealthy after the rollback.
- Include the version you left, the version you returned to, and the time of each.
