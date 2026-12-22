"use client"

import { useEffect, useState } from "react"
import { useRouter } from "next/navigation"
import { useAuth } from "@/lib/auth-context"
import { ErrorNote } from "@/components/console/ui"
import { AuthField, AuthShell } from "@/components/auth/AuthShell"

/**
 * Claiming a fresh install.
 *
 * Sentinel ships with no accounts and no configuration file. The first person
 * to open it creates the founding organisation and becomes its admin, and this
 * page then stops existing — which is why it checks before rendering anything.
 */
export default function SetupPage() {
  const router = useRouter()
  const { login } = useAuth()
  const [checking, setChecking] = useState(true)
  const [form, setForm] = useState({
    email: "",
    password: "",
    confirm: "",
    fullName: "",
    organizationName: "",
  })
  const [error, setError] = useState("")
  const [loading, setLoading] = useState(false)

  const set = (k: string, v: string) => setForm((f) => ({ ...f, [k]: v }))

  // An install is claimed exactly once. If someone already did it, this page
  // has nothing to offer and the sign-in form is the only useful destination.
  useEffect(() => {
    let cancelled = false
    fetch("/api/v1/setup/status")
      .then((res) => (res.ok ? res.json() : null))
      .then((status) => {
        if (cancelled) return
        if (status && !status.needs_setup) router.replace("/login")
        else setChecking(false)
      })
      .catch(() => {
        // Render the form anyway: the claim itself is authoritative and will
        // return 409 if the install turns out to be claimed already.
        if (!cancelled) setChecking(false)
      })
    return () => {
      cancelled = true
    }
  }, [router])

  const handleClaim = async (e: React.FormEvent) => {
    e.preventDefault()
    if (form.password !== form.confirm) {
      setError("The two passwords do not match.")
      return
    }
    setLoading(true)
    setError("")
    try {
      const res = await fetch("/api/v1/setup/claim", {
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
        throw new Error(data.detail || "Setup did not finish. Try again.")
      }
      const data = await res.json()
      // The claim signs you in, so there is no second trip through /login.
      login(data.access_token)
    } catch (err) {
      setError(err instanceof Error ? err.message : "Setup did not finish. Try again.")
    } finally {
      setLoading(false)
    }
  }

  if (checking) {
    return <AuthShell intro="Checking whether this installation is already set up." />
  }

  return (
    <AuthShell
      title="Set up Sentinel"
      intro="Create the first account. It becomes the admin of a new organization, and everyone after you joins by invitation. You connect clusters, Slack and the model afterwards, in Settings."
    >
      <form onSubmit={handleClaim} className="sx-form">
        <AuthField id="setup-org" label="Organization name" value={form.organizationName} onChange={(e) => set("organizationName", e.target.value)} placeholder="Platform Engineering" autoComplete="organization" required />
        <AuthField id="setup-name" label="Full name (optional)" value={form.fullName} onChange={(e) => set("fullName", e.target.value)} autoComplete="name" />
        <AuthField id="setup-email" label="Email" value={form.email} onChange={(e) => set("email", e.target.value)} type="email" autoComplete="username" required />
        <AuthField id="setup-password" label="Password" value={form.password} onChange={(e) => set("password", e.target.value)} type="password" minLength={8} autoComplete="new-password" help="At least 8 characters." required />
        <AuthField id="setup-confirm" label="Password again" value={form.confirm} onChange={(e) => set("confirm", e.target.value)} type="password" minLength={8} autoComplete="new-password" required />
        <div className="sx-note warn" style={{ margin: 0 }}>
          <b>Back up your encryption keys.</b> Sentinel keeps them in the <code>sentinel_keys</code> Docker volume. Back it
          up together with the database: without the keys, a restored database cannot read your saved credentials.
        </div>
        {error && <ErrorNote>{error}</ErrorNote>}
        <button className="sx-btn primary wide" type="submit" disabled={loading}>
          {loading ? "Creating your account" : "Create admin account"}
        </button>
      </form>
    </AuthShell>
  )
}
