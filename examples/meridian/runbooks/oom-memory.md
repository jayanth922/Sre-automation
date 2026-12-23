# OOM — Container Killed for Memory Usage

**Alert Name:** CheckoutMemoryApproachingLimit
**Service:** checkout-service
**Incident Type:** oom
**Severity:** high
**Owner Team:** Checkout Platform
**Escalation Channel:** #checkout-oncall

## Summary

`checkout-service` is leaking memory. A leaking process does not recover by itself; only replacing the process frees the memory it holds. The rest of this runbook makes sure the leak does not come straight back.

Act at or above **150 MB** (`150000000` bytes).

## Symptoms

- `CheckoutMemoryApproachingLimit` fires when memory passes 200 MB.
- Memory climbs steadily and never falls.
- If nothing is done, the container is killed and restarts with `Last State: OOMKilled`.

## Diagnosis procedure

**Step 1 — Measure, and confirm it is a leak.**

```
max(process_memory_bytes_simulated{service="checkout-service"})
```

- Below **150000000**: follow **Branch A** and stop.
- At or above it: read the last 30 minutes. A leak climbs and never falls by itself. If memory rises and falls, that is normal use; follow **Branch A**.

**Step 2 — Did a deployment line up with the start of the climb?**

- Yes: follow **Branch B**, both steps.
- No: follow **Branch B**, step 1 only.

**Step 3 — Check whether anything else is wrong.**

```
histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{service="checkout-service"}[5m])))
(sum(rate(http_errors_total{service="checkout-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="checkout-service"}[5m])), 1)
```

Slow checkout responses alongside a leak are a **second, separate fault**; the leak does not explain them. Report both, fix the memory here, and work the latency with the High Latency runbook. A second signal is not a reason to skip the restart.

## Mitigation

Follow only the branch the diagnosis chose.

## Branch A — Action: none, close the incident

Memory is below 150 MB, or it rises and falls rather than climbing.

- **Do:** record the measured value and close as **no action required**.
- **Do NOT** restart, roll back, revert, scale, patch or change config.

## Branch B — Action: replace the process, then remove the cause

**Step 1 — Replace the process. This is mandatory, and it is what recovers the incident.**

```
restart_deployment(name="checkout-service", namespace="meridian")
```

Held memory is released only when the process exits. No configuration change, environment edit, limit patch or commit revert will bring it down on its own.

**Step 2 — If a deployment lines up with the start, remove the cause too.**

```
rollback_deployment(name="checkout-service", namespace="meridian")
```

Reverting the identified commit works as well. This stops the leak returning; it does not recover this incident, so Step 1 still has to happen.

- **Do NOT scale checkout-service.** Every new replica runs the same leaking code and starts its own climb. Scaling spreads the fault and only delays the kill. This is the most common wrong action on this alert.
- **Do NOT** raise the memory limit as the fix. A higher ceiling only changes how long it takes to hit it.

## Verification

```
max(process_memory_bytes_simulated{service="checkout-service"})
```

Passes when **below 150000000**, on **2 passes in a row**.

Expect a sudden drop when the process is replaced, not a slow decline. If memory has not dropped, the restart did not take effect: check that the namespace was `meridian` and run it again before trying anything else.

## Escalation

- Memory starts climbing again after the restart and no release explains it.
- Post in `#checkout-oncall` with the memory series and the time the climb began.

## Background

- **The leak grows with the number of `/process` calls.** Under steady traffic the climb is close to a straight line, so its start is easy to date and to match with a release.
- **checkout-service and inventory-service never call each other.** Slow inventory queries during a checkout memory incident are a coincidence, and must not appear as evidence.
- Always pass `namespace="meridian"`. The tools default to `demo-app`, which does not exist here, and the call then silently targets nothing.
