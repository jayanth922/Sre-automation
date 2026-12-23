# Bad Deploy — Rollout Regression

**Alert Name:** No alert rule
**Service:** any — most often checkout-service or inventory-service
**Incident Type:** bad_deploy
**Severity:** high
**Owner Team:** Core Platform
**Escalation Channel:** #meridian-oncall

## Summary

A release or a settings change broke something that was working.

This is not a separate symptom. It is one of the other failures, most often a crash loop or a high error rate, that began at the same time as a rollout. Confirm the timing first, then undo the change.

## Symptoms

- Errors, response times or restarts jump suddenly instead of drifting up.
- The jump starts within minutes of a rollout.
- The rollout does not finish, or its new pods never become ready.
- The alert that fires belongs to the symptom, such as `CheckoutHighErrorRate`. There is no alert for a bad deploy itself.

## Diagnosis procedure

**Step 1 — Look at the rollout and its history.**

```
kubectl rollout status deployment/<deployment> -n meridian
kubectl rollout history deployment/<deployment> -n meridian
```

**Step 2 — Compare the times.** The problem must start after the rollout did. If it started before, the release is not the cause; use the runbook for the symptom.

**Step 3 — Read the new pod's logs for startup errors.**

```
kubectl logs <new-pod> -n meridian --tail=200
```

## Mitigation

**If the release is at fault, go back to the last good version.**

```
kubectl rollout undo deployment/<deployment> -n meridian
```

**If a value in `meridian-config` is at fault, correct the value instead.** Then restart so new pods read it.

```
kubectl patch configmap meridian-config -n meridian --type merge -p '{"data":{"<key>":"<corrected-value>"}}'
kubectl rollout restart deployment/<deployment> -n meridian
```

## Verification

```
kubectl rollout status deployment/<deployment> -n meridian
```

Passes when the rollout finishes and the measurement that jumped is back to its earlier level for 5 minutes.

## Escalation

- Going back did not help within 10 minutes. The release may not be the cause, so start again with the runbook for the symptom.
- Post in `#meridian-oncall`.

## Related signals

- The commit or pull request merged just before the problem started
- Restart counts and events for the new pods
