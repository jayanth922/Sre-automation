"use client"

import { useCallback, useEffect, useState } from "react"
import { api, useAuth } from "@/lib/auth-context"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SlackConnection } from "@/components/console/SlackConnection"
import { SectionTitle, Spinner, Empty, ErrorNote, Pager, usePaged } from "@/components/console/ui"
import { fmtDateTimeUTC, timeAgo, type Org } from "@/lib/console"

interface Member {
  id: string
  email: string
  full_name: string | null
  role: "admin" | "member"
  is_active: boolean
  created_at: string
}

// The raw token comes back exactly once, on creation. Nothing can reissue it.
interface Invitation {
  id: string
  email: string
  role: "admin" | "member"
  expires_at: string
  token: string
}

// A pending invitation as the list returns it. The token is not in it: only
// its hash is stored.
interface PendingInvitation {
  id: string
  email: string
  role: "admin" | "member"
  expires_at: string
  created_at: string
  invited_by_email: string | null
}

const LANGFUSE_REGIONS = [
  ["https://cloud.langfuse.com", "Langfuse Cloud, Europe"],
  ["https://us.cloud.langfuse.com", "Langfuse Cloud, United States"],
  ["https://jp.cloud.langfuse.com", "Langfuse Cloud, Japan"],
  ["own", "Our own Langfuse"],
]

function errorDetail(e: unknown, fallback: string): string {
  const ax = e as { response?: { status?: number; data?: { detail?: unknown } } }
  const detail = ax.response?.data?.detail
  if (typeof detail === "string") return detail
  if (ax.response?.status === 429) return "Too many attempts. Wait a minute and try again."
  return fallback
}

export default function TeamPage() {
  const { user } = useAuth()
  const isAdmin = (user?.role ?? "member") === "admin"
  const meId = user?.user_id ?? ""

  const [members, setMembers] = useState<Member[] | null>(null)
  const [org, setOrg] = useState<Org | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [langfusePublicKey, setLangfusePublicKey] = useState("")
  const [langfuseSecretKey, setLangfuseSecretKey] = useState("")
  const [langfuseHost, setLangfuseHost] = useState("")
  const [langfuseRegion, setLangfuseRegion] = useState(LANGFUSE_REGIONS[0][0])
  const [langfuseDone, setLangfuseDone] = useState<string | null>(null)
  const [langfuseSaving, setLangfuseSaving] = useState(false)
  const [langfuseErr, setLangfuseErr] = useState<string | null>(null)
  const [inviteEmail, setInviteEmail] = useState("")
  const [inviteRole, setInviteRole] = useState<"admin" | "member">("member")
  const [inviteHours, setInviteHours] = useState("72")
  const [inviteSaving, setInviteSaving] = useState(false)
  const [inviteErr, setInviteErr] = useState<string | null>(null)
  const [invite, setInvite] = useState<Invitation | null>(null)
  const [copied, setCopied] = useState(false)
  const [origin, setOrigin] = useState("")
  const [orgErr, setOrgErr] = useState<string | null>(null)
  const [pending, setPending] = useState<PendingInvitation[] | null>(null)
  const [pendingErr, setPendingErr] = useState<string | null>(null)
  const [revoking, setRevoking] = useState<string | null>(null)
  const [pwCurrent, setPwCurrent] = useState("")
  const [pwNew, setPwNew] = useState("")
  const [pwConfirm, setPwConfirm] = useState("")
  const [pwSaving, setPwSaving] = useState(false)
  const [pwErr, setPwErr] = useState<string | null>(null)
  const [pwDone, setPwDone] = useState<string | null>(null)

  const orgId = user?.org_id ?? ""
  const inviteLink = invite
    ? `${origin}/accept-invite?token=${encodeURIComponent(invite.token)}`
    : ""

  useEffect(() => {
    setOrigin(window.location.origin)
  }, [])

  const loadPending = useCallback(async () => {
    if (!isAdmin || !orgId) return
    try {
      const r = await api.get<PendingInvitation[]>(`/organizations/${orgId}/invitations`)
      setPending(r.data)
      setPendingErr(null)
    } catch (e) {
      setPendingErr(errorDetail(e, "Could not load the pending invitations."))
    }
  }, [isAdmin, orgId])

  useEffect(() => {
    loadPending()
  }, [loadPending])

  const revokeInvitation = async (inv: PendingInvitation) => {
    if (!window.confirm(`Revoke the invitation for ${inv.email}? Its link stops working at once.`)) return
    setRevoking(inv.id)
    setPendingErr(null)
    try {
      await api.delete(`/organizations/${orgId}/invitations/${inv.id}`)
      if (invite?.id === inv.id) {
        setInvite(null)
        setCopied(false)
      }
    } catch (e) {
      setPendingErr(errorDetail(e, `Could not revoke the invitation for ${inv.email}. It still works.`))
    } finally {
      setRevoking(null)
      await loadPending()
    }
  }

  const pwProblem =
    pwNew && pwNew.length < 8
      ? "The new password needs at least 8 characters."
      : pwConfirm && pwConfirm !== pwNew
        ? "The two new passwords differ."
        : null

  const changePassword = async () => {
    setPwSaving(true)
    setPwErr(null)
    setPwDone(null)
    try {
      // The auth router is served at /auth, not under the client's /api/v1 base.
      const res = await api.post<{ message: string }>(
        "/auth/password",
        { current_password: pwCurrent, new_password: pwNew },
        { baseURL: "/" },
      )
      setPwCurrent("")
      setPwNew("")
      setPwConfirm("")
      setPwDone(`${res.data.message} This session stays signed in.`)
    } catch (e) {
      setPwErr(errorDetail(e, "Could not change your password."))
    } finally {
      setPwSaving(false)
    }
  }

  const createInvitation = async () => {
    if (!orgId) return
    setInviteSaving(true)
    setInviteErr(null)
    setCopied(false)
    try {
      const { data } = await api.post<Invitation>(`/organizations/${orgId}/invitations`, {
        email: inviteEmail.trim(),
        role: inviteRole,
        expires_in_hours: Number(inviteHours),
      })
      setInvite(data)
      setInviteEmail("")
      await loadPending()
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
      setInviteErr(
        typeof detail === "string"
          ? detail
          : Array.isArray(detail)
            ? "That doesn't look like a valid email address."
            : "Could not create this invitation.",
      )
    } finally {
      setInviteSaving(false)
    }
  }

  const copyInvite = async () => {
    try {
      await navigator.clipboard.writeText(inviteLink)
      setCopied(true)
    } catch {
      // Clipboard access needs a secure context. The field is selectable.
      setInviteErr("The browser blocked copying. Select the link and copy it yourself.")
    }
  }

  const load = useCallback(async () => {
    try {
      const r = await api.get<Member[]>("/organization/members")
      setMembers(r.data)
      setErr(null)
    } catch {
      setErr("The team could not be loaded. Reload the page to try again.")
    }
  }, [])

  const loadOrg = useCallback(async () => {
    try {
      const r = await api.get<Org>("/organization")
      setOrg(r.data)
      setOrgErr(null)
    } catch (e) {
      // Without it the Slack and Langfuse rows would read as never connected.
      setOrgErr(errorDetail(e, "Could not load your organization, so whether Slack and Langfuse are connected is unknown."))
    }
  }, [])

  useEffect(() => {
    load()
    loadOrg()
  }, [load, loadOrg])

  const paged = usePaged(members ?? [])
  const invited = usePaged(pending ?? [])

  // The rail links to #account, which sits below a list that loads later.
  useEffect(() => {
    if (members !== null && window.location.hash === "#account") document.getElementById("account")?.scrollIntoView()
  }, [members])

  const mutate = async (m: Member, action: () => Promise<unknown>) => {
    setBusy(m.id)
    setErr(null)
    try {
      await action()
      await load()
    } catch (e) {
      const ax = e as { response?: { data?: { detail?: string } } }
      setErr(ax.response?.data?.detail ?? "That change could not be made. Nothing was altered.")
    } finally {
      setBusy(null)
    }
  }

  const setRole = (m: Member, role: "admin" | "member") =>
    mutate(m, () => api.patch(`/organization/members/${m.id}/role`, { role }))

  const setActive = (m: Member, is_active: boolean) =>
    mutate(m, () => api.patch(`/organization/members/${m.id}/status`, { is_active }))

  const saveLangfuse = async () => {
    setLangfuseSaving(true)
    setLangfuseErr(null)
    setLangfuseDone(null)
    try {
      const { data } = await api.post<Org>("/organization/langfuse", {
        public_key: langfusePublicKey.trim(),
        secret_key: langfuseSecretKey.trim(),
        host: langfuseRegion === "own" ? langfuseHost.trim() : langfuseRegion,
      })
      setOrg(data)
      setLangfuseDone(`Connected to the project ${data.langfuse_project}. The next run is traced there.`)
      setLangfusePublicKey("")
      setLangfuseSecretKey("")
      setLangfuseHost("")
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      setLangfuseErr(detail || "Could not save these Langfuse keys.")
    } finally {
      setLangfuseSaving(false)
    }
  }

  return (
    <ConsolePage title="Team">
      <SectionTitle title="Members" meta={members ? `${members.length} in ${org?.name ?? "your organization"}` : undefined} />
      {err && <ErrorNote>{err}</ErrorNote>}
      {members === null ? (
        !err && <Spinner />
      ) : members.length === 0 ? (
        <Empty>Nobody has joined yet.</Empty>
      ) : (
        <div className="sx-tblwrap">
          <table className="sx-tbl">
            <thead>
              <tr>
                <th className="l">Member</th>
                <th className="l">Role</th>
                <th className="l">Access</th>
                <th className="l">Joined</th>
                {isAdmin && <th><span className="sx-vh">Actions</span></th>}
              </tr>
            </thead>
            <tbody>
              {paged.rows.map((m) => {
                const isMe = m.id === meId
                const rowBusy = busy === m.id
                const who = m.full_name?.trim() || m.email
                return (
                  <tr key={m.id}>
                    <td className="l">
                      <b style={{ fontWeight: 600 }}>{who}</b>{isMe && " (you)"}
                      {m.full_name?.trim() && <div className="sx-help" style={{ margin: 0 }}>{m.email}</div>}
                    </td>
                    <td className="l">
                      {isAdmin && !isMe ? (
                        <select
                          className="sx-input"
                          style={{ width: 130 }}
                          value={m.role}
                          disabled={rowBusy}
                          onChange={(e) => setRole(m, e.target.value as "admin" | "member")}
                          aria-label={`Role for ${who}`}
                        >
                          <option value="admin">Admin</option>
                          <option value="member">Member</option>
                        </select>
                      ) : m.role === "admin" ? "Admin" : "Member"}
                    </td>
                    <td className="l">
                      <span className={`sx-badge ${m.is_active ? "ok" : "neutral"}`}>{m.is_active ? "Active" : "Deactivated"}</span>
                    </td>
                    <td className="l">{timeAgo(m.created_at)}</td>
                    {isAdmin && (
                      <td>
                        {!isMe && (
                          <button className={`sx-btn small ${m.is_active ? "danger" : ""}`} disabled={rowBusy} onClick={() => setActive(m, !m.is_active)}>
                            {m.is_active ? "Deactivate" : "Reactivate"}
                          </button>
                        )}
                      </td>
                    )}
                  </tr>
                )
              })}
            </tbody>
          </table>
          <Pager {...paged} what="members" />
        </div>
      )}
      <dl className="sx-roles">
        <dt>Members</dt>
        <dd>
          See everything the agent did and why, ask the metrics questions, and change their own password. They cannot
          change anything else or start work that costs money.
        </dd>
        <dt>Admins</dt>
        <dd>
          Also approve or turn down fixes in Slack, start and stop investigations, ask for written advice, use the
          emergency lock, and manage SLOs, settings, clusters and people.
        </dd>
      </dl>
      <p className="sx-help">
        {isAdmin
          ? "You cannot change your own role, and the last active admin cannot be demoted or deactivated, so the organization always has one."
          : "Only admins can invite people, change roles or remove access. Ask one if you need a change."}
      </p>

      {isAdmin && (
        <>
          <SectionTitle title="Invite someone" />
          <p className="sx-lede">
            You get a single-use link to send them yourself; Sentinel does not email it. An invitation is the only way into
            this organization.
          </p>
          <form
            className="sx-row"
            style={{ marginTop: 16, alignItems: "flex-end" }}
            onSubmit={(e) => {
              e.preventDefault()
              void createInvitation()
            }}
          >
            <div style={{ flex: "1 1 240px", maxWidth: 340 }}>
              <label className="sx-label" htmlFor="invite-email">Email</label>
              <input id="invite-email" className="sx-input" type="email" placeholder="teammate@example.com" value={inviteEmail} onChange={(e) => setInviteEmail(e.target.value)} disabled={inviteSaving} />
            </div>
            <div>
              <label className="sx-label" htmlFor="invite-role">Role</label>
              <select id="invite-role" className="sx-input" value={inviteRole} disabled={inviteSaving} onChange={(e) => setInviteRole(e.target.value as "admin" | "member")}>
                <option value="member">Member</option>
                <option value="admin">Admin</option>
              </select>
            </div>
            <div>
              <label className="sx-label" htmlFor="invite-hours">Link works for</label>
              <select id="invite-hours" className="sx-input" value={inviteHours} disabled={inviteSaving} onChange={(e) => setInviteHours(e.target.value)}>
                <option value="24">24 hours</option>
                <option value="72">3 days</option>
                <option value="168">7 days</option>
                <option value="720">30 days</option>
              </select>
            </div>
            <button type="submit" className="sx-btn primary" disabled={inviteSaving || !inviteEmail.trim() || !orgId}>
              {inviteSaving ? "Creating the link" : "Create invite link"}
            </button>
          </form>
          {inviteErr && <ErrorNote>{inviteErr}</ErrorNote>}
          {invite && (
            <div className="sx-note ok">
              <b>Send this link to {invite.email}.</b> It is shown only once and stops working on {fmtDateTimeUTC(invite.expires_at)} UTC.
              <div className="sx-row" style={{ marginTop: 10, flexWrap: "nowrap" }}>
                <input className="sx-input sx-mono" readOnly value={inviteLink} onFocus={(e) => e.currentTarget.select()} aria-label="Invitation link" />
                <button className="sx-btn primary" onClick={copyInvite}>{copied ? "Copied" : "Copy link"}</button>
                <button
                  className="sx-btn"
                  onClick={() => {
                    setInvite(null)
                    setCopied(false)
                  }}
                >
                  Done
                </button>
              </div>
            </div>
          )}
          {pendingErr && <ErrorNote>{pendingErr}</ErrorNote>}
          {pending === null ? (
            !pendingErr && <Spinner />
          ) : pending.length === 0 ? (
            <p className="sx-help" style={{ marginTop: 14 }}>No invitations are waiting to be used. Inviting an address again replaces its earlier link.</p>
          ) : (
            <div className="sx-tblwrap">
              <table className="sx-tbl">
                <thead>
                  <tr>
                    <th className="l">Waiting to join</th>
                    <th className="l">Role</th>
                    <th className="l">Invited by</th>
                    <th className="l">Link ends</th>
                    <th><span className="sx-vh">Actions</span></th>
                  </tr>
                </thead>
                <tbody>
                  {invited.rows.map((inv) => (
                    <tr key={inv.id}>
                      <td className="l" style={{ fontWeight: 600 }}>{inv.email}</td>
                      <td className="l">{inv.role === "admin" ? "Admin" : "Member"}</td>
                      <td className="l">{inv.invited_by_email ?? "—"}</td>
                      <td className="l">{fmtDateTimeUTC(inv.expires_at)} UTC</td>
                      <td>
                        <button className="sx-btn small danger" disabled={revoking === inv.id} onClick={() => revokeInvitation(inv)}>
                          {revoking === inv.id ? "Revoking" : "Revoke"}
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              <Pager {...invited} what="invitations" />
            </div>
          )}
        </>
      )}

      <div id="connections" style={{ scrollMarginTop: 16 }} />
      <SectionTitle title="Connected for the whole organization" />
      {orgErr && <ErrorNote>{orgErr}</ErrorNote>}
      <div className="sx-list">
        <SlackConnection
          isAdmin={isAdmin}
          team={(members ?? []).map((m) => `${m.id}${m.role}${m.is_active}`).join()}
        />
        <div className="sx-rec">
          <div style={{ minWidth: 0 }}>
            <b>Langfuse</b>
            <div className="m">Keeps a trace of every model call the agent makes. Until it is connected, runs are not traced. The keys are in your Langfuse project, under Settings, API Keys.</div>
            {isAdmin ? (
              <details className="sx-raw" style={{ marginTop: 8 }}>
                <summary>{org?.langfuse_public_key ? "Change the keys" : "Connect Langfuse"}</summary>
                <form
                  className="sx-form sx-field"
                  style={{ marginTop: 14, gap: 14 }}
                  onSubmit={(e) => {
                    e.preventDefault()
                    void saveLangfuse()
                  }}
                >
                  <div>
                    <label className="sx-label" htmlFor="lf-public">Public key</label>
                    <input id="lf-public" className="sx-input" placeholder="pk-lf-…" value={langfusePublicKey} onChange={(e) => setLangfusePublicKey(e.target.value)} disabled={langfuseSaving} />
                  </div>
                  <div>
                    <label className="sx-label" htmlFor="lf-secret">Secret key</label>
                    <input id="lf-secret" className="sx-input" type="password" autoComplete="new-password" placeholder="sk-lf-…" value={langfuseSecretKey} onChange={(e) => setLangfuseSecretKey(e.target.value)} disabled={langfuseSaving} />
                  </div>
                  <div>
                    <label className="sx-label" htmlFor="lf-region">Where your project is</label>
                    <select id="lf-region" className="sx-select" value={langfuseRegion} onChange={(e) => setLangfuseRegion(e.target.value)} disabled={langfuseSaving}>
                      {LANGFUSE_REGIONS.map(([url, name]) => (
                        <option key={name} value={url}>{name}</option>
                      ))}
                    </select>
                    {langfuseRegion === "own" && (
                      <input aria-label="Address of your Langfuse" className="sx-input" style={{ marginTop: 8 }} placeholder="https://langfuse.example.com" value={langfuseHost} onChange={(e) => setLangfuseHost(e.target.value)} disabled={langfuseSaving} />
                    )}
                  </div>
                  {langfuseErr && <ErrorNote>{langfuseErr}</ErrorNote>}
                  <div>
                    <button type="submit" className="sx-btn primary" disabled={langfuseSaving || !langfusePublicKey.trim() || !langfuseSecretKey.trim() || (langfuseRegion === "own" && !langfuseHost.trim())}>
                      {langfuseSaving ? "Checking with Langfuse" : "Save keys"}
                    </button>
                  </div>
                </form>
              </details>
            ) : (
              <div className="m">Only admins can connect it.</div>
            )}
            {langfuseDone && <p className="sx-help ok" role="status">{langfuseDone}</p>}
          </div>
          <div className="when">
            <span className={`sx-badge ${org?.langfuse_public_key ? "ok" : "neutral"}`}>
              {org?.langfuse_public_key ? "Connected" : org ? "Not connected" : orgErr ? "Unknown" : "Loading"}
            </span>
          </div>
        </div>
      </div>

      <div id="account" style={{ scrollMarginTop: 16 }} />
      <SectionTitle title="Your password" meta={user?.email ?? undefined} />
      <form
        className="sx-form sx-field"
        style={{ marginTop: 14, gap: 14, maxWidth: 380 }}
        onSubmit={(e) => {
          e.preventDefault()
          changePassword()
        }}
      >
        {/* Lets a password manager tie the new password to this account. */}
        <input type="email" name="username" autoComplete="username" value={user?.email ?? ""} readOnly hidden />
        <div>
          <label className="sx-label" htmlFor="pw-current">Current password</label>
          <input id="pw-current" className="sx-input" type="password" autoComplete="current-password" value={pwCurrent} onChange={(e) => setPwCurrent(e.target.value)} disabled={pwSaving} />
        </div>
        <div>
          <label className="sx-label" htmlFor="pw-new">New password</label>
          <input id="pw-new" className="sx-input" type="password" autoComplete="new-password" value={pwNew} onChange={(e) => setPwNew(e.target.value)} disabled={pwSaving} />
          <p className="sx-help">At least 8 characters.</p>
        </div>
        <div>
          <label className="sx-label" htmlFor="pw-confirm">New password again</label>
          <input
            id="pw-confirm"
            className="sx-input"
            type="password"
            autoComplete="new-password"
            value={pwConfirm}
            onChange={(e) => setPwConfirm(e.target.value)}
            disabled={pwSaving}
            aria-label="Confirm the new password"
          />
        </div>
        {pwProblem && <div className="sx-help warn" role="status">{pwProblem}</div>}
        {pwDone && <div className="sx-note ok" role="status" style={{ margin: 0 }}>{pwDone}</div>}
        {pwErr && <ErrorNote>{pwErr}</ErrorNote>}
        <div>
          <button type="submit" className="sx-btn primary" disabled={pwSaving || !pwCurrent || !pwNew || pwConfirm !== pwNew || pwNew.length < 8}>
            {pwSaving ? "Changing" : "Change password"}
          </button>
          <p className="sx-help">Your other sessions are signed out at once.</p>
        </div>
      </form>
    </ConsolePage>
  )
}
