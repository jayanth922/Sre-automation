# Container ran out of memory

**Alert Name:** PodOOMKilled
**Service:** any Meridian service
**Area:** Any service
**Incident Type:** memory
**Severity:** critical
**Owner Team:** Core Platform
**Escalation Channel:** #all-meridian

## Summary

Kubernetes stopped a container because it used more memory than its limit. It has already restarted by itself. The job now is to find out why, so it does not happen again.

The alert names the container. Use that service in every step.

## Symptoms

- The pod's last state is `OOMKilled`, with exit code 137.
- Requests failed for a short time while the container restarted.

## Diagnosis procedure

**Step 1. Which container was killed?**

```
max(kube_pod_container_status_last_terminated_reason{reason="OOMKilled", container=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (container)
```

A result of 1 names it.

**Step 2. Is it running again?**

```
min(kube_pod_container_status_ready{container=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (container)
```

If it is 0 and stays 0, use the page **Service keeps crashing**.

**Step 3. How did memory grow before it was killed?**

Compare its use with its limit. Limits are 1536 MB for checkout, 256 MB for payment, inventory and the gateway, and 128 MB for the load generator.

- It climbed steadily, and a release lines up: go to **Branch A**.
- It climbed steadily, and no release lines up: go to **Branch B**.
- It sat just under the limit all the time: go to **Branch C**.

A release lines up when it went live in the 30 minutes before the problem began. Check the deployment's rollout history and the pull requests merged just before that time.

## Branch A — Action: undo the release that leaks

1. `rollback_deployment(name="<service>", namespace="meridian")`
2. If the bad change is a merged commit, open its revert: `create_revert_pr(name="<service>")`

- **Do NOT** raise the limit. A leak fills any limit.
- **Do NOT** scale. Every copy leaks.

## Branch B — Action: restart the service

1. `restart_deployment(name="<service>", namespace="meridian")`
2. Tell the owner that the cause is still unknown and may return.

- **Do NOT** scale. Every copy leaks.

## Branch C — Action: raise the memory limit

The service needs a little more room than it has. Change only the container that was killed.

- Payment: `patch_resource_limits(name="payment-service", namespace="meridian", container="payment-service", memory="512Mi")`
- Inventory: `patch_resource_limits(name="inventory-service", namespace="meridian", container="inventory-service", memory="512Mi")`
- Gateway: `patch_resource_limits(name="api-gateway", namespace="meridian", container="api-gateway", memory="512Mi")`
- Load generator: `patch_resource_limits(name="load-generator", namespace="meridian", container="load-generator", memory="256Mi")`

Checkout is not in this list. It already has 1536 MB, so running out means a leak.

## Verification

The container is ready when its result is **1**, **2 times in a row**:

```
min(kube_pod_container_status_ready{container=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (container)
```

Its restart count does not grow in the next 15 minutes:

```
sum by (container) (increase(kube_pod_container_status_restarts_total{container=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}[15m]))
```

The first query in this page stays at 1 until the pod is replaced. It is history, not a new failure.

## Escalation

- Post in `#all-meridian` if the container is killed again after the fix.
- Include the container name, its limit, and how fast its memory grew.
