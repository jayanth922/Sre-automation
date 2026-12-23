# Downstream Dependency Failure — Cascading Errors

**Alert Name:** PaymentProviderDown
**Service:** payment-service → checkout-service
**Incident Type:** dependency
**Severity:** high
**Owner Team:** Payments
**Escalation Channel:** #payments-oncall

## Summary

The external payment provider is unreachable. Meridian's own code is healthy; the services that alert are reporting someone else's outage.

Recovery depends on the provider coming back. The job here is to stop the damage spreading, hand off to the people who can fix it, and check the provider rather than the symptom.

## Symptoms

- `PaymentProviderDown` fires, and `payment_provider_up` reads 0.
- `checkout-service` returns 5xx errors with the reason `payment_dependency_failure`.
- The outage can also arrive as `CheckoutHighErrorRate`, because checkout reports provider failures as its own errors. The High Error Rate runbook sends that case here.

## Diagnosis procedure

**Step 1 — Confirm the provider is actually down.**

```
min(payment_provider_up{service="payment-service"})
```

- Returns **0**: the provider is down. Continue to Step 2.
- Returns **1**: this is not a provider outage. Use the **High Error Rate** runbook instead; the fault is inside a Meridian service.

**Step 2 — Confirm Meridian itself has not regressed.**

```
(sum(rate(http_errors_total{service="checkout-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="checkout-service"}[5m])), 1)
```

Then check that checkout's errors carry the provider's reason:

```
query_logs(logql='{service="checkout-service"} |= "payment_dependency_failure"', limit=5, start_time="<alert-start-minus-5m>", end_time="<alert-start-plus-5m>")
```

If the reasons point at the provider and no deployment lines up with the start, checkout has no fault of its own. Go on to the action below, and leave checkout alone.

## Mitigation — Action: restart payment, then escalate

1. `restart_deployment(name="payment-service", namespace="meridian")` clears connections and retries stuck against the dead provider, so payment-service recovers the moment the provider returns.
2. **Escalate to the payment provider's on-call.** This is the step that resolves the incident. Recovery is not in Meridian's control, so escalate early.
3. If a payment-service release lines up with the start, for example a change to provider endpoints, credentials or timeouts: `rollback_deployment(name="payment-service", namespace="meridian")`. Skip this step when no release lines up.

- **Do NOT scale any service.** The provider is down, not overloaded. More replicas open more connections to an endpoint that refuses all of them, and add retries.
- **Every step above is for payment-service. checkout-service is out of scope for this incident.** It is correctly reporting an upstream failure, so a fix aimed at it disrupts a healthy service and leaves the outage untouched.

## Verification

```
min(payment_provider_up{service="payment-service"})
```

Passes when **1 or more**, on **2 passes in a row**.

Check the **provider**, not checkout's error ratio. Checkout recovers up to 5 minutes later, because its ratio is a five-minute rate.

## Escalation

- Escalate to the payment provider's on-call straight away, as in the steps above.
- Post in `#payments-oncall` with the time the provider went down and checkout's error ratio.

## Background

- **`payment_provider_up` is the signal to trust.** It separates a provider outage from a payment-service fault, and the two need opposite fixes. Check it first on any payment alert.
- Always pass `namespace="meridian"`. The tools default to `demo-app`, which does not exist here.
