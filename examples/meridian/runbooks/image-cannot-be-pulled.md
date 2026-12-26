# Image can't be pulled

**Alert Name:** No alert
**Service:** any Meridian service
**Area:** Any service
**Incident Type:** image_pull
**Severity:** warning
**Owner Team:** Core Platform
**Escalation Channel:** #all-meridian

## Summary

Kubernetes can't find the image for a new pod, so the pod never starts. The old pod usually keeps working, so customers may not notice yet. A wrong image name in the last release is the usual cause.

## Symptoms

- A pod shows `ErrImagePull`, `ImagePullBackOff` or `ErrImageNeverPull`.
- A release does not finish.
- No alert covers this. You will notice it during a release.

## Diagnosis procedure

**Step 1. Is each service still serving customers?**

```
max(kube_deployment_status_replicas_available{deployment=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (deployment)
```

A result of 0 means customers are affected now.

**Step 2. Which image is the pod asking for?**

```
kubectl get pods -n meridian
kubectl get deployment inventory-service -n meridian -o wide
```

The second example uses inventory. Put in the service that is stuck. The correct name is `meridian-`, then the service name, then `:latest`. For inventory it is `meridian-inventory-service:latest`.

- The name is wrong: go to **Branch A**.
- The name is right, but the image is missing on the machine: go to **Branch B**.

## Branch A — Action: roll back to the last good image

1. `rollback_deployment(name="<service>", namespace="meridian")`
2. If the wrong name came from a merged commit, open its revert: `create_revert_pr(name="<service>")`

- **Do NOT** restart. The new pod asks for the same wrong image.
- **Do NOT** delete the old pod. It may be the only one still working.

## Branch B — Action: escalate only (image is missing)

- **Do:** ask `#all-meridian` to build the image again and load it onto the machine.
- **Do NOT** roll back. The release is correct, and only the image is missing.

## Verification

Passes when the service's result is **1 or more**, **2 times in a row**:

```
max(kube_deployment_status_replicas_available{deployment=~"checkout-service|payment-service|inventory-service|api-gateway|load-generator"}) by (deployment)
```

No pod still shows an image error.

## Escalation

- Post in `#all-meridian` if the pod still can't start after the rollback.
- Include the exact image name from the pod.
