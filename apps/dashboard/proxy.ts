import { NextResponse } from "next/server"
import type { NextRequest } from "next/server"

import { PUBLIC_PAGES } from "./lib/public-pages"

// Everything the browser sends under these prefixes belongs to the Sentinel
// API, including the /ws live streams (Next proxies WebSocket upgrades too).
// The console therefore talks to one origin, and needs no CORS and no
// build-time knowledge of where the API lives.
const API_PREFIXES = ["/api/", "/auth/", "/ws/", "/a2a/"]
// Other agents reach Sentinel at the same address: its public agent card, and
// the JSON-RPC endpoint. The API checks their token.
const AGENT_CARD = "/.well-known/agent-card.json"
const API_PATHS = new Set(["/a2a", AGENT_CARD])

// Read per request, not at module load or in next.config: the production
// image is built once and pointed at an API by its runtime environment.
function apiOrigin(): string {
  return process.env.API_URL || "http://localhost:8080"
}

const SIGNED_OUT_ONLY = new Set(["/login", "/register", "/setup"])

export function proxy(request: NextRequest) {
  const { pathname, search } = request.nextUrl

  if (API_PATHS.has(pathname) || API_PREFIXES.some((prefix) => pathname.startsWith(prefix))) {
    const target = new URL(`${pathname}${search}`, apiOrigin())
    if (pathname !== AGENT_CARD) return NextResponse.rewrite(target)
    // The card tells other agents which address to call. Next replaces
    // x-forwarded-host with its own host on the way to the API, so the address
    // the caller used travels under a separate name.
    const headers = new Headers(request.headers)
    headers.set(
      "x-sentinel-host",
      request.headers.get("x-forwarded-host") ?? request.headers.get("host") ?? "",
    )
    return NextResponse.rewrite(target, { request: { headers } })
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
