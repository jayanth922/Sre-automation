# Dashboard components

- [`console/`](console/): the operator shell (rail, page frame, cluster
  context), shared presentation primitives in `ui.tsx`, break-glass, and live
  incident toasts.

Keep API calls and tenant-aware behavior in route pages or the shell, not in
presentation primitives. Shared API access goes through `lib/auth-context.tsx`
so refresh, authorization headers, and error handling remain consistent.

Incident, metric, SLO, and account workflows live in their route pages under
`app/`. Do not add speculative shared components: extract one only after at
least one mounted route uses it.
