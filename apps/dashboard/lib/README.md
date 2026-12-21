# Dashboard `lib`

Small, app-wide modules that are not React components.

## Contents

- [auth-context.tsx](auth-context.tsx) — `AuthProvider`, `useAuth`, and the
  `api` client every page uses. The access token lives in memory only; the
  refresh token is an httpOnly cookie the page cannot read. On load, and on
  any 401, the client mints a new access token from that cookie (one refresh
  in flight at a time) and retries; when that fails it signs the user out.
- [useLiveStream.ts](useLiveStream.ts) — the live incident and insight
  streams. One WebSocket per stream path is shared by every subscriber,
  mints a fresh ticket on each connect, and resumes from the last cursor.
  Compare its `received` counter, not `events.length`, to notice new events;
  history the server backfills (`replay`) is shown but never counted.
- [console.ts](console.ts) — API payload types and formatting helpers shared
  by the routes.

## Related Docs

- [../README.md](../README.md)
- [../app/README.md](../app/README.md)
