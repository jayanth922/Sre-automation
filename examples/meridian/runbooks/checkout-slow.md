# Checkout is slow

**Alert Name:** CheckoutHighLatency
**Service:** checkout-service
**Area:** Checkout
**Incident Type:** high_latency
**Severity:** warning
**Owner Team:** Checkout Platform
**Escalation Channel:** #all-meridian

## Summary

Orders go through but take too long. Checkout is healthy when 95% of requests finish in under **1.5 seconds**. Checkout waits for payment on every order, so the slow part is often payment.

## Symptoms

- The alert fires when the 95% time stays above 1.5 seconds for 3 minutes.
- Customers wait, but most orders succeed.

## Diagnosis procedure

**Step 1. Is checkout really slow?**

```
histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{service="checkout-service"}[5m])))
```

- Below 1.5: go to **Branch A**.
- Empty result: go to **Branch B**.

**Step 2. Is payment slow?**

```
histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{service="payment-service"}[5m])))
```

At or above 1.0 second: go to **Branch C**.

**Step 3. Is payment failing?**

```
(sum(rate(http_errors_total{service="payment-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="payment-service"}[5m])), 1)
```

At or above 0.10: go to **Branch D**.

**Step 4. Is checkout failing too?**

```
(sum(rate(http_errors_total{service="checkout-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="checkout-service"}[5m])), 1)
```

- At or above 0.10, with payment healthy: use the page **Checkout is failing orders**.
- Below 0.10, with payment healthy: go to **Branch E**.

## Branch A — Action: none, close the incident

95% of requests finish in under 1.5 seconds. A few slow requests are normal.

- **Do:** write down the measured value and its limit, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: escalate only (no measurements)

Prometheus is not receiving data from the service, so its health is unknown. An empty result is not a zero.

- **Do:** report the service as **not measured** and escalate. Then follow the page **Metrics are missing**.
- **Do NOT** change anything. There is no evidence that the service itself is broken.

## Branch C — Action: restart payment (payment is slow)

Checkout is waiting for payment.

1. `restart_deployment(name="payment-service", namespace="meridian")`
2. If orders are piling up while payment recovers: `scale_deployment(name="checkout-service", namespace="meridian", replicas=2)`
3. Escalate to the Payments team in `#all-meridian`.

- **Do NOT** roll back or revert checkout. Its code is not the cause.

## Branch D — Action: restart payment and escalate (payment is failing)

Checkout waits one second before it retries a failed payment. Those waits make it look slow.

1. `restart_deployment(name="payment-service", namespace="meridian")`
2. Escalate to the Payments team in `#all-meridian`. If the provider is down, use the page **Payment provider is down**.

- **Do NOT** scale checkout. More copies send more retries to a service that is already failing.
- **Do NOT** roll back or revert checkout.

## Branch E — Action: restart, undo the release or scale checkout

Payment is healthy, so the delay is inside checkout.

A release lines up when it went live in the 30 minutes before the problem began. Check the deployment's rollout history and the pull requests merged just before that time.

1. If a release lines up: `rollback_deployment(name="checkout-service", namespace="meridian")`
2. If no release lines up: `restart_deployment(name="checkout-service", namespace="meridian")`
3. If it is slow only because there are far more requests than usual: `scale_deployment(name="checkout-service", namespace="meridian", replicas=2)`

## Verification

Run the check for the branch you used. It must pass **2 times in a row**.

**Branches C and D.** Payment's 95% time is **below 1.0**:

```
histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{service="payment-service"}[5m])))
```

**Branches C and D.** Payment's failing share is **below 0.10**:

```
(sum(rate(http_errors_total{service="payment-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="payment-service"}[5m])), 1)
```

**All branches.** Checkout's 95% time is **below 1.5**:

```
histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{service="checkout-service"}[5m])))
```

Rates cover the last 5 minutes, so a value that is above the line but falling means the fix is working. Allow up to 5 minutes.

## Escalation

- Post in `#all-meridian` if checkout is still slow after the branch's steps.
- Include both 95% times and what you tried.

## Background

- "95% time" is also written as p95. It ignores the slowest 5% of requests, so a few slow orders do not move it.
- Checkout does not call inventory-service. Slow inventory queries are not the reason checkout is slow.
