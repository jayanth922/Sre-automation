# Checkout is failing orders

**Alert Name:** CheckoutHighErrorRate
**Service:** checkout-service
**Area:** Checkout
**Incident Type:** high_error_rate
**Severity:** critical
**Owner Team:** Checkout Platform
**Escalation Channel:** #all-meridian

## Summary

Customers get an error when they place an order. Checkout is healthy when fewer than **10%** of requests fail (0.10). The kind of error tells you which part is broken, so find that first.

## Symptoms

- The alert fires when more than 10% of checkout requests fail for 2 minutes.
- Checkout answers with a 500, 502 or 503 error.

## Diagnosis procedure

**Step 1. Is the failing share really at or above 0.10?**

```
(sum(rate(http_errors_total{service="checkout-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="checkout-service"}[5m])), 1)
```

- Below 0.10: go to **Branch A**.
- Empty result: go to **Branch B**.

**Step 2. Which error is it?**

```
sum by (error_type) (rate(http_errors_total{service="checkout-service"}[5m]))
```

- `payment_dependency_failure`: payment is answering with errors. Go to **Branch C**.
- `payment_unreachable`: payment is not answering at all. Go to **Branch D**.
- `db_timeout`, `db_connection_refused` or `db_pool_exhausted`: go to **Branch E**.
- `payment_gateway_timeout`, `card_declined`, `fraud_detected` or `gateway_unavailable`: go to **Branch F**.
- `inventory_hold_unavailable` or `unhandled_exception`: go to **Branch G**.

**Step 3. If the error comes from payment, is the outside provider up?**

```
min(payment_provider_up{service="payment-service"})
```

A result of 0 means the provider is down. That is still Branch C, and only the provider can fully end it.

## Branch A — Action: none, close the incident

Fewer than 10% of requests are failing. Checkout is inside its healthy range.

- **Do:** write down the measured value and its limit, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: escalate only (no measurements)

Prometheus is not receiving data from the service, so its health is unknown. An empty result is not a zero.

- **Do:** report the service as **not measured** and escalate. Then follow the page **Metrics are missing**.
- **Do NOT** change anything. There is no evidence that the service itself is broken.

## Branch C — Action: restart payment, then escalate

Checkout is only passing on payment's errors.

1. `restart_deployment(name="payment-service", namespace="meridian")`
2. Escalate to the Payments team in `#all-meridian`. If the provider is down, contact the provider too.

- **Do NOT** roll back, revert, restart or scale checkout. Its code is fine.
- **Do NOT** scale payment. More copies would fail in the same way.

## Branch D — Action: bring payment back

Payment has no running pod, so nothing answers checkout. Confirm it: the result is 0 or empty.

```
max(kube_deployment_status_replicas_available{deployment="payment-service"})
```

1. `scale_deployment(name="payment-service", namespace="meridian", replicas=1)`
2. If a pod exists but is stuck, use the page **Service keeps crashing** or **Image can't be pulled**.

- **Do NOT** change checkout. It recovers once payment answers.

## Branch E — Action: restart checkout (database connections)

Checkout can't get a working database connection. A restart drops the stuck connections.

1. `restart_deployment(name="checkout-service", namespace="meridian")`
2. If the errors return, escalate to the database owner.

- **Do NOT** revert a commit. The errors come from connections, not from code.
- **Do NOT** scale. Every new copy opens more connections to the same database.

## Branch F — Action: undo the release, or restart

Checkout's own payment step is failing while payment-service is healthy.

A release lines up when it went live in the 30 minutes before the problem began. Check the deployment's rollout history and the pull requests merged just before that time.

1. If a release lines up: `rollback_deployment(name="checkout-service", namespace="meridian")`
2. If the bad change is a merged commit, open its revert: `create_revert_pr(name="checkout-service")`
3. If no release lines up: `restart_deployment(name="checkout-service", namespace="meridian")`

- **Do NOT** scale. Every copy fails the same share of orders.

## Branch G — Action: fix the code

These two errors come from a mistake in checkout's code. Read the stack trace in the logs to find the line.

1. If one recent commit caused it, open its revert: `create_revert_pr(name="checkout-service")`
2. If no single commit caused it, open a fix for review: `create_fix_pr(name="checkout-service")`

- **Do NOT** restart or scale as the fix. The same code would fail again.

## Verification

Run the check for the branch you used. It must pass **2 times in a row**.

Passes when the result is **below 0.10**:

```
(sum(rate(http_errors_total{service="checkout-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="checkout-service"}[5m])), 1)
```

Rates cover the last 5 minutes, so a value that is above the line but falling means the fix is working. Allow up to 5 minutes.

## Escalation

- Post in `#all-meridian` if the check still fails after the branch's steps.
- Include the failing share, the error name, and what you tried.

## Background

- Checkout retries a failed payment, so trouble in payment can also appear as slow orders.
- Checkout does not call inventory-service. Slow inventory queries at the same time are a separate problem.
