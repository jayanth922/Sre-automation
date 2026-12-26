# Service keeps crashing

**Alert Name:** PodCrashLooping
**Service:** any Meridian service
**Area:** Any service
**Incident Type:** crash_loop
**Severity:** critical
**Owner Team:** Core Platform
**Escalation Channel:** #all-meridian

## Summary

A container starts, stops, and starts again. Kubernetes waits longer before each new try. Something it needs at startup is wrong, usually a setting or a new release.

The alert names the container. Use that service in every step.

## Symptoms

- 3 or more restarts in 15 minutes.
- The pod shows `CrashLoopBackOff`.

## Diagnosis procedure

**Step 1. Which container is restarting?**

```
sum by (container) (increase(kube_pod_container_status_restarts_total{container=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}[15m]))
```

A result of 3 or more names it.

**Step 2. Is it ready now?**

```
min(kube_pod_container_status_ready{container=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (container)
```

If it is 1 and the restarts have stopped, go to **Branch A**.

**Step 3. Why did it stop?**

Read the logs of the previous run, and the pod's last state.

```
kubectl logs deployment/inventory-service -n meridian --previous --tail=50
kubectl describe pod -n meridian -l app=inventory-service
```

These examples use inventory. Put in the service named by the alert.

- The last state is `OOMKilled`: use the page **Container ran out of memory**.
- The log blames a value from the shared settings, `meridian-config`: go to **Branch B**.
- The crashes began with a release: go to **Branch C**.
- The log shows no clear reason: go to **Branch D**.

A release lines up when it went live in the 30 minutes before the problem began. Check the deployment's rollout history and the pull requests merged just before that time.

## Branch A — Action: none, close the incident

The container is ready and is no longer restarting.

- **Do:** write down the restart count, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: escalate only (wrong shared setting)

Sentinel can't edit the shared settings, so a person has to correct the value.

- **Do:** escalate to `#all-meridian` with the setting's name, its current value and the log line.
- **Do NOT** restart or roll back. The new pod reads the same wrong value.

After the owner corrects `meridian-config`, they restart the service to load it. For inventory:

```
kubectl edit configmap meridian-config -n meridian
kubectl rollout restart deployment/inventory-service -n meridian
```

## Branch C — Action: roll back the release

1. `rollback_deployment(name="<service>", namespace="meridian")`
2. If the bad change is a merged commit, open its revert: `create_revert_pr(name="<service>")`

- **Do NOT** scale. Every copy crashes in the same way.

## Branch D — Action: replace the pod once

1. `restart_deployment(name="<service>", namespace="meridian")`
2. If the new pod crashes too, stop and escalate.

- **Do NOT** scale. Every copy crashes in the same way.

## Verification

The container is ready when its result is **1**, **2 times in a row**:

```
min(kube_pod_container_status_ready{container=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (container)
```

The restart count then stops growing. The 15-minute count needs up to 15 minutes to return to 0:

```
sum by (container) (increase(kube_pod_container_status_restarts_total{container=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}[15m]))
```

## Escalation

- Post in `#all-meridian` if the container is still restarting after the branch's steps.
- Include the last 20 log lines from before the crash.
