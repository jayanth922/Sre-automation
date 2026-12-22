"use client"

import { useEffect, useState } from "react"
import { useRouter } from "next/navigation"
import Link from "next/link"
import { ErrorNote } from "@/components/console/ui"
import { AuthField, AuthShell } from "@/components/auth/AuthShell"

export default function RegisterPage() {
  const router = useRouter()
  const [form, setForm] = useState({ email: "", password: "", fullName: "", organizationName: "" })
  const [error, setError] = useState("")
  const [loading, setLoading] = useState(false)
  const [closed, setClosed] = useState<boolean | null>(null)

  const set = (k: string, v: string) => setForm((f) => ({ ...f, [k]: v }))

  // Two things make this page moot: an install nobody has claimed yet (the
  // claim page handles that, and signs you in afterwards) and an install that
  // has been claimed, where joining is by invitation only.
  useEffect(() => {
    let cancelled = false
    fetch("/api/v1/setup/status")
      .then((res) => (res.ok ? res.json() : null))
      .then((status) => {
        if (cancelled || !status) return
        if (status.needs_setup) router.replace("/setup")
        else setClosed(!status.open_registration)
      })
      .catch(() => {
        if (!cancelled) setClosed(false)
      })
    return () => {
      cancelled = true
    }
  }, [router])

  const handleRegister = async (e: React.FormEvent) => {
    e.preventDefault()
    setLoading(true)
    setError("")
    try {
      const res = await fetch("/auth/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          email: form.email,
          password: form.password,
          full_name: form.fullName,
          org_name: form.organizationName,
        }),
      })
      if (!res.ok) {
        const data = await res.json().catch(() => ({}))
        throw new Error(data.detail || "The account could not be created. Try again.")
      }
      router.push("/login")
    } catch (err) {
      setError(err instanceof Error ? err.message : "The account could not be created. Try again.")
    } finally {
      setLoading(false)
    }
  }

  if (closed) {
    return (
      <AuthShell title="Registration is closed" intro="This installation is already set up, and people join by invitation. Ask one of its admins to send you a link.">
        <Link href="/login" className="sx-btn primary">Sign in</Link>
      </AuthShell>
    )
  }

  return (
    <AuthShell
      title="Create your account"
      intro="This creates a new organization with you as its admin. To join one that exists, ask its admin for an invitation instead: typing its name here makes a separate organization."
    >
      <form onSubmit={handleRegister} className="sx-form">
        <AuthField id="reg-org" label="Organization name" value={form.organizationName} onChange={(e) => set("organizationName", e.target.value)} autoComplete="organization" required />
        <AuthField id="reg-name" label="Full name (optional)" value={form.fullName} onChange={(e) => set("fullName", e.target.value)} autoComplete="name" />
        <AuthField id="reg-email" label="Email" value={form.email} onChange={(e) => set("email", e.target.value)} type="email" autoComplete="username" required />
        <AuthField id="reg-password" label="Password" value={form.password} onChange={(e) => set("password", e.target.value)} type="password" minLength={8} autoComplete="new-password" help="At least 8 characters." required />
        {error && <ErrorNote>{error}</ErrorNote>}
        <button className="sx-btn primary wide" type="submit" disabled={loading}>
          {loading ? "Creating your account" : "Create account"}
        </button>
      </form>
      <p style={{ marginTop: 24 }}>
        Already have an account? <Link href="/login" className="sx-link">Sign in</Link>
      </p>
    </AuthShell>
  )
}
