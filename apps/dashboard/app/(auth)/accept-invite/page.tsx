"use client"

import { Suspense, useEffect, useState } from "react"
import { useSearchParams } from "next/navigation"
import Link from "next/link"
import { ErrorNote } from "@/components/console/ui"
import { SignOut } from "@/components/console/SignOut"
import { AuthField, AuthShell } from "@/components/auth/AuthShell"

function AcceptInviteForm() {
  const params = useSearchParams()
  const [token, setToken] = useState("")
  const [form, setForm] = useState({ password: "", confirm: "", fullName: "" })
  const [error, setError] = useState("")
  const [loading, setLoading] = useState(false)
  const [done, setDone] = useState(false)

  const set = (k: string, v: string) => setForm((f) => ({ ...f, [k]: v }))

  // The token normally arrives in the link an administrator sends. There is no
  // email delivery, so it may equally reach the invitee as bare text — the
  // field stays editable either way.
  useEffect(() => {
    const fromUrl = params.get("token")
    if (fromUrl) setToken(fromUrl)
  }, [params])

  const handleAccept = async (e: React.FormEvent) => {
    e.preventDefault()
    if (form.password !== form.confirm) {
      setError("The two passwords do not match.")
      return
    }
    setLoading(true)
    setError("")
    try {
      const res = await fetch("/api/v1/invitations/accept", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          token: token.trim(),
          password: form.password,
          full_name: form.fullName.trim() || null,
        }),
      })
      if (!res.ok) {
        const data = await res.json().catch(() => ({}))
        // A 422 answers with a list of field errors, not a sentence.
        throw new Error(
          typeof data.detail === "string"
            ? data.detail
            : "This invitation could not be accepted. Check the token and try again.",
        )
      }
      setDone(true)
    } catch (err) {
      setError(err instanceof Error ? err.message : "This invitation could not be accepted.")
    } finally {
      setLoading(false)
    }
  }

  if (done) {
    return (
      <AuthShell title="Your account is ready" intro="Sign in with the address the invitation was sent to and the password you just chose.">
        {/* This browser may hold someone else's session, often that of whoever
            sent the invitation. /login would open their dashboard. */}
        <SignOut className="sx-btn primary">Sign in</SignOut>
      </AuthShell>
    )
  }

  return (
    <AuthShell
      title="Accept your invitation"
      intro="You join the organization that invited you. Your email address and role come from the invitation, so you only choose a password."
    >
      <form onSubmit={handleAccept} className="sx-form">
        <AuthField id="inv-token" label="Invitation token" value={token} onChange={(e) => setToken(e.target.value)} help="Filled in when you open the link. Otherwise paste it here." autoComplete="off" required />
        <AuthField id="inv-name" label="Full name (optional)" value={form.fullName} onChange={(e) => set("fullName", e.target.value)} autoComplete="name" />
        <AuthField id="inv-password" label="Password" value={form.password} onChange={(e) => set("password", e.target.value)} type="password" minLength={8} autoComplete="new-password" help="At least 8 characters." required />
        <AuthField id="inv-confirm" label="Password again" value={form.confirm} onChange={(e) => set("confirm", e.target.value)} type="password" minLength={8} autoComplete="new-password" required />
        {error && <ErrorNote>{error}</ErrorNote>}
        <button className="sx-btn primary wide" type="submit" disabled={loading}>
          {loading ? "Joining" : "Join organization"}
        </button>
      </form>
      <p style={{ marginTop: 24 }}>
        Already have an account? <Link href="/login" className="sx-link">Sign in</Link>
      </p>
    </AuthShell>
  )
}

export default function AcceptInvitePage() {
  // useSearchParams needs a boundary or the production build refuses to
  // prerender this route.
  return (
    <Suspense fallback={<AuthShell />}>
      <AcceptInviteForm />
    </Suspense>
  )
}
