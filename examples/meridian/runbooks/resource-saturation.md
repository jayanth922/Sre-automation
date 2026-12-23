# Resource Saturation — CPU Near Limit

**Alert Name:** No alert rule
**Service:** inventory-service
**Incident Type:** saturation
**Severity:** medium
**Owner Team:** Inventory & Catalog
**Escalation Channel:** #inventory-oncall

## Summary

`inventory-service` is using nearly all the CPU it is allowed, which is 500m for each pod.

The usual cause is its `/reindex` endpoint, which does heavy work on every call. Repeated calls, or a burst from the load generator, keep the CPU busy.

## Symptoms

- `kubectl top` shows the pod at or near `500m`.
- Inventory responses get slower while its database queries stay fast. If the queries are slow too, use the High Latency runbook.
- No alert fires for this. You find it with `kubectl top`.

## Diagnosis procedure

**Step 1 — Compare CPU with the limit.**

```
kubectl top pod -n meridian -l app=inventory-service
```

**Step 2 — Look for the work that is using it.** Check the load generator's settings, and its logs for `Manual burst triggered`.

```
curl localhost:8003/admin/config
kubectl logs deployment/load-generator -n meridian --tail=100
```

**Step 3 — Check whether an autoscaler is installed.** It is optional, and the shop can run without one.

```
kubectl get hpa -n meridian
```

## Mitigation

**Step 1 — Stop the calls to `/reindex`, or stop the burst.** CPU settles by itself, and there is nothing to undo.

**Step 2 — If the load is real and must continue, add copies.**

```
kubectl scale deployment/inventory-service -n meridian --replicas=3
```

**Step 3 — If an autoscaler is installed and already at its limit of 3 copies, raise the limit for now.**

```
kubectl patch hpa inventory-service-hpa -n meridian --patch '{"spec":{"maxReplicas":5}}'
```

## Verification

```
kubectl top pod -n meridian -l app=inventory-service
```

Passes when every pod stays below `400m` for 5 minutes.

## Escalation

- CPU stays at the limit with no `/reindex` calls and no burst. That suggests a fault in the service's own code.
- Post in `#inventory-oncall`.

## Related signals

- CPU is not in Prometheus or Grafana here, so check it with `kubectl top`.
- Inventory response times and query times on the service's page
