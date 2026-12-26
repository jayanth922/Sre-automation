# Start here: pick the right runbook

**Alert Name:** All alerts
**Service:** all Meridian services
**Area:** Start here
**Incident Type:** triage
**Severity:** info
**Owner Team:** Core Platform
**Escalation Channel:** #all-meridian

## Summary

Each page in this library covers one problem. Find the alert below, open its page, and work from top to bottom.

## Find the page by alert

- **CheckoutHighErrorRate:** Checkout is failing orders
- **CheckoutHighLatency:** Checkout is slow
- **CheckoutMemoryApproachingLimit:** Checkout is leaking memory
- **PaymentFailureSpike:** Checkout payments are failing
- **PaymentServiceHighErrorRate, PaymentServiceUnhandledErrors:** Payment service is failing charges
- **PaymentProviderDown:** Payment provider is down
- **InventorySlowQueries:** Inventory database queries are slow
- **InventoryHighErrorRate:** Inventory lookups are failing
- **InventoryMemoryApproachingLimit:** Inventory memory is growing
- **PodOOMKilled:** Container ran out of memory
- **PodCrashLooping:** Service keeps crashing
- **NodeUnderResourcePressure:** Node is short on resources

## Find the page by what you see

These problems have no alert of their own.

- A new pod says `ErrImagePull` or `ErrImageNeverPull`: **Image can't be pulled**
- A service is using all of its CPU: **CPU is at its limit**
- Trouble began right after a release: **Release went wrong**
- A chart or a query is empty: **Metrics are missing**
- A service has no running pods: **Service isn't running**
- One product can't be ordered: **Item is out of stock**

## How the shop fits together

- **api-gateway** takes customer requests and passes them on.
- **checkout-service** handles orders. For every order it calls payment-service.
- **payment-service** charges the card through an outside payment provider.
- **inventory-service** answers stock questions and reads the stock database.

Checkout and inventory do not call each other. If both have trouble at once, treat it as two separate problems.

## How to use a page

1. Run the diagnosis steps in order.
2. Stop at the first branch that matches.
3. Take the action in that branch only. The other branches are for other causes.
4. Run the verification check until it passes twice in a row.
5. If it does not pass, escalate.

## Rules for every incident

- Measure first. If the value is inside its limit, close the incident without a change.
- An empty query result means **not measured**. It does not mean zero.
- Fix the service that is broken, which is not always the service that raised the alert.
- Every service runs in the namespace `meridian`.

## Escalation

- Post in `#all-meridian` and name the team that owns the service.
- Checkout: Checkout Platform
- Payments: Payments
- Inventory: Inventory & Catalog
- Anything else, or not sure: Core Platform
