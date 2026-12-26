# Checkout payments are failing

**Alert Name:** PaymentFailureSpike
**Service:** checkout-service
**Area:** Checkout
**Incident Type:** high_error_rate
**Severity:** critical
**Owner Team:** Checkout Platform
**Escalation Channel:** #all-meridian

## Summary

Checkout is recording failed payments. It normally records almost none. The alert fires above **0.5 failures a second**, and the problem is over when the rate is below **0.4**.

The count is made by checkout, not by payment-service. Find out which of the two is at fault before you act.

## Symptoms

- Payment failures climb suddenly.
- Customers see "Payment failed" or a server error when they pay.

## Diagnosis procedure

**Step 1. How many payments are failing each second?**

```
(sum(rate(payment_failures_total{job="checkout-service"}[5m])) or vector(0)) + 0 * sum(rate(http_requests_total{service="checkout-service"}[5m]))
```

- Below 0.4: go to **Branch A**.
- Empty result: go to **Branch B**.

**Step 2. Is payment-service itself failing?**

```
(sum(rate(http_errors_total{service="payment-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="payment-service"}[5m])), 1)
```

At or above 0.10: go to **Branch C**.

**Step 3. What reason does checkout give?**

```
sum by (reason) (rate(payment_failures_total{job="checkout-service"}[5m]))
```

- `db_timeout`, `db_connection_refused` or `db_pool_exhausted`: go to **Branch D**.
- `payment_gateway_timeout`, `card_declined`, `fraud_detected` or `gateway_unavailable`: go to **Branch E**.

## Branch A — Action: none, close the incident

Fewer than 0.4 payments fail each second. A few declined cards are normal.

- **Do:** write down the measured value and its limit, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: escalate only (no measurements)

Prometheus is not receiving data from the service, so its health is unknown. An empty result is not a zero.

- **Do:** report the service as **not measured** and escalate. Then follow the page **Metrics are missing**.
- **Do NOT** change anything. There is no evidence that the service itself is broken.

## Branch C — Action: restart payment, then escalate

Payment-service is failing, and checkout is only counting it.

1. `restart_deployment(name="payment-service", namespace="meridian")`
2. Escalate to the Payments team in `#all-meridian`.

- **Do NOT** roll back or scale checkout.

## Branch D — Action: restart checkout (database connections)

1. `restart_deployment(name="checkout-service", namespace="meridian")`
2. If the errors return, escalate to the database owner.

- **Do NOT** scale. Every new copy opens more connections to the same database.

## Branch E — Action: undo the release, or restart checkout

Payment-service is healthy, so the fault is in checkout's own payment step.

A release lines up when it went live in the 30 minutes before the problem began. Check the deployment's rollout history and the pull requests merged just before that time.

1. If a release lines up: `rollback_deployment(name="checkout-service", namespace="meridian")`
2. If the bad change is a merged commit, open its revert: `create_revert_pr(name="checkout-service")`
3. If no release lines up: `restart_deployment(name="checkout-service", namespace="meridian")`

- **Do NOT** scale. Every copy fails the same share of payments.

## Verification

Run the check for the branch you used. It must pass **2 times in a row**.

**All branches.** Failed payments a second are **below 0.4**:

```
(sum(rate(payment_failures_total{job="checkout-service"}[5m])) or vector(0)) + 0 * sum(rate(http_requests_total{service="checkout-service"}[5m]))
```

**Branch C.** Payment's failing share is **below 0.10**:

```
(sum(rate(http_errors_total{service="payment-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="payment-service"}[5m])), 1)
```

Rates cover the last 5 minutes, so a value that is above the line but falling means the fix is working. Allow up to 5 minutes.

## Escalation

- Post in `#all-meridian` if payments still fail after the branch's steps.
- Include the failure rate, the reason, and what you tried.
