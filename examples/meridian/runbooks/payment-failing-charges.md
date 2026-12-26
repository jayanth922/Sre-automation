# Payment service is failing charges

**Alert Name:** PaymentServiceHighErrorRate, PaymentServiceUnhandledErrors
**Service:** payment-service
**Area:** Payments
**Incident Type:** high_error_rate
**Severity:** critical
**Owner Team:** Payments
**Escalation Channel:** #all-meridian

## Summary

Payment-service can't complete charges. It is healthy when fewer than **10%** of requests fail (0.10). Either the outside provider is down, or payment-service itself is at fault.

## Symptoms

- More than 10% of charge requests fail for 2 minutes.
- Checkout may raise an alert at the same time, because every order needs a charge.

## Diagnosis procedure

**Step 1. Is the failing share really at or above 0.10?**

```
(sum(rate(http_errors_total{service="payment-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="payment-service"}[5m])), 1)
```

- Below 0.10: go to **Branch A**.
- Empty result: go to **Branch B**.

**Step 2. Is the outside provider up?**

```
min(payment_provider_up{service="payment-service"})
```

A result of 0 means it is down: go to **Branch C**.

**Step 3. Which error is it?**

```
sum by (error_type) (rate(http_errors_total{service="payment-service"}[5m]))
```

- `provider_down`: go to **Branch C**.
- `card_declined`, `insufficient_funds` or `provider_timeout`: go to **Branch D**.
- `unhandled_exception`: go to **Branch E**.

## Branch A — Action: none, close the incident

Fewer than 10% of charges are failing. A few declined cards are normal.

- **Do:** write down the measured value and its limit, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: escalate only (no measurements)

Prometheus is not receiving data from the service, so its health is unknown. An empty result is not a zero.

- **Do:** report the service as **not measured** and escalate. Then follow the page **Metrics are missing**.
- **Do NOT** change anything. There is no evidence that the service itself is broken.

## Branch C — Action: restart payment, then escalate (provider down)

1. `restart_deployment(name="payment-service", namespace="meridian")`
2. Contact the payment provider's on-call. Only the provider can end the outage.

- **Do NOT** scale. More copies would call the same provider that is down.
- **Do NOT** change checkout. It is only reporting the failure.

## Branch D — Action: undo the release, or restart payment

The provider is up, so the fault is in payment-service.

A release lines up when it went live in the 30 minutes before the problem began. Check the deployment's rollout history and the pull requests merged just before that time.

1. If a release lines up: `rollback_deployment(name="payment-service", namespace="meridian")`
2. If no release lines up: `restart_deployment(name="payment-service", namespace="meridian")`
3. If neither helps, escalate to `#all-meridian`.

- **Do NOT** scale. Every copy fails the same share of charges.

## Branch E — Action: undo the release or fix the code

Payment's code is crashing on some requests. The stack trace in the logs names the file and line.

1. If a release lines up: `rollback_deployment(name="payment-service", namespace="meridian")`
2. If one commit caused it, open its revert: `create_revert_pr(name="payment-service")`
3. If no single commit caused it, open a fix for review: `create_fix_pr(name="payment-service")`

- **Do NOT** scale or only restart. The same code would crash again.

## Verification

Run the check for the branch you used. It must pass **2 times in a row**.

**Branches D and E.** The failing share is **below 0.10**:

```
(sum(rate(http_errors_total{service="payment-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="payment-service"}[5m])), 1)
```

**Branch C.** The provider is up when the result is **1**:

```
min(payment_provider_up{service="payment-service"})
```

Rates cover the last 5 minutes, so a value that is above the line but falling means the fix is working. Allow up to 5 minutes.

## Escalation

- Post in `#all-meridian` if charges still fail after the branch's steps.
- Include the failing share, the error name, and whether the provider is up.
