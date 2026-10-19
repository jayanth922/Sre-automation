import { NextResponse } from "next/server"
import type { NextRequest } from "next/server"

// Everything the browser sends under these prefixes belongs to the Sentinel
// API, including the /ws live streams (Next proxies WebSocket upgrades too).
// The console therefore talks to one origin, and needs no CORS and no
// build-time knowledge of where the API lives.
const API_PREFIXES = ["/api/", "/auth/", "/ws/"]

// Read per request, not at module load or in next.config: the production
// image is built once and pointed at an API by its runtime environment.
function apiOrigin(): string {
  return process.env.API_URL || "http://localhost:8080"
}

// /setup is public because an unclaimed install has no account to sign in
// with; the page itself redirects away once the install has been claimed.
// /accept-invite is public for the same reason: the invitee has no account
// yet, so bouncing them to /login would make the invitation unusable.
const PUBLIC_PAGES = new Set(["/login", "/register", "/setup", "/accept-invite"])
const SIGNED_OUT_ONLY = new Set(["/login", "/register", "/setup"])

export function proxy(request: NextRequest) {
  const { pathname, search } = request.nextUrl

  if (API_PREFIXES.some((prefix) => pathname.startsWith(prefix))) {
    return NextResponse.rewrite(new URL(`${pathname}${search}`, apiOrigin()))
  }

  // Presence of the httpOnly refresh cookie = has a session (the access token
  // lives in memory client-side, so it can't be checked here). The server
  // still validates every request, and expires the cookie when it refuses a
  // refresh; this only drives redirects.
  const hasSession = request.cookies.has("sentinel_refresh")

  if (!hasSession && !PUBLIC_PAGES.has(pathname) && !pathname.startsWith("/_next")) {
    return NextResponse.redirect(new URL("/login", request.url))
  }

  if (hasSession && SIGNED_OUT_ONLY.has(pathname)) {
    return NextResponse.redirect(new URL("/", request.url))
  }

  return NextResponse.next()
}

export const config = {
  // Static assets and the favicon never need the session check or the API.
  matcher: ["/((?!_next/static|_next/image|favicon.ico).*)"],
}
