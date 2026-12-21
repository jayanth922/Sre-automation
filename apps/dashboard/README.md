# Operator console

This Next.js application is the human-facing view of Sentinel's persisted
state. It covers first-run claim and authentication, cluster configuration,
incident and investigation detail, remediation approvals, services, SLOs,
runbooks, jobs, audit records, and organization membership.

The console does not run a separate free-form agent. It reads and updates the
same authenticated API, incident timeline, approval records, and live event
stream used by the durable workflow.

## One origin

The browser only ever talks to the console's own origin. [`proxy.ts`](proxy.ts)
forwards `/api/`, `/auth/` and `/ws/` (WebSocket upgrades included) to
`API_URL`, which the server reads per request, so one build runs under
Compose, the raw manifests and Helm without rebuilding. Nothing about the
API's location is baked into the bundle, and there is no CORS to configure.
Behind the Helm ingress, `/ws` goes to the API directly; the console's
WebSocket URL is the same either way.

| Variable | Read by | Default |
|---|---|---|
| `API_URL` | the console server, per request | `http://localhost:8080` |
| `PORT`, `HOSTNAME` | the standalone server, at start | `3000`, `0.0.0.0` in the image |

## Development

```bash
cd apps/dashboard
npm ci
API_URL=http://localhost:8080 npm run dev
```

Node 24, as in the image and CI. Quality gates (CI runs all three):

```bash
npx tsc --noEmit
npm run lint
npm run build
```

`npm run build` emits a standalone server, which is what the image runs.
`npm start` copies the static assets beside it and starts it (`next start`
does not support standalone output):

```bash
API_URL=http://localhost:8080 npm start
```

The development server uses port 3000. The local Compose stack publishes the
console on port 3002.

## Structure

- [`app/(auth)/`](app/%28auth%29/): claim, registration, login, and invitation
  acceptance.
- [`app/(dashboard)/`](app/%28dashboard%29/): authenticated operator routes.
- [`components/console/`](components/console/): the operator shell, shared
  presentation, and live incident notifications.
- [`lib/`](lib/): authenticated API client, live stream, and shared types.
- [`proxy.ts`](proxy.ts): API forwarding and the public/protected route
  boundary.
- [`next.config.ts`](next.config.ts): standalone output, proxy timeout, and
  security headers.

Styling is [`app/console.css`](app/console.css)'s `sx-*` classes; Tailwind
contributes only its preflight reset.

![Dashboard routing](../../docs/architecture/images/dashboard-routing.svg)

API payload types in the console intentionally mirror contracts in
[`src/backend/schemas.py`](../../src/backend/schemas.py). When changing a
cross-layer contract, update the API schema, UI type, and wiring tests together.
