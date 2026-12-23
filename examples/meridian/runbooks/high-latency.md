# High Latency — Elevated Response Times

**Alert Name:** CheckoutHighLatency, InventorySlowQueries
**Service:** checkout-service / payment-service / inventory-service
**Incident Type:** latency
**Severity:** medium
**Owner Team:** Checkout Platform
**Escalation Channel:** #checkout-oncall

## Summary

Requests are slow but still succeed. The slow part is often another service, so the service that fires the alert is frequently not the one to act on. Work the diagnosis in order and stop at the first branch that matches.

Act only at or above these thresholds. Below them the service is healthy.

- checkout-service p95: **1.5 s**
- payment-service p95: **1.0 s**
- inventory-service database p90: **1.0 s**

## Symptoms

- `CheckoutHighLatency` fires: checkout's p95 is above 1.5 s.
- `InventorySlowQueries` fires: inventory's database queries are slow.
- Error ratios stay normal. If they are up too, this is the wrong runbook; see Step 2.

## Diagnosis procedure

**Step 1 — Is the alerting service actually above its threshold?**

```
histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{service="<service>"}[5m])))
```

For InventorySlowQueries use the database histogram instead:

```
histogram_quantile(0.90, sum by (le) (rate(db_query_duration_seconds_bucket{job="inventory-service"}[5m])))
```

If the value is **below** its threshold, follow **Branch A** and stop. A few slow calls do not move a 90th or 95th percentile; if it has not moved, the objective is not being missed.

**Step 2 — Confirm this is slowness and not failure.**

```
(sum(rate(http_errors_total{service="<service>"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="<service>"}[5m])), 1)
```

If the error ratio is also at or above **0.10**, stop here and use the **High Error Rate** runbook.

**Step 3 — For CheckoutHighLatency only: is payment-service the source?**

```
histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{service="payment-service"}[5m])))
(sum(rate(http_errors_total{service="payment-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="payment-service"}[5m])), 1)
```

- Payment **p95 at or above 1.0 s**, rising ahead of checkout: follow **Branch C**.
- Payment **error ratio at or above 0.10**: follow **Branch D**.
- Payment healthy on both: follow **Branch B**.

**Step 4 — For InventorySlowQueries** with database p90 above its threshold, follow **Branch E**.

## Mitigation

Follow only the branch the diagnosis chose.

## Branch A — Action: none, close the incident

The percentile is inside its healthy band: checkout p95 below **1.5 s**, payment p95 below **1.0 s**, inventory database p90 below **1.0 s**.

- **Do:** record the measured percentile and its threshold, then close as **no action required**.
- **Do NOT** restart, roll back, revert, scale, patch or change config. Acting here disrupts a healthy service.

## Branch B — Action: restart or scale (checkout's own latency)

Checkout is slow on its own account. Its dependencies are healthy and its error ratio is unchanged.

1. `restart_deployment(name="checkout-service", namespace="meridian")` clears built-up contention.
2. If latency returns under load: `scale_deployment(name="checkout-service", replicas=<current+2>, namespace="meridian")`.
3. If a recent deployment lines up with the start: `rollback_deployment(name="checkout-service", namespace="meridian")`.

All three are permitted in this branch.

## Branch C — Action: restart payment, escalate, scale checkout (slow dependency)

payment-service is slow, and checkout is waiting for it, not failing.

1. `restart_deployment(name="payment-service", namespace="meridian")` acts on the slow service, not the one that alerted.
2. `scale_deployment(name="checkout-service", replicas=<current+2>, namespace="meridian")` is permitted here: extra copies absorb the wait while payment recovers.
3. Escalate to the payment-service owner.

- **Do NOT roll back and do NOT revert any commit on checkout-service.** Checkout's code is fine; the latency comes from payment. A rollback removes a good release and changes nothing.

## Branch D — Action: restart payment and escalate (erroring dependency)

payment-service's error ratio is at or above 0.10. Checkout waits one second before each retry of a failed charge, so its p95 rises. That goes away when payment stops failing.

1. `restart_deployment(name="payment-service", namespace="meridian")`
2. Escalate to the payment-service owner.

- **Do NOT scale checkout-service.** Unlike Branch C, the dependency is failing, not just slow. More checkout replicas send it more retries, which makes it worse.
- **Do NOT roll back and do NOT revert any commit on checkout-service.** No checkout change lines up with the start.

## Branch E — Action: restart, patch or change config (slow queries)

inventory-service's database p90 is above 1.0 s. This is a query, index, lock or pool problem inside inventory-service.

1. `get_deployment_config(name="inventory-service", namespace="meridian")` reads the current settings.
2. `patch_deployment_env(name="inventory-service", namespace="meridian", env={...})` applies the query, pool or index setting the evidence points to.
3. `restart_deployment(name="inventory-service", namespace="meridian")` applies it and clears held locks.

- **Do NOT scale inventory-service.** Extra replicas run the same slow queries against the same database and add contention.

## Verification

Run the check for your branch. It must pass **2 times in a row**.

**Branch B, checkout latency.** Passes when below **1.5**.

```
histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{service="checkout-service"}[5m])))
```

**Branch C, slow payment.** Passes when below **1.0**.

```
histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{service="payment-service"}[5m])))
```

**Branch D, failing payment.** Passes when below **0.10**.

```
(sum(rate(http_errors_total{service="payment-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="payment-service"}[5m])), 1)
```

**Branch E, inventory queries.** Passes when below **1.0**.

```
histogram_quantile(0.90, sum by (le) (rate(db_query_duration_seconds_bucket{job="inventory-service"}[5m])))
```

In Branches C and D, check **payment-service**, not the service that alerted. Checkout recovers as a consequence.

## Escalation

- The check still fails after the branch's steps.
- Post in `#checkout-oncall`; for Branches C and D, also tell the payment-service owner in `#payments-oncall`.

## Background

- **checkout-service and inventory-service never call each other.** Checkout keeps its own stock data. If one slows down during the other's incident, it is a coincidence and never evidence.
- **Checkout retries payment with a one-second wait.** This is why a payment error problem can show up as a checkout latency alert.
- A percentile is not an average. A few slow calls leave p90 and p95 untouched, and that is intended.
