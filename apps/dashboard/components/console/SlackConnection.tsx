"use client"

import { useCallback, useEffect, useState } from "react"
import { api } from "@/lib/auth-context"
import { ErrorNote } from "@/components/console/ui"
import { SLACK_APP_LINK, slackVerdict, type SlackStatus } from "@/lib/slack"

function detailOf(e: unknown, fallback: string): string {
  const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail
  return typeof detail === "string" ? detail : fallback
}

/** The organization's Slack: whether approvals work, who can give them, and the form to connect it. */
export function SlackConnection({ isAdmin, team }: { isAdmin: boolean; team: string }) {
  const [status, setStatus] = useState<SlackStatus | null>(null)
  const [loadErr, setLoadErr] = useState<string | null>(null)
  const [botToken, setBotToken] = useState("")
  const [appToken, setAppToken] = useState("")
  const [channel, setChannel] = useState<string | null>(null)
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [done, setDone] = useState<string | null>(null)

  const load = useCallback(async () => {
    try {
      setStatus((await api.get<SlackStatus>("/organization/slack")).data)
      setLoadErr(null)
    } catch (e) {
      setLoadErr(detailOf(e, "Could not check Slack."))
    }
  }, [])

  // `team` changes when a member's role or access does, and so may who can approve.
  useEffect(() => {
    void load()
    const timer = setInterval(() => void load(), 60_000)
    return () => clearInterval(timer)
  }, [load, team])

  const channelValue = channel ?? status?.channel ?? "#incidents"
  const ready = channelValue.trim() && (status?.connected || botToken.trim()) && (status?.has_app_token || appToken.trim())

  const save = async () => {
    setSaving(true)
    setErr(null)
    setDone(null)
    try {
      const { data } = await api.post<SlackStatus>("/organization/slack", {
        bot_token: botToken.trim() || null,
        app_token: appToken.trim() || null,
        channel: channelValue.trim(),
      })
      setStatus(data)
      setBotToken("")
      setAppToken("")
      setChannel(null)
      setDone(`Connected. A test message is in ${data.channel}.`)
    } catch (e) {
      setErr(detailOf(e, "Could not connect Slack. Nothing was saved."))
    } finally {
      setSaving(false)
    }
  }

  const verdict = status ? slackVerdict(status) : null

  return (
    <div className="sx-rec">
      <div style={{ minWidth: 0 }}>
        <b>Slack</b>
        <div className="m">
          Each incident opens a thread{status?.connected && status.channel ? ` in ${status.channel}` : ""}, and fixes are
          approved there. Anyone in the channel can talk to the agent. Only an admin whose Slack email matches their email
          here can approve or turn down a fix; the agent ignores that answer from anyone else and keeps waiting.
        </div>
        {loadErr && <ErrorNote>{loadErr}</ErrorNote>}
        {verdict?.problem && <p className={`sx-help ${verdict.tone === "warn" ? "warn" : ""}`}>{verdict.problem}</p>}

        {status?.connected && (
          <dl className="sx-roles sx-can">
            {status.admins.map((a) => (
              <div key={a.email}>
                <dt>{a.email}</dt>
                <dd>
                  {a.in_slack === null
                    ? "Slack could not be asked"
                    : a.in_slack
                      ? "Can approve in Slack"
                      : "Has no matching Slack account, so cannot approve"}
                </dd>
              </div>
            ))}
          </dl>
        )}

        {isAdmin && status ? (
          <details className="sx-raw" style={{ marginTop: 10 }}>
            <summary>{status.connected ? "Change the connection" : "Connect Slack"}</summary>
            <ol className="sx-steps" style={{ margin: "14px 0 0", paddingLeft: 20, listStyle: "decimal", fontSize: 14, lineHeight: 1.55, maxWidth: "68ch" }}>
              <li>
                <a className="sx-link" href={SLACK_APP_LINK} target="_blank" rel="noreferrer">Create the Slack app</a>. The
                permissions are already filled in. Choose your workspace and confirm.
              </li>
              <li>
                Under OAuth &amp; Permissions, install it to the workspace and copy the bot token.
              </li>
              <li>
                Under Basic Information, in App-Level Tokens, generate a token with the <code>connections:write</code> scope
                and copy it.
              </li>
              <li>
                In the Slack channel for incidents, type <code>/invite @Sentinel</code>.
              </li>
            </ol>
            <form
              className="sx-form sx-field"
              style={{ marginTop: 14, gap: 14 }}
              onSubmit={(e) => {
                e.preventDefault()
                void save()
              }}
            >
              <div>
                <label className="sx-label" htmlFor="slack-bot">Bot token</label>
                <input id="slack-bot" className="sx-input" type="password" autoComplete="new-password" placeholder={status.connected ? "Saved. Leave empty to keep it" : "xoxb-…"} value={botToken} onChange={(e) => setBotToken(e.target.value)} disabled={saving} />
              </div>
              <div>
                <label className="sx-label" htmlFor="slack-app">App token</label>
                <input id="slack-app" className="sx-input" type="password" autoComplete="new-password" placeholder={status.has_app_token ? "Saved. Leave empty to keep it" : "xapp-…"} value={appToken} onChange={(e) => setAppToken(e.target.value)} disabled={saving} />
              </div>
              <div>
                <label className="sx-label" htmlFor="slack-channel">Channel for incidents</label>
                <input id="slack-channel" className="sx-input" value={channelValue} onChange={(e) => setChannel(e.target.value)} disabled={saving} />
                <p className="sx-help">Saving posts one test message here. For a private channel, use its channel ID.</p>
              </div>
              {err && <ErrorNote>{err}</ErrorNote>}
              <div>
                <button type="submit" className="sx-btn primary" disabled={saving || !ready}>
                  {saving ? "Checking with Slack" : status.connected ? "Save connection" : "Connect Slack"}
                </button>
              </div>
            </form>
          </details>
        ) : (
          !isAdmin && <div className="m">Only admins can connect it.</div>
        )}
        {done && <p className="sx-help ok" role="status">{done}</p>}
      </div>
      <div className="when">
        <span className={`sx-badge ${verdict?.tone ?? "neutral"}`}>{verdict?.label ?? (loadErr ? "Unknown" : "Checking")}</span>
      </div>
    </div>
  )
}
