# Crashloop — Pod Repeatedly Restarting

**Alert Name:** PodCrashLooping
**Service:** inventory-service
**Incident Type:** crashloop
**Severity:** high
**Owner Team:** Inventory & Catalog
**Escalation Channel:** #inventory-oncall

## Summary

`inventory-service` starts, runs for about 3 seconds, exits, and Kubernetes restarts it again and again.

The usual cause is one setting. The service reads `CRASH_ON_STARTUP` from the `meridian-config` ConfigMap when it starts, so a wrong value takes effect at the next rollout, just like a bad value shipped in a release.

## Symptoms

- The `PodCrashLooping` alert fires after 3 or more restarts in 15 minutes.
- The pod's status is `CrashLoopBackOff` and its restart count keeps rising.
- Readiness checks fail, and `api-gateway` calls to inventory start failing or timing out.

## Diagnosis procedure

**Step 1 — Confirm the restarts.**

```
kubectl get pods -n meridian -l app=inventory-service -o wide
```

**Step 2 — See why the last container stopped.**

```
kubectl describe pod <pod> -n meridian | grep -A5 'Last State'
```

**Step 3 — Read the logs of the run that failed.** The new container's logs will not show the failure yet.

```
kubectl logs <pod> -n meridian --previous --tail=200
```

The line `Fatal startup error: CRASH_ON_STARTUP is enabled` confirms this cause.

**Step 4 — Check the setting itself.**

```
kubectl get configmap meridian-config -n meridian -o jsonpath='{.data.inventory_crash_on_startup}'
```

- If it is `true`, follow **Fix the setting** below.
- If it is `false`, the crash is a real startup bug. Follow **Undo the release** below.

## Mitigation

**Fix the setting.** Set it back to `false`, then restart so new pods read it.

```
kubectl patch configmap meridian-config -n meridian --type merge -p '{"data":{"inventory_crash_on_startup":"false"}}'
kubectl rollout restart deployment/inventory-service -n meridian
```

**Undo the release.** Use this only when the setting was already `false`.

```
kubectl rollout undo deployment/inventory-service -n meridian
```

## Verification

```
kubectl get pods -n meridian -l app=inventory-service
```

Passes when the pod is `Running` and ready, and its restart count has not changed for 5 minutes.

## Escalation

- The pod is still restarting 10 minutes after the fix.
- `checkout-service` or `api-gateway` is crash looping too. That points to shared settings or the cluster itself.
- Post in `#inventory-oncall`.

## Related signals

- Recent pod events: `kubectl get events -n meridian --field-selector involvedObject.name=<pod>`
- Release history: `kubectl rollout history deployment/inventory-service -n meridian`
- Error lines from `inventory-service` in Loki around the time of each crash
