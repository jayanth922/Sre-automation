# Inventory lookups are failing

**Alert Name:** InventoryHighErrorRate
**Service:** inventory-service
**Area:** Inventory
**Incident Type:** high_error_rate
**Severity:** warning
**Owner Team:** Inventory & Catalog
**Escalation Channel:** #all-meridian

## Summary

Inventory is answering many lookups with an error. A few are normal, because callers sometimes ask for items that do not exist. The alert fires above **0.5 errors a second**. Normal is about 0.2.

## Symptoms

- The error rate stays above 0.5 a second for 2 minutes.
- Most errors are `not_found` (404).

## Diagnosis procedure

**Step 1. How many errors are there each second?**

```
(sum(rate(http_errors_total{service="inventory-service"}[5m])) or vector(0)) + 0 * sum(rate(http_requests_total{service="inventory-service"}[5m]))
```

- Below 0.5: go to **Branch A**.
- Empty result: go to **Branch B**.

**Step 2. Which error is it?**

```
sum by (error_type) (rate(http_errors_total{service="inventory-service"}[5m]))
```

- Mostly `not_found`: continue to Step 3.
- Anything else: go to **Branch D**.

**Step 3. Are there more requests than usual?**

```
sum(rate(http_requests_total{service="inventory-service"}[5m]))
```

- Requests rose together with the errors: go to **Branch C**.
- Requests are normal, and a release lines up: go to **Branch D**.
- Requests are normal, and no release lines up: go to **Branch C**.

A release lines up when it went live in the 30 minutes before the problem began. Check the deployment's rollout history and the pull requests merged just before that time.

## Branch A — Action: none, close the incident

Fewer than 0.5 lookups fail each second. That is the normal level.

- **Do:** write down the measured value and its limit, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: escalate only (no measurements)

Prometheus is not receiving data from the service, so its health is unknown. An empty result is not a zero.

- **Do:** report the service as **not measured** and escalate. Then follow the page **Metrics are missing**.
- **Do NOT** change anything. There is no evidence that the service itself is broken.

## Branch C — Action: escalate only (callers ask for missing items)

Inventory is answering correctly. Someone is asking for items that do not exist.

- **Do:** post the request rate, the error rate and the requested item names in `#all-meridian`, so the caller can be found.
- **Do NOT** restart, roll back, scale or change any setting. The same wrong requests would keep coming.

## Branch D — Action: undo the release, or restart inventory

1. If a release lines up: `rollback_deployment(name="inventory-service", namespace="meridian")`
2. If the bad change is a merged commit, open its revert: `create_revert_pr(name="inventory-service")`
3. If no release lines up: `restart_deployment(name="inventory-service", namespace="meridian")`

- **Do NOT** scale. Every copy gives the same wrong answers.

## Verification

Run the check for the branch you used. It must pass **2 times in a row**.

Passes when the result is **below 0.5**:

```
(sum(rate(http_errors_total{service="inventory-service"}[5m])) or vector(0)) + 0 * sum(rate(http_requests_total{service="inventory-service"}[5m]))
```

Rates cover the last 5 minutes, so a value that is above the line but falling means the fix is working. Allow up to 5 minutes.

## Escalation

- Post in `#all-meridian` if the errors continue after the branch's steps.
- Include the error rate, the request rate, and the error name.
