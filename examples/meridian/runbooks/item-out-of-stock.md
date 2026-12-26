# Item is out of stock

**Alert Name:** No alert
**Service:** inventory-service
**Area:** Inventory
**Incident Type:** stock
**Severity:** info
**Owner Team:** Inventory & Catalog
**Escalation Channel:** #all-meridian

## Summary

A product can't be ordered because its stock count is zero. This is a business matter, not a fault in the software. No technical change will help.

## Symptoms

- A customer or a colleague reports that one product can't be ordered.
- Other products work normally.
- No alert covers this.

## Diagnosis procedure

**Step 1. Which items are out of stock?**

```
min(inventory_stock_level) by (item_id)
```

A result of 0 means the item is sold out.

**Step 2. Is inventory itself healthy?**

```
(sum(rate(http_errors_total{service="inventory-service"}[5m])) or vector(0)) + 0 * sum(rate(http_requests_total{service="inventory-service"}[5m]))
```

- Below 0.5: go to **Branch A**.
- At or above 0.5: use the page **Inventory lookups are failing**.

## Branch A — Action: escalate only (tell the stock team)

- **Do:** post the item number and its stock count in `#all-meridian`, and ask for more stock.
- **Do NOT** restart, roll back, scale or change any setting. The software is reporting the truth.

## Verification

The item can be ordered again when its result is **above 0**:

```
min(inventory_stock_level) by (item_id)
```

## Escalation

- Post in `#all-meridian`. Nobody needs to be woken for this.
