"use client"

import React, { createContext, useCallback, useContext, useEffect, useMemo, useState } from "react"
import { usePathname, useRouter } from "next/navigation"
import axios from "axios"

import { PUBLIC_PAGES } from "./public-pages"

// ---------------------------------------------------------------------------
// Types
// ---------------------------------------------------------------------------

export interface AuthUser {
  user_id: string
  email: string
  org_id: string
  role: string
}

interface AuthContextValue {
  user: AuthUser | null
  /** Whether to offer controls that change things. The server decides again. */
  isAdmin: boolean
  login: (token: string) => void
  /** Ends the session on the server. Resolves to why it could not, or null. */
  logout: () => Promise<string | null>
}

// ---------------------------------------------------------------------------
// JWT decode (no validation — the server validates; we only read claims)
// ---------------------------------------------------------------------------

function decodeJwt(token: string): AuthUser | null {
  try {
    const payload = token.split(".")[1]
    if (!payload) return null
    const json = atob(payload.replace(/-/g, "+").replace(/_/g, "/"))
    const claims = JSON.parse(json) as Record<string, unknown>
    return {
      user_id: String(claims.user_id ?? claims.sub ?? ""),
      email: String(claims.email ?? claims.sub ?? ""),
      org_id: String(claims.org_id ?? ""),
      role: String(claims.role ?? "member"),
    }
  } catch {
    return null
  }
}

// ---------------------------------------------------------------------------
// Access token lives in memory only (never localStorage → no XSS token theft).
// The refresh token is an httpOnly cookie the browser can't read.
// ---------------------------------------------------------------------------

let accessToken: string | null = null

export const api = axios.create({ baseURL: "/api/v1", withCredentials: true })

api.interceptors.request.use(async (config) => {
  // Every page load starts with no access token. React runs a page's effects
  // before the AuthProvider's, so without this the page's first requests go
  // out bare, 401, and are sent again after the refresh: twice the traffic
  // and a console full of errors on every load.
  if (!PUBLIC_PAGES.has(window.location.pathname)) await restoreSession()
  if (accessToken) {
    config.headers = config.headers ?? {}
    config.headers["Authorization"] = `Bearer ${accessToken}`
  }
  return config
})

// Mints the load's first access token from the refresh cookie, once. Every
// caller before it settles waits on the same request.
let sessionRestored = false
async function restoreSession(): Promise<void> {
  if (sessionRestored || accessToken) return
  await refreshAccessToken()
  sessionRestored = true
}

// Single-flight refresh so concurrent 401s don't stampede /auth/refresh.
let refreshPromise: Promise<string | null> | null = null
// The server refused the session, as opposed to not answering. Only then is
// the cookie gone too; with it still here /login would lead straight back.
let sessionRefused = false
function refreshAccessToken(): Promise<string | null> {
  if (!refreshPromise) {
    refreshPromise = axios
      .post("/auth/refresh", {}, { withCredentials: true })
      .then((r) => {
        accessToken = r.data.access_token as string
        sessionRefused = false
        return accessToken
      })
      .catch((e) => {
        accessToken = null
        sessionRefused = axios.isAxiosError(e) && e.response?.status === 401
        return null
      })
      .finally(() => {
        refreshPromise = null
      })
  }
  return refreshPromise
}

let onAuthFail: () => void = () => {}

// Told when the session ends, by sign-out or by the server refusing it, so
// that whatever holds a connection on its behalf can drop it.
const sessionEndListeners = new Set<() => void>()
export function onSessionEnd(listener: () => void): void {
  sessionEndListeners.add(listener)
}
function endSession() {
  accessToken = null
  sessionEndListeners.forEach((listener) => listener())
}

// A full page load, not router.push. The router remembers where a link led: once
// /login was followed while signed in it means the dashboard, and signing out
// went back there. Loading the page also drops everything the last user saw.
function leaveForLogin() {
  window.location.assign("/login")
}

api.interceptors.response.use(
  (r) => r,
  async (error) => {
    const original = error.config
    if (error.response?.status === 401 && original && !original._retry) {
      original._retry = true
      const t = await refreshAccessToken()
      if (t) {
        original.headers = original.headers ?? {}
        original.headers["Authorization"] = `Bearer ${t}`
        return api(original)
      }
      if (sessionRefused) onAuthFail()
    }
    return Promise.reject(error)
  },
)

// ---------------------------------------------------------------------------
// Context
// ---------------------------------------------------------------------------

const AuthContext = createContext<AuthContextValue | null>(null)

export function AuthProvider({ children }: { children: React.ReactNode }) {
  const router = useRouter()
  const isPublicPage = PUBLIC_PAGES.has(usePathname())
  const [user, setUser] = useState<AuthUser | null>(null)

  useEffect(() => {
    onAuthFail = () => {
      endSession()
      setUser(null)
      if (!window.location.pathname.startsWith("/login")) leaveForLogin()
    }
  }, [])

  useEffect(() => {
    if (isPublicPage) return
    // Bootstrap: the access token is in memory only, so on every load we try to
    // mint one from the refresh cookie. Failure just means "not logged in".
    // Shared with the request interceptor, so the load refreshes once.
    void restoreSession().then(() => {
      if (accessToken) setUser(decodeJwt(accessToken))
    })
  }, [isPublicPage])

  const login = useCallback(
    (newToken: string) => {
      accessToken = newToken
      setUser(decodeJwt(newToken))
      router.push("/")
    },
    [router],
  )

  const logout = useCallback(async () => {
    // A refresh in flight would hand this browser a new cookie after the
    // server had cleared the old one.
    if (refreshPromise) await refreshPromise
    try {
      await axios.post("/auth/logout", {}, {
        withCredentials: true,
        headers: accessToken ? { Authorization: `Bearer ${accessToken}` } : {},
      })
    } catch {
      // The session is still live on the server and its cookie is still here:
      // showing the login page would only look signed out.
      return "Couldn’t sign you out: the server did not confirm it. You are still signed in. Try again."
    }
    endSession()
    setUser(null)
    leaveForLogin()
    return null
  }, [])

  const value = useMemo<AuthContextValue>(() => ({ user, isAdmin: user?.role === "admin", login, logout }), [user, login, logout])

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}

export function useAuth(): AuthContextValue {
  const ctx = useContext(AuthContext)
  if (!ctx) throw new Error("useAuth must be used inside <AuthProvider>")
  return ctx
}
