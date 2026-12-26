# Inventory database queries are slow

**Alert Name:** InventorySlowQueries
**Service:** inventory-service
**Area:** Inventory
**Incident Type:** high_latency
**Severity:** warning
**Owner Team:** Inventory & Catalog
**Escalation Channel:** #all-meridian

## Summary

Stock lookups wait too long for the database. Inventory is healthy when 90% of its queries finish in under **1 second**. Normal is about 0.02 seconds.

## Symptoms

- The alert fires when the 90% time stays above 1 second for 3 minutes.
- Stock pages load slowly, but they do load.

## Diagnosis procedure

**Step 1. Are the queries really slow?**

```
histogram_quantile(0.90, sum by (le) (rate(db_query_duration_seconds_bucket{job="inventory-service"}[5m])))
```

- Below 1.0: go to **Branch A**.
- Empty result: go to **Branch B**.

**Step 2. Are there more requests than usual?**

```
sum(rate(http_requests_total{service="inventory-service"}[5m]))
```

Normal is 2 to 3 a second. Write the number down for the owner. The action stays the same.

**Step 3. Has a setting been changed?**

Read the settings of the `inventory-service` deployment. `SLOW_QUERY_RATE` should be `0`.

- Above 0: go to **Branch C**.
- At 0: go to **Branch D**.

## Branch A — Action: none, close the incident

90% of queries finish in under 1 second. A few slow queries are normal.

- **Do:** write down the measured value and its limit, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: escalate only (no measurements)

Prometheus is not receiving data from the service, so its health is unknown. An empty result is not a zero.

- **Do:** report the service as **not measured** and escalate. Then follow the page **Metrics are missing**.
- **Do NOT** change anything. There is no evidence that the service itself is broken.

## Branch C — Action: correct the setting

1. `patch_deployment_env(name="inventory-service", namespace="meridian", container="inventory-service", env={"SLOW_QUERY_RATE": "0"})`
2. Wait for the new pod to be ready. The change replaces the pod by itself.

- **Do NOT** only restart. The new pod would start with the same wrong setting.
- **Do NOT** scale. More copies run the same slow queries.

## Branch D — Action: restart inventory

A restart releases stuck queries and database locks.

1. `restart_deployment(name="inventory-service", namespace="meridian")`
2. If queries are slow again within 10 minutes, escalate to the database owner.

- **Do NOT** scale. More copies add load to the same database.

## Verification

Run the check for the branch you used. It must pass **2 times in a row**.

Passes when the result is **below 1.0**:

```
histogram_quantile(0.90, sum by (le) (rate(db_query_duration_seconds_bucket{job="inventory-service"}[5m])))
```

Rates cover the last 5 minutes, so a value that is above the line but falling means the fix is working. Allow up to 5 minutes.

## Escalation

- Post in `#all-meridian` if queries are still slow after the branch's steps.
- Include the 90% time, the request rate, and what you tried.

## Background

- "90% time" is also written as p90. It ignores the slowest 10% of queries.
- Checkout does not call inventory-service, so slow orders at the same time are a separate problem.
