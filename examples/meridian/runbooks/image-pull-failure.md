# Image Pull Failure — ErrImagePull / ImagePullBackOff

**Alert Name:** No alert rule
**Service:** inventory-service
**Incident Type:** imagepull
**Severity:** medium
**Owner Team:** Inventory & Catalog
**Escalation Channel:** #inventory-oncall

## Summary

A new `inventory-service` pod cannot start because the image its Deployment names is not on the node.

Meridian images are built on the machine by `./start.sh` and never downloaded, because the pull policy is `Never`. Any tag that was not built there fails.

## Symptoms

- The pod's status is `ErrImageNeverPull`, `ErrImagePull` or `ImagePullBackOff`.
- The pod's events say the image is not present or could not be pulled.
- No alert fires for this. You find it by looking at the pods.

## Diagnosis procedure

**Step 1 — Read the exact error in the pod's events.**

```
kubectl describe pod <pod> -n meridian | grep -A10 'Events:'
```

**Step 2 — See which image the Deployment asks for.**

```
kubectl get deployment inventory-service -n meridian -o jsonpath='{.spec.template.spec.containers[0].image}'
```

The normal value is `meridian-inventory-service:latest`. Any other tag is the cause, unless it was built on this node.

## Mitigation

**Step 1 — Point the Deployment back at the image that exists.**

```
kubectl set image deployment/inventory-service inventory-service=meridian-inventory-service:latest -n meridian
```

**Step 2 — If the `latest` image is missing too, build it.** This is normal on a new cluster. Run it from the shop repository.

```
./start.sh
```

## Verification

```
kubectl get pods -n meridian -l app=inventory-service
```

Passes when the new pod is `Running` and ready within 2 minutes, and no pod shows an image error.

## Escalation

- The `latest` image is still missing after a rebuild. That points to Docker or the node, not the service.
- Post in `#inventory-oncall`.

## Related signals

- Failed pulls in the namespace: `kubectl get events -n meridian --field-selector reason=Failed`
- Images on this machine: `docker images | grep meridian-inventory-service`
