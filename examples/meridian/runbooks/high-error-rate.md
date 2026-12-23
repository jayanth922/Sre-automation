# High Error Rate — Elevated 5xx / Application Errors

**Alert Name:** CheckoutHighErrorRate, PaymentServiceHighErrorRate, PaymentFailureSpike, InventoryHighErrorRate
**Service:** checkout-service / payment-service / inventory-service
**Incident Type:** high_error_rate
**Severity:** critical
**Owner Team:** Checkout Platform
**Escalation Channel:** #checkout-oncall

## Summary

Four different faults raise these alerts, and they need four different fixes. Work the diagnosis in order and stop at the first branch that matches. The wrong action makes the outage worse.

Act only at or above these thresholds, which are the alert rules' own. Below them the service is healthy.

- checkout-service error ratio: **0.10** (normally about 0)
- payment-service error ratio: **0.10** (normally about 0)
- inventory-service error rate: **0.5 errors/sec** (normally about 0.2 errors/sec, a 3.3% ratio)

## Symptoms

- One of this runbook's alerts fires for checkout, payment or inventory.
- Requests fail with 5xx errors, and the logs give a reason for each failure.

## Diagnosis procedure

**Step 1 — Is it actually above its threshold?**

```
(sum(rate(http_errors_total{service="<service>"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="<service>"}[5m])), 1)
```

If the value is **below** its threshold, follow **Branch A** and stop.

A service with no errors since its pod started counts as zero. An **empty** answer means the service is not being scraped: report it as not measured.

**Step 2 — Are there more errors only because there are more requests?**

```
sum(rate(http_requests_total{service="<service>"}[5m]))
```

If requests have risen and the ratio from Step 1 is still normal, the service is failing the same share of a larger load. That is a traffic shift, not a fault: follow **Branch B**.

**Step 3 — Is the external payment provider down?**

```
min(payment_provider_up{service="payment-service"})
```

If this returns **0**, follow **Branch C**. This holds whether the alert is on payment or checkout, because checkout reports provider failures as its own 5xx.

**Step 4 — Are the errors from the database?**

```
query_logs(logql='{service="<service>"} |= "db_pool_exhausted"', limit=5, start_time="<alert-start-minus-5m>", end_time="<alert-start-plus-5m>")
query_logs(logql='{service="<service>"} |= "db_connection_refused"', limit=5, start_time="<alert-start-minus-5m>", end_time="<alert-start-plus-5m>")
query_logs(logql='{service="<service>"} |= "db_timeout"', limit=5, start_time="<alert-start-minus-5m>", end_time="<alert-start-plus-5m>")
```

If any of the three returns lines, follow **Branch D**.

The log label is `service`, not `app`. If an answer says `selector_valid: false`, the selector was wrong and the empty result is not evidence. Fix it and run it again.

**Step 5 — Otherwise the fault is in this service's own code or config.** Follow **Branch E**.

## Mitigation

Follow only the branch the diagnosis chose.

## Branch A — Action: none, close the incident

The value is below its threshold: checkout below **0.10**, payment below **0.10**, inventory below **0.5 errors/sec**. The service is inside its healthy band.

- **Do:** record the measured value and its threshold, then close as **no action required**.
- **Do NOT** restart, roll back, revert, scale, patch or change config. There is no fault to fix, and each of these disrupts a healthy service.

## Branch B — Action: escalate only (traffic shift)

Errors rise with requests and the failing share is unchanged. The callers cause these errors, typically by asking for items that do not exist, and the service is behaving correctly.

- **Do:** escalate to the service owner with the request rate and error ratio, so the source of the traffic can be found.
- **Do NOT** restart, roll back, revert, scale, patch or change config. Scaling would only serve more of the same errors.

## Branch C — Action: restart, then escalate (provider outage)

`payment_provider_up` is 0, so the failure is outside Meridian. Checkout errors carry the reason `payment_dependency_failure`.

1. `restart_deployment(name="payment-service", namespace="meridian")` clears connections stuck against the dead provider.
2. Escalate to the payment provider's on-call. Recovery depends on them.

- **Do NOT roll back checkout-service and do NOT revert any checkout commit.** No checkout code changed, so a rollback removes a good version while the outage continues.
- **Do NOT scale.** More replicas mean more connections to a provider that is down.

If the alert was `PaymentProviderDown`, use the **Downstream Dependency Failure** runbook. It covers the payment-service release case left out here.

## Branch D — Action: restart and config change (database connectivity)

The error reasons are `db_connection_refused`, `db_timeout` or `db_pool_exhausted`. These come from the database, not from a bad release.

1. `get_deployment_config(name="<service>", namespace="meridian")` reads the current pool settings.
2. If the pool is exhausted, raise it: `patch_deployment_env(name="<service>", namespace="meridian", env={"DB_POOL_SIZE": "<larger value>"})`
3. `restart_deployment(name="<service>", namespace="meridian")` drops half-open connections and applies the new pool.
4. If errors persist after verification, escalate to the database owner.

- **Do NOT revert a commit.** No commit introduced this, and a revert will not clear the connection errors.
- **Do NOT scale.** Each new replica opens its own pool against the same database and makes exhaustion worse.

## Branch E — Action: roll back the change (service-side regression)

The fault is in this service. The provider is up, the database is healthy, and the reasons come from the gateway or the charge: `payment_gateway_timeout`, `card_declined`, `fraud_detected`, `gateway_unavailable`, `insufficient_funds` or `provider_timeout`.

1. Find the change that lines up with the start: the latest deployment or release of the failing service.
2. `rollback_deployment(name="<service>", namespace="meridian")` is the main action. Prefer it over everything else.
3. If no deployment lines up with the start: `restart_deployment(name="<service>", namespace="meridian")`.
4. If neither recovers within two verification passes, escalate.

- **Do NOT scale.** A high error ratio is not a capacity problem. More replicas run the same failing code and leave the ratio unchanged.

## Verification

Run the check for your alert or branch. It must pass **2 times in a row**.

**CheckoutHighErrorRate.** Passes when below **0.10**.

```
(sum(rate(http_errors_total{service="checkout-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="checkout-service"}[5m])), 1)
```

**PaymentServiceHighErrorRate.** Passes when below **0.10**.

```
(sum(rate(http_errors_total{service="payment-service"}[5m])) or vector(0)) / clamp_min(sum(rate(http_requests_total{service="payment-service"}[5m])), 1)
```

**PaymentFailureSpike.** Passes when below **0.4**.

```
sum(rate(payment_failures_total{job="checkout-service"}[5m]))
```

**InventoryHighErrorRate.** Passes when below **0.5**.

```
(sum(rate(http_errors_total{service="inventory-service"}[5m])) or vector(0)) + 0 * sum(rate(http_requests_total{service="inventory-service"}[5m]))
```

**Branch C, the provider.** Passes when **1 or more**.

```
min(payment_provider_up{service="payment-service"})
```

Each rate covers 5 minutes, so it keeps falling for up to 5 minutes after the fault ends. A value above the line but dropping is recovery in progress, not a failed fix.

## Escalation

- The check still fails after the branch's steps.
- Post in `#checkout-oncall` with the measured value and what you tried.

## Background

- **checkout-service never calls inventory-service.** Slow inventory queries during a checkout incident are a coincidence, never a cause.
- **`payment_failures_total{job="checkout-service"}` is counted by checkout**, despite its name. Check payment-service's own error ratio before blaming it.
- Checkout retries many failed payments, so a payment fault can show up as slow checkout rather than checkout errors. See the High Latency runbook.
