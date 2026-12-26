# Checkout is leaking memory

**Alert Name:** CheckoutMemoryApproachingLimit
**Service:** checkout-service
**Area:** Checkout
**Incident Type:** memory
**Severity:** critical
**Owner Team:** Checkout Platform
**Escalation Channel:** #all-meridian

## Summary

Checkout keeps taking memory and does not give it back. If nothing is done, the pod runs out and is killed. Restarting frees the memory. Undoing the bad release stops it from coming back.

The alert fires above **200 MB**. The problem is over below **150 MB**. Normal is under 10 MB.

## Symptoms

- Memory climbs in a steady line and never falls.
- Orders still work until the pod is killed.

## Diagnosis procedure

**Step 1. How much memory is in use, in bytes?**

```
max(process_memory_bytes_simulated{service="checkout-service"})
```

- Below 150000000: go to **Branch A**.
- Empty result: go to **Branch B**.

**Step 2. Is it a leak?**

Look at the last 30 minutes of the same measurement.

- It climbs and never falls: continue to Step 3.
- It goes up and down: this is normal use. Escalate and watch it.

**Step 3. Did a release start it?**

A release lines up when it went live in the 30 minutes before the problem began. Check the deployment's rollout history and the pull requests merged just before that time.

- Yes: go to **Branch C**.
- No: go to **Branch D**.

## Branch A — Action: none, close the incident

Memory is below 150 MB.

- **Do:** write down the measured value and its limit, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: escalate only (no measurements)

Prometheus is not receiving data from the service, so its health is unknown. An empty result is not a zero.

- **Do:** report the service as **not measured** and escalate. Then follow the page **Metrics are missing**.
- **Do NOT** change anything. There is no evidence that the service itself is broken.

## Branch C — Action: undo the release that leaks

A rollback replaces the pod, so it frees the memory and removes the cause together.

1. `rollback_deployment(name="checkout-service", namespace="meridian")`
2. If an earlier version is not available, restart now: `restart_deployment(name="checkout-service", namespace="meridian")`
3. Then open the revert of the commit that added the leak: `create_revert_pr(name="checkout-service")`

- **Do NOT** scale. Every copy runs the same leaking code.
- **Do NOT** raise the memory limit. It only delays the crash.

## Branch D — Action: restart checkout

1. `restart_deployment(name="checkout-service", namespace="meridian")`
2. Tell `#all-meridian` that the cause is still unknown and the leak may return.

- **Do NOT** scale. Every copy runs the same leaking code.
- **Do NOT** raise the memory limit. It only delays the crash.

## Verification

Run the check for the branch you used. It must pass **2 times in a row**.

Passes when the result is **below 150000000**:

```
max(process_memory_bytes_simulated{service="checkout-service"})
```

Expect a sudden drop when the new pod starts. If memory did not drop, the pod was not replaced.

## Escalation

- Post in `#all-meridian` if memory climbs again after the fix.
- Include when the climb began and how fast it is growing.

## Background

- The leak grows with each order, so more traffic makes it faster.
- Slow orders during a leak are a separate problem. Use the page **Checkout is slow**.
