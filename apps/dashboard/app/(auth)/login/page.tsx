"use client"

import { useEffect, useState } from "react"
import Link from "next/link"
import { useRouter } from "next/navigation"
import { useAuth } from "@/lib/auth-context"
import { ErrorNote } from "@/components/console/ui"
import { AuthField, AuthShell } from "@/components/auth/AuthShell"

export default function LoginPage() {
  const { login } = useAuth()
  const router = useRouter()
  const [email, setEmail] = useState("")
  const [password, setPassword] = useState("")
  const [error, setError] = useState("")
  const [loading, setLoading] = useState(false)

  // A brand-new install has no account to sign in with, so send the very
  // first visitor to the claim page instead of a form they cannot satisfy.
  useEffect(() => {
    let cancelled = false
    fetch("/api/v1/setup/status")
      .then((res) => (res.ok ? res.json() : null))
      .then((status) => {
        if (!cancelled && status?.needs_setup) router.replace("/setup")
      })
      .catch(() => {
        /* the API being unreachable is the login form's problem, not ours */
      })
    return () => {
      cancelled = true
    }
  }, [router])

  const handleLogin = async (e: React.FormEvent) => {
    e.preventDefault()
    setLoading(true)
    setError("")
    try {
      const formData = new URLSearchParams()
      formData.append("username", email)
      formData.append("password", password)
      const res = await fetch("/auth/token", {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: formData,
      })
      if (!res.ok) {
        const detail = (await res.json().catch(() => ({}))).detail
        throw new Error(
          res.status === 401
            ? "That email and password do not match an account."
            : res.status === 429
              ? "Too many attempts. Wait a minute and try again."
              : typeof detail === "string" ? detail : "Sign-in failed. Try again.",
        )
      }
      const data = await res.json()
      login(data.access_token)
    } catch (err) {
      setError(err instanceof Error ? err.message : "Sign-in failed. Try again.")
    } finally {
      setLoading(false)
    }
  }

  return (
    <AuthShell title="Sign in">
      <form onSubmit={handleLogin} className="sx-form" style={{ marginTop: 22 }}>
        <AuthField id="login-email" label="Email" value={email} onChange={(e) => setEmail(e.target.value)} type="email" autoComplete="username" required />
        <AuthField id="login-password" label="Password" value={password} onChange={(e) => setPassword(e.target.value)} type="password" autoComplete="current-password" required />
        {error && <ErrorNote>{error}</ErrorNote>}
        <button className="sx-btn primary wide" type="submit" disabled={loading}>
          {loading ? "Signing in" : "Sign in"}
        </button>
      </form>
      <p style={{ marginTop: 24 }}>
        Setting up a new organization? <Link href="/register" className="sx-link">Create an account</Link>
      </p>
    </AuthShell>
  )
}
