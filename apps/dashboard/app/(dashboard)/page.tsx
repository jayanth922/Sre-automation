"use client"

import { useCallback, useEffect, useState, type CSSProperties } from "react"
import { useRouter } from "next/navigation"
import { api, useAuth } from "@/lib/auth-context"
import { SignOut } from "@/components/console/SignOut"
import { Spinner } from "@/components/console/ui"
import { clusterStatusTone, type Cluster } from "@/lib/console"

/** The receiver block for alertmanager.yml. The webhook authenticates the
 *  cluster by this bearer token (POST /api/v1/alerts/webhook). */
function alertmanagerReceiver(url: string, token: string): string {
  return [
    "receivers:",
    "  - name: sentinel",
    "    webhook_configs:",
    `      - url: ${url}`,
    "        send_resolved: true",
    "        http_config:",
    "          authorization:",
    "            type: Bearer",
    `            credentials: ${token}`,
  ].join("\n")
}

export default function HomeGate() {
  const router = useRouter()
  const { user } = useAuth()
  const [clusters, setClusters] = useState<Cluster[] | null>(null)
  const [creating, setCreating] = useState(false)
  const [token, setToken] = useState<string | null>(null)
  const [form, setForm] = useState({ name: "" })
  const [createdId, setCreatedId] = useState<string | null>(null)
  const [err, setErr] = useState<string | null>(null)
  const [loadErr, setLoadErr] = useState(false)
  // `/?pick=1` (the rail's cluster switcher) shows the picker even for a
  // single cluster; otherwise one cluster redirects straight into it and
  // there would be no way to reach the connect form for a second one.
  // Read once on mount, from the URL, so the redirect waits for it.
  const [pick, setPick] = useState<boolean | null>(null)
  const [adding, setAdding] = useState(false)
  const [origin, setOrigin] = useState("")

  useEffect(() => {
    setPick(new URLSearchParams(window.location.search).has("pick"))
    setOrigin(window.location.origin)
  }, [])

  const load = useCallback(async () => {
    setClusters(null)
    setLoadErr(false)
    try {
      const { data } = await api.get<Cluster[]>("/clusters")
      setClusters(data)
    } catch {
      // An unreachable API is not an empty account. Falling through to the
      // onboarding page would invite someone with running clusters to connect
      // another one because a single GET failed.
      setLoadErr(true)
      setClusters([])
    }
  }, [])

  useEffect(() => {
    load()
  }, [load])

  const create = async () => {
    setErr(null)
    setCreating(true)
    try {
      const { data } = await api.post<{ id: string; name: string; token: string }>("/clusters", { name: form.name })
      setToken(data.token)
      setCreatedId(data.id)
    } catch (e) {
      const ax = e as { response?: { data?: { detail?: string } } }
      setErr(ax.response?.data?.detail ?? "Could not create cluster.")
    } finally {
      setCreating(false)
    }
  }

  // More than one cluster: pick list. Exactly one: jump straight into it,
  // unless the picker was asked for.
  useEffect(() => {
    if (pick === false && clusters && clusters.length === 1) router.replace(`/clusters/${clusters[0].id}`)
  }, [clusters, pick, router])

  // The one-cluster redirect is in flight: keep the spinner up rather than
  // flash the connect form at someone who already has a cluster.
  const redirecting = pick === false && clusters?.length === 1 && !loadErr
  if (clusters === null || pick === null || redirecting) {
    return (
      <div style={{ minHeight: "100vh", background: "var(--paper)", display: "flex", alignItems: "center", justifyContent: "center" }} className="sx-app-font">
        <Spinner />
      </div>
    )
  }

  const shellStyle: CSSProperties = {
    minHeight: "100vh",
    background: "var(--paper)",
    color: "var(--ink)",
    fontFamily: "var(--font-sans), 'Hanken Grotesk', sans-serif",
    display: "flex",
    flexDirection: "column",
    alignItems: "center",
    padding: "72px 24px",
  }

  // Could not list clusters: say so, rather than rendering "none".
  if (loadErr) {
    return (
      <div style={shellStyle}>
        <div style={{ width: "100%", maxWidth: 520 }}>
          <div className="sx-wordmark" style={{ fontSize: 22, marginBottom: 4 }}>
            <span className="tick" /> Sentinel
          </div>
          <h1 style={{ fontSize: 24, fontWeight: 600, margin: "18px 0 6px" }}>Couldn&apos;t reach the platform</h1>
          <p style={{ color: "var(--ink2)", fontSize: 13.5, marginTop: 0, marginBottom: 24, lineHeight: 1.6 }}>
            Your clusters could not be listed, so none are shown. That is not the same as having none — nothing has been lost.
          </p>
          <button
            className="sx-btn primary"
            style={{ maxWidth: 160 }}
            onClick={() => {
              setClusters(null)
              setLoadErr(false)
              load()
            }}
          >
            Try again
          </button>
          <SignOut className="sx-back" style={{ marginTop: 28 }}>Sign out ({user?.email})</SignOut>
        </div>
      </div>
    )
  }

  // Cluster picker (2+ clusters, or 1 when asked for)
  if (!adding && (clusters.length > 1 || (pick && clusters.length === 1))) {
    return (
      <div style={shellStyle}>
        <div style={{ width: "100%", maxWidth: 560 }}>
          <div className="sx-wordmark" style={{ fontSize: 22, marginBottom: 4 }}>
            <span className="tick" /> Sentinel
          </div>
          <div className="sx-sc" style={{ marginBottom: 22 }}>Select a cluster</div>
          {clusters.map((c) => (
            <button
              key={c.id}
              onClick={() => router.push(`/clusters/${c.id}`)}
              style={{ display: "flex", alignItems: "center", gap: 12, width: "100%", textAlign: "left", background: "var(--panel)", border: "1px solid var(--rule2)", borderRadius: 2, padding: "14px 16px", marginBottom: 10, cursor: "pointer", color: "var(--ink)" }}
            >
              <span className="sx-sq" style={{ background: clusterStatusTone(c.status) }} />
              <span style={{ flex: 1, fontWeight: 500 }}>{c.name}</span>
              <span className="sx-mono" style={{ fontSize: 11, color: "var(--ink3)" }}>{c.status}</span>
            </button>
          ))}
          <button className="sx-btn" style={{ marginTop: 6 }} onClick={() => setAdding(true)}>
            + Connect another cluster
          </button>
          <SignOut className="sx-back" style={{ marginTop: 16 }}>Sign out ({user?.email})</SignOut>
        </div>
      </div>
    )
  }

  // No clusters → connect onboarding
  return (
    <div style={shellStyle}>
      <div style={{ width: "100%", maxWidth: 520 }}>
        <div className="sx-wordmark" style={{ fontSize: 22, marginBottom: 4 }}>
          <span className="tick" /> Sentinel
        </div>
        {adding && !token && (
          <button onClick={() => setAdding(false)} className="sx-back" style={{ marginTop: 10 }}>← Back to clusters</button>
        )}
        <h1 style={{ fontSize: 24, fontWeight: 600, margin: "18px 0 6px" }}>Connect a cluster</h1>
        <p style={{ color: "var(--ink2)", fontSize: 13.5, marginTop: 0, marginBottom: 24, lineHeight: 1.6 }}>
          Give it a name to get a cluster token — Prometheus, Loki, GitHub, Slack, Notion and everything else are configured afterward, from the cluster&apos;s Settings page.
        </p>

        {!token ? (
          <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
            <div>
              <label className="sx-label">Cluster name</label>
              <input className="sx-input" placeholder="prod-us-east" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
            </div>
            {err && <div className="sx-empty" style={{ borderColor: "var(--crit-t)", color: "var(--crit)", padding: 14 }}>{err}</div>}
            <button className="sx-btn primary" style={{ maxWidth: 180 }} onClick={create} disabled={creating || !form.name.trim()}>
              {creating ? "Connecting…" : "Connect cluster"}
            </button>
          </div>
        ) : (
          <div>
            <div className="sx-card" style={{ borderColor: "var(--ok)", background: "var(--ok-t)" }}>
              <div style={{ fontWeight: 600, marginBottom: 6 }}>Cluster connected</div>
              <p style={{ fontSize: 12.5, color: "#2f5238", margin: "0 0 10px", lineHeight: 1.6 }}>
                Save this cluster token — it authenticates your Alertmanager webhook and won’t be shown again. Head to Settings next to wire up Prometheus, Loki, and the rest.
              </p>
              <div className="sx-mono" style={{ background: "var(--paper)", border: "1px solid var(--rule2)", padding: "10px 12px", borderRadius: 2, fontSize: 12, wordBreak: "break-all" }}>
                {token}
              </div>
            </div>
            <div className="sx-card" style={{ marginTop: 14 }}>
              <div style={{ fontWeight: 600, marginBottom: 6 }}>Point Alertmanager here</div>
              <p style={{ fontSize: 12.5, color: "var(--ink2)", margin: "0 0 10px", lineHeight: 1.6 }}>
                Alerts reach Sentinel through this webhook, and each delivery is also the cluster&apos;s heartbeat. Add this receiver and route your alerts to it. Route an always-firing Watchdog alert here too: without one, a quiet cluster reads as offline.
              </p>
              <pre className="sx-mono" style={{ background: "var(--paper)", border: "1px solid var(--rule2)", padding: "10px 12px", borderRadius: 2, fontSize: 11.5, margin: 0, overflowX: "auto", whiteSpace: "pre" }}>
                {alertmanagerReceiver(`${origin}/api/v1/alerts/webhook`, token)}
              </pre>
            </div>
            <button className="sx-btn primary" style={{ maxWidth: 180, marginTop: 16 }} onClick={() => createdId && router.push(`/clusters/${createdId}/settings`)}>
              Open settings →
            </button>
          </div>
        )}

        <SignOut className="sx-back" style={{ marginTop: 28 }}>Sign out ({user?.email})</SignOut>
      </div>
    </div>
  )
}
