// Pages that work without a session. proxy.ts lets them through signed out, and
// AuthProvider does not ask for a session on them: signed out, that request is
// a certain 401 on every load.
// /setup is public because an unclaimed install has no account to sign in
// with; the page itself redirects away once the install has been claimed.
// /accept-invite is public for the same reason: the invitee has no account
// yet, so bouncing them to /login would make the invitation unusable.
export const PUBLIC_PAGES = new Set(["/login", "/register", "/setup", "/accept-invite"])
