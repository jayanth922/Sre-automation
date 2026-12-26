# Payment provider is down

**Alert Name:** PaymentProviderDown
**Service:** payment-service
**Area:** Payments
**Incident Type:** dependency_outage
**Severity:** critical
**Owner Team:** Payments
**Escalation Channel:** #all-meridian

## Summary

The outside company that charges cards is not answering. Meridian's own code is healthy. Only the provider can end the outage, so tell them early and keep the shop ready for their return.

## Symptoms

- `payment_provider_up` reads 0.
- Payment-service fails with `provider_down`.
- Checkout fails with `payment_dependency_failure`.

## Diagnosis procedure

**Step 1. Is the provider down?**

```
min(payment_provider_up{service="payment-service"})
```

- Result is 1: go to **Branch A**.
- Empty result: go to **Branch B**.
- Result is 0: continue.

**Step 2. How many orders are failing?**

```
(sum(rate(http_errors_total{service="checkout-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="checkout-service"}[5m])), 1)
```

Put this number in the escalation message.

**Step 3. Did payment-service just change?**

A release lines up when it went live in the 30 minutes before the problem began. Check the deployment's rollout history and the pull requests merged just before that time.

- A payment-service release lines up: go to **Branch D**.
- No release lines up: go to **Branch C**.

## Branch A — Action: none, close the incident

The provider is answering again. If charges still fail, use the page **Payment service is failing charges**.

- **Do:** write down the measured value and its limit, then close as **no action needed**.
- **Do NOT** restart, roll back, revert, scale or change any setting. The service is healthy and each of these would disturb it.

## Branch B — Action: escalate only (no measurements)

Prometheus is not receiving data from the service, so its health is unknown. An empty result is not a zero.

- **Do:** report the service as **not measured** and escalate. Then follow the page **Metrics are missing**.
- **Do NOT** change anything. There is no evidence that the service itself is broken.

## Branch C — Action: restart payment, then escalate to the provider

1. `restart_deployment(name="payment-service", namespace="meridian")`
2. Contact the payment provider's on-call right away. This is the step that ends the incident.
3. Post in `#all-meridian` with the start time and the share of failing orders.

- **Do NOT** scale any service. The provider is down, not busy.
- **Do NOT** change checkout. It is only reporting the failure.

## Branch D — Action: roll back payment

A payment release may have changed the provider's address, credentials or timeout.

1. `rollback_deployment(name="payment-service", namespace="meridian")`
2. If the provider still reads 0, contact the provider's on-call.

- **Do NOT** change checkout.

## Verification

Run the check. It must pass **2 times in a row**.

Passes when the result is **1**:

```
min(payment_provider_up{service="payment-service"})
```

Check the provider, not checkout. Checkout's failing share takes up to 5 more minutes to fall.

## Escalation

- Contact the provider's on-call as soon as the outage is confirmed.
- If a restart does not bring it back, keep the incident open and wait for the provider. A second restart adds nothing.
