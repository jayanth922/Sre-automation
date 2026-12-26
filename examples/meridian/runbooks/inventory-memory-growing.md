# Inventory memory is growing

**Alert Name:** InventoryMemoryApproachingLimit
**Service:** inventory-service
**Area:** Inventory
**Incident Type:** memory
**Severity:** critical
**Owner Team:** Inventory & Catalog
**Escalation Channel:** #all-meridian

## Summary

Inventory keeps a short list of recent lookups in memory. The list should stay small, at about 90 KB. Above **1 MB** (1000000 bytes) it is no longer being trimmed, and it will keep growing until the pod is killed.

## Symptoms

- The measurement stays above 1 MB for 1 minute and keeps climbing.
- Lookups still work until the pod is killed.

## Diagnosis procedure

**Step 1. How big is it, in bytes?**

```
max(process_memory_bytes_simulated{service="inventory-service"})
```

- Below 1000000: go to **Branch A**.
- Empty result: go to **Branch B**.

**Step 2. Did a release start it?**

A release lines up when it went live in the 30 minutes before the problem began. Check the deployment's rollout history and the pull requests merged just before that time.

- A release lines up: go to **Branch C**.
- No release lines up: go to **Branch D**.

## Branch A — Action: none, close the incident

The recent-lookup list is below 1 MB.

- **Do:** write down the measured value and its limit, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: escalate only (no measurements)

Prometheus is not receiving data from the service, so its health is unknown. An empty result is not a zero.

- **Do:** report the service as **not measured** and escalate. Then follow the page **Metrics are missing**.
- **Do NOT** change anything. There is no evidence that the service itself is broken.

## Branch C — Action: undo the release

A rollback replaces the pod, so it frees the memory and removes the cause together.

1. `rollback_deployment(name="inventory-service", namespace="meridian")`
2. If an earlier version is not available, restart now: `restart_deployment(name="inventory-service", namespace="meridian")`
3. Then open the revert of the commit that caused it: `create_revert_pr(name="inventory-service")`

- **Do NOT** scale. Every copy grows in the same way.
- **Do NOT** raise the memory limit. It only delays the crash.

## Branch D — Action: restart inventory, then fix the code

1. `restart_deployment(name="inventory-service", namespace="meridian")`
2. If the code no longer trims the list, open a fix for review: `create_fix_pr(name="inventory-service")`

- **Do NOT** scale. Every copy grows in the same way.

## Verification

Run the check for the branch you used. It must pass **2 times in a row**.

Passes when the result is **below 1000000**:

```
max(process_memory_bytes_simulated{service="inventory-service"})
```

Expect a sudden drop when the new pod starts.

## Escalation

- Post in `#all-meridian` if memory climbs again after the fix.
- Include when the climb began and the last release before it.
