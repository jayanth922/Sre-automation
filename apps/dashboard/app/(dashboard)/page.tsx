"use client"

import { useCallback, useEffect, useState, type ReactNode } from "react"
import { useRouter } from "next/navigation"
import { api, useAuth } from "@/lib/auth-context"
import { SignOut } from "@/components/console/SignOut"
import { ErrorNote, Pager, Spinner, usePaged } from "@/components/console/ui"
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
  const { user, isAdmin } = useAuth()
  const [clusters, setClusters] = useState<Cluster[] | null>(null)
  const paged = usePaged(clusters ?? [])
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
      setErr(ax.response?.data?.detail ?? "The cluster could not be connected. Try again.")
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
      <div className="sx-solo">
        <div className="in"><Spinner /></div>
      </div>
    )
  }

  const shell = (title: string, body: ReactNode) => (
    <div className="sx-solo">
      <main className="in">
        <div className="sx-row" style={{ justifyContent: "space-between", marginBottom: 40 }}>
          <div className="sx-wordmark">Sentinel</div>
          <div className="sx-row" style={{ gap: 14 }}>
            <span className="sx-help" style={{ margin: 0 }}>{user?.email}</span>
            <SignOut className="sx-link">Sign out</SignOut>
          </div>
        </div>
        <h1 style={{ fontSize: 27, fontWeight: 650, letterSpacing: "-.02em", margin: 0 }}>{title}</h1>
        {body}
      </main>
    </div>
  )

  // Could not list clusters: say so, rather than rendering "none".
  if (loadErr) {
    return shell(
      "Your clusters could not be loaded",
      <>
        <p className="sx-lede">The API did not answer, so this page cannot tell which clusters you have. Nothing has been lost.</p>
        <div className="sx-btnrow">
          <button className="sx-btn primary" onClick={load}>Try again</button>
        </div>
      </>,
    )
  }

  // Cluster picker (2+ clusters, or 1 when asked for)
  if (!adding && (clusters.length > 1 || (pick && clusters.length === 1))) {
    return shell(
      "Choose a cluster",
      <>
        <div className="sx-list" style={{ marginTop: 22 }}>
          {paged.rows.map((c) => (
            <button key={c.id} className="sx-pick" onClick={() => router.push(`/clusters/${c.id}`)}>
              <span style={{ minWidth: 0 }}>
                <b>{c.name}</b>
                {c.namespace && <span className="sx-help" style={{ display: "block" }}>Namespace {c.namespace}</span>}
              </span>
              <span className="sx-row" style={{ gap: 8, flexWrap: "nowrap" }}>
                <span className="sx-sq" style={{ background: clusterStatusTone(c.status) }} />
                {c.status.charAt(0).toUpperCase() + c.status.slice(1).toLowerCase()}
              </span>
            </button>
          ))}
        </div>
        <Pager {...paged} what="clusters" />
        {isAdmin && (
          <div className="sx-btnrow">
            <button className="sx-btn" onClick={() => setAdding(true)}>Connect another cluster</button>
          </div>
        )}
      </>,
    )
  }

  // The token is shown once, with the exact block that uses it.
  if (token) {
    return shell(
      "Point Alertmanager at Sentinel",
      <>
        <p className="sx-lede">
          Add this receiver to alertmanager.yml and route your alerts to it. Sentinel shows the cluster as online once you
          add its Prometheus in Settings, or when the first alert arrives.
        </p>
        <pre className="sx-logbox" style={{ marginTop: 18, whiteSpace: "pre", overflowX: "auto" }}>
          {alertmanagerReceiver(`${origin}/api/v1/alerts/webhook`, token)}
        </pre>
        <div className="sx-note warn">
          <b>Copy this now.</b> The token is not shown again. On its own it is{" "}
          <span className="sx-mono" style={{ overflowWrap: "anywhere" }}>{token}</span>
        </div>
        <div className="sx-btnrow">
          <button className="sx-btn primary" onClick={() => createdId && router.push(`/clusters/${createdId}/settings`)}>
            Set up its connections
          </button>
        </div>
      </>,
    )
  }

  // No clusters, or adding one
  if (!isAdmin) {
    return shell(
      "No cluster is connected yet",
      <p className="sx-lede">Only admins can connect one. It appears here once an admin of your organization has.</p>,
    )
  }

  return shell(
    "Connect a cluster",
    <>
      <p className="sx-lede">
        Name it to get the token its alerts are sent with. You add Prometheus, Loki, GitHub, Slack and Notion next, in
        Settings.
      </p>
      <form
        className="sx-form sx-field"
        style={{ marginTop: 22 }}
        onSubmit={(e) => {
          e.preventDefault()
          void create()
        }}
      >
        <div>
          <label className="sx-label" htmlFor="cluster-name">Cluster name</label>
          <input id="cluster-name" className="sx-input" placeholder="prod-us-east" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
        </div>
        {err && <ErrorNote>{err}</ErrorNote>}
        <div className="sx-row">
          <button type="submit" className="sx-btn primary" disabled={creating || !form.name.trim()}>
            {creating ? "Connecting" : "Connect cluster"}
          </button>
          {adding && <button type="button" className="sx-btn" onClick={() => setAdding(false)}>Back to clusters</button>}
        </div>
      </form>
    </>,
  )
}
