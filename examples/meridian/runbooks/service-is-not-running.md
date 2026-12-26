# Service isn't running

**Alert Name:** No alert
**Service:** any Meridian service
**Area:** Any service
**Incident Type:** service_down
**Severity:** critical
**Owner Team:** Core Platform
**Escalation Channel:** #all-meridian

## Summary

A service has no working pod, so every request to it fails. Someone may have set it to zero copies, or its pod can't start. Each Meridian service normally runs one copy.

## Symptoms

- Requests to the service fail at once.
- Checkout reports `payment_unreachable` when payment is the missing service.
- No alert covers this by itself. **Checkout is failing orders** often fires first.

## Diagnosis procedure

**Step 1. Which service has no working pod?**

```
max(kube_deployment_status_replicas_available{deployment=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (deployment)
```

If every service shows 1 or more, go to **Branch A**.

**Step 2. How many copies should it have?**

```
max(kube_deployment_spec_replicas{deployment=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (deployment)
```

- 0: it was switched off. Go to **Branch B**.
- 1 or more: its pod can't start. Go to **Branch C**.

## Branch A — Action: none, close the incident

Every service has a working pod.

- **Do:** write down the result, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: start one copy

1. `scale_deployment(name="<service>", namespace="meridian", replicas=1)`
2. Find out who set it to zero and why, and note it in the incident.

- **Do NOT** restart. There is no pod to restart.

## Branch C — Action: escalate only (find out why it can't start)

Read the pod's status, then open the page that matches.

```
kubectl get pods -n meridian
```

- `CrashLoopBackOff`: **Service keeps crashing**
- `ErrImagePull` or `ErrImageNeverPull`: **Image can't be pulled**
- `Pending`: **Node is short on resources**
- Anything else: escalate to `#all-meridian`.

## Verification

Passes when the service's result is **1 or more**, **2 times in a row**:

```
max(kube_deployment_status_replicas_available{deployment=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (deployment)
```

## Escalation

- Post in `#all-meridian` if the service has no working pod 5 minutes after the action.
