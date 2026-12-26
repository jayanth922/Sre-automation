# Node is short on resources

**Alert Name:** NodeUnderResourcePressure
**Service:** node
**Area:** Platform
**Incident Type:** node_pressure
**Severity:** critical
**Owner Team:** Core Platform
**Escalation Channel:** #all-meridian

## Summary

The machine that runs the shop is low on memory, disk or process slots. If this goes on, Kubernetes starts removing pods. All Meridian services share this one machine, so any of them may fail next.

## Symptoms

- The node reports `MemoryPressure`, `DiskPressure` or `PIDPressure` for 2 minutes.
- Pods show `Evicted`, or stay in `Pending`.

## Diagnosis procedure

**Step 1. What is the node short of?**

```
max(kube_node_status_condition{condition=~"MemoryPressure|DiskPressure|PIDPressure", status="true"}) by (condition)
```

- All results are 0: go to **Branch A**.
- Empty result: the node is not being measured. Go to **Branch C** and say so.
- A result of 1 names the shortage: continue.

**Step 2. For memory, is checkout the cause?**

```
max(process_memory_bytes_simulated{service="checkout-service"})
```

- At or above 150000000 and climbing: go to **Branch B**.
- Below that, or the shortage is disk or process slots: go to **Branch C**.

## Branch A — Action: none, close the incident

The node is no longer short of anything.

- **Do:** write down the result, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: restart checkout to free memory

Checkout's memory leak is using up the node.

1. `restart_deployment(name="checkout-service", namespace="meridian")`
2. Continue with the page **Checkout is leaking memory** to remove the cause.

- **Do NOT** scale any service. More copies need more memory.

## Branch C — Action: escalate only

Freeing disk space or adding a machine is work for a person.

- **Do:** escalate to `#all-meridian` with the name of the shortage and the largest users. These commands list them:

```
kubectl top pod -n meridian --sort-by=memory
kubectl describe node
```

- **Do NOT** restart services one after another to see what helps. It hides the cause and interrupts customers.

## Verification

Passes when every result is **0**, **2 times in a row**:

```
max(kube_node_status_condition{condition=~"MemoryPressure|DiskPressure|PIDPressure", status="true"}) by (condition)
```

Kubernetes waits up to 5 minutes before it clears a shortage.

## Escalation

- Post in `#all-meridian` right away if any pod is `Evicted` or `Pending`.
