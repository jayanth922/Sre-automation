"use client"

import { useCallback, useEffect, useState } from "react"
import { useParams } from "next/navigation"
import { api, useAuth } from "@/lib/auth-context"
import { useCluster } from "@/components/console/ClusterContext"
import { ConsolePage } from "@/components/console/ConsolePage"
import { BreakGlassControl } from "@/components/console/BreakGlass"
import { RemoveClusterControl } from "@/components/console/RemoveCluster"
import { SectionTitle } from "@/components/console/ui"
import { apiErrorDetail } from "@/lib/console"

interface ConnCheck {
  name: string
  configured: boolean
  ok: boolean | null
  detail: string
}

// Mirrors backend examples (src/sre_agent/metrics_profile.EXAMPLES and
// SEVERITY_EXAMPLES) — shown only as placeholder illustrations. The first 7
// fields are required: Prometheus-backed queries refuse to run for this
// cluster until every one is set explicitly. The rest are optional and
// feed the severity engine. Leaving the saturation query or the availability
// target unset is safe, it just means every remediation plan needs a human.
// The two latency fields are set together or not at all.
const METRIC_FIELDS: {
  key: string
  label: string
  def: string
  kind: "select" | "input"
  optional?: boolean
  help?: string
}[] = [
  { key: "service_label", label: "Service label", def: "service", kind: "select" },
  { key: "request_metric", label: "Request counter metric", def: "http_requests_total", kind: "select" },
  { key: "status_label", label: "Status label", def: "status", kind: "select" },
  { key: "error_regex", label: "Error status selector", def: "5..", kind: "input" },
  { key: "latency_histogram", label: "Latency histogram metric", def: "http_request_duration_seconds", kind: "select" },
  { key: "cpu_query", label: "CPU saturation query", def: "avg(rate(container_cpu_usage_seconds_total[5m])) * 100", kind: "input" },
  { key: "mem_query", label: "Memory query", def: "sum(container_memory_usage_bytes) / (1024*1024*1024)", kind: "input" },
  {
    key: "saturation_query",
    label: "Saturation ratio query (optional)",
    def: 'max(label_replace(avg(rate(process_cpu_seconds_total{job="$service"}[5m])) / avg(kube_pod_container_resource_limits{resource="cpu",container="$service"}), "resource", "cpu", "", "") or label_replace(max(process_resident_memory_bytes{job="$service"}) / max(kube_pod_container_resource_limits{resource="memory",container="$service"}), "resource", "memory", "", ""))',
    kind: "input",
    optional: true,
    help: "Must return 0.0–1.0, not a percentage. $service is replaced with the alerting service's name, so the reading describes that service rather than a cluster-wide average. The example takes the larger of CPU and memory use. Separate from the CPU query above, whose unit is yours to choose.",
  },
  {
    key: "memory_saturation_query",
    label: "Memory-to-limit query (optional)",
    def: 'max(process_resident_memory_bytes{job="$service"}) / max(kube_pod_container_resource_limits{resource="memory",container="$service"})',
    kind: "input",
    optional: true,
    help: "Memory as a fraction of its limit, where 1.0 is the limit and the container is killed. $service is replaced as above. Severity reads it and its trend: a leak that will reach the limit within 15 minutes is rated at least SEV2 for a user-facing service (SEV3 otherwise), though no request has failed yet. The saturation query cannot stand in for it, because its max() hides which resource it read.",
  },
  {
    key: "slo_target",
    label: "Availability SLO target (optional)",
    def: "0.99",
    kind: "input",
    optional: true,
    help: "A fraction between 0 and 1. The error budget is 1 − this, and the burn rate is measured against it.",
  },
  {
    key: "latency_slo_seconds",
    label: "Latency SLO threshold in seconds (optional)",
    def: "1",
    kind: "input",
    optional: true,
    help: "Must be one of the latency histogram's own bucket bounds. Without a latency SLO, a service that is slow but never fails is rated as healthy. Set it together with the target below.",
  },
  {
    key: "latency_slo_target",
    label: "Latency SLO target (optional)",
    def: "0.95",
    kind: "input",
    optional: true,
    help: "The fraction of requests, between 0 and 1, that must finish within the threshold above.",
  },
]

interface MetricFieldDiscovery {
  candidates?: string[]
  suggestion?: string | null
  note?: string | null
}

export default function SettingsPage() {
  const { id } = useParams<{ id: string }>()
  const cluster = useCluster()
  const { user } = useAuth()
  const isAdmin = (user?.role ?? "member") === "admin"

  const [endpoints, setEndpoints] = useState({
    name: "",
    prometheus_url: "",
    loki_url: "",
    github_repo: "",
    github_token: "",
    k8s_api_server: "",
    k8s_token: "",
    notion_database_id: "",
    notion_api_key: "",
    namespace: "",
    llm_provider: "",
    llm_model: "",
    llm_base_url: "",
    llm_api_key: "",
    llm_router_enabled: false,
    environment: "",
    approval_ttl_minutes: "",
  })
  const [models, setModels] = useState<{ id: string; display_name: string }[]>([])
  const [modelsLoading, setModelsLoading] = useState(false)
  const [modelsError, setModelsError] = useState<string | null>(null)
  const [discovery, setDiscovery] = useState<Record<string, MetricFieldDiscovery> | null>(null)
  const [discovering, setDiscovering] = useState(false)
  const [discoveryError, setDiscoveryError] = useState<string | null>(null)
  const [slackTeamId, setSlackTeamId] = useState<string | null>(null)
  const [slackLoadErr, setSlackLoadErr] = useState<string | null>(null)
  const [slackErr, setSlackErr] = useState<string | null>(null)
  const [slackManualToken, setSlackManualToken] = useState("")
  const [slackSavingToken, setSlackSavingToken] = useState(false)
  const [metrics, setMetrics] = useState<Record<string, string>>({})
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [conns, setConns] = useState<ConnCheck[] | null>(null)
  const [connsErr, setConnsErr] = useState<string | null>(null)
  const [checking, setChecking] = useState(false)
  const [tab, setTab] = useState<"infra" | "integrations" | "ai" | "safety">("infra")

  const checkConnections = useCallback(async () => {
    setChecking(true)
    try {
      const { data } = await api.get<{ checks: ConnCheck[] }>(`/clusters/${id}/connections`)
      setConns(data.checks)
      setConnsErr(null)
    } catch (e) {
      const ax = e as { response?: { status?: number; data?: { detail?: unknown } }; message?: string }
      const detail = ax.response?.data?.detail
      setConns(null)
      setConnsErr(
        typeof detail === "string"
          ? detail
          : ax.response?.status
            ? `the API answered ${ax.response.status}`
            : ax.message || "the API could not be reached",
      )
    } finally {
      setChecking(false)
    }
  }, [id])

  useEffect(() => {
    checkConnections()
  }, [checkConnections])

  useEffect(() => {
    api
      .get<{ slack_team_id: string | null }>("/organization")
      .then(({ data }) => setSlackTeamId(data.slack_team_id ?? null))
      .catch((e) => setSlackLoadErr(apiErrorDetail(e, "the API may be unreachable")))
    // The Team page links straight to the Slack control.
    if (new URLSearchParams(window.location.search).get("tab") === "integrations") setTab("integrations")
  }, [])

  useEffect(() => {
    if (!cluster) return
    setEndpoints({
      name: cluster.name ?? "",
      environment: cluster.environment ?? "",
      approval_ttl_minutes:
        cluster.approval_ttl_minutes == null ? "" : String(cluster.approval_ttl_minutes),
      prometheus_url: cluster.prometheus_url ?? "",
      loki_url: cluster.loki_url ?? "",
      github_repo: cluster.github_repo ?? "",
      github_token: "",
      k8s_api_server: cluster.k8s_api_server ?? "",
      k8s_token: "",
      notion_database_id: cluster.notion_database_id ?? "",
      notion_api_key: "",
      namespace: cluster.namespace ?? "",
      llm_provider: cluster.llm_provider ?? "",
      llm_model: cluster.llm_model ?? "",
      llm_base_url: cluster.llm_base_url ?? "",
      llm_api_key: "",
      llm_router_enabled: cluster.llm_router_enabled ?? false,
    })
    try {
      setMetrics(cluster.metrics_config ? (JSON.parse(cluster.metrics_config) as Record<string, string>) : {})
    } catch {
      setMetrics({})
    }
  }, [cluster])

  const loadModels = async () => {
    setModelsLoading(true)
    setModelsError(null)
    try {
      const { data } = await api.post<{ models: { id: string; display_name: string }[] }>(
        `/clusters/${id}/llm-models`,
        { api_key: endpoints.llm_api_key || undefined }
      )
      setModels(data.models)
      if (data.models.length === 0) {
        setModelsError("Anthropic returned no models for this key.")
      }
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      setModelsError(detail || "Could not load models.")
    } finally {
      setModelsLoading(false)
    }
  }

  const discoverMetrics = async () => {
    setDiscovering(true)
    setDiscoveryError(null)
    try {
      const { data } = await api.post<Record<string, MetricFieldDiscovery>>(`/clusters/${id}/discover-metrics`, {})
      setDiscovery(data)
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      setDiscoveryError(detail || "Could not discover metrics.")
    } finally {
      setDiscovering(false)
    }
  }

  const save = async () => {
    setSaving(true)
    setSaved(false)
    setErr(null)
    try {
      const cleanMetrics: Record<string, string> = {}
      for (const f of METRIC_FIELDS) {
        const v = (metrics[f.key] ?? "").trim()
        if (v) cleanMetrics[f.key] = v
      }
      await api.patch(`/clusters/${id}`, {
        name: endpoints.name || undefined,
        // Sent blank so they can be cleared, once the saved values have loaded.
        prometheus_url: cluster ? endpoints.prometheus_url : undefined,
        loki_url: cluster ? endpoints.loki_url : undefined,
        github_repo: endpoints.github_repo || undefined,
        github_token: endpoints.github_token || undefined,
        k8s_api_server: endpoints.k8s_api_server || undefined,
        k8s_token: endpoints.k8s_token || undefined,
        // Sent blank so it can be cleared, but only once the saved value has
        // loaded: before that, blank means "not read yet".
        notion_database_id: cluster ? endpoints.notion_database_id.trim() : undefined,
        notion_api_key: endpoints.notion_api_key.trim() || undefined,
        metrics_config: cleanMetrics,
        // Sent even when blank so they can be cleared: namespace reverts to
        // whole-cluster, llm_provider/model/base_url revert to "not configured"
        // (no platform-default substitution). The API key is write-only: only
        // sent when entered. Anthropic is the only supported provider — this
        // page has no provider picker, so llm_provider is only set to
        // "anthropic" once the admin is actually configuring a model, key,
        // or the router toggle this save; otherwise it stays untouched.
        namespace: endpoints.namespace,
        llm_provider:
          endpoints.llm_model || endpoints.llm_api_key || endpoints.llm_router_enabled
            ? "anthropic"
            : endpoints.llm_provider,
        // Dynamic routing picks the model per task, so a routed cluster keeps
        // no static model: send it blank to clear any saved before routing.
        llm_model: endpoints.llm_router_enabled ? "" : endpoints.llm_model,
        llm_base_url: endpoints.llm_base_url,
        llm_api_key: endpoints.llm_api_key || undefined,
        llm_router_enabled: endpoints.llm_router_enabled,
        // Blank means "inherit the deployment default", so these go as null
        // rather than being dropped -- omitting them could never clear one.
        environment: endpoints.environment || null,
        approval_ttl_minutes: endpoints.approval_ttl_minutes.trim()
          ? Number(endpoints.approval_ttl_minutes)
          : null,
      })
      setSaved(true)
      setTimeout(() => window.location.reload(), 700)
    } catch (e) {
      const ax = e as { response?: { data?: { detail?: string }; status?: number } }
      setErr(ax.response?.status === 403 ? "Only admins can change cluster settings." : ax.response?.data?.detail ?? "Could not save.")
    } finally {
      setSaving(false)
    }
  }

  return (
    <ConsolePage title="Settings">
      <div style={{ maxWidth: 620 }}>
        <SectionTitle
          title="Connections"
          meta="is this cluster actually wired up?"
          action={
            <button
              className="sx-btn"
              style={{ flex: "none", padding: "5px 10px", fontSize: 11.5 }}
              onClick={checkConnections}
              disabled={checking}
            >
              {checking ? "Checking…" : "Re-check"}
            </button>
          }
        />
        <div style={{ display: "flex", flexDirection: "column", gap: 2, marginTop: 10, marginBottom: 26 }}>
          {conns === null ? (
            <div className="sx-dry" style={{ textAlign: "left" }}>
              {checking ? "Checking connections…" : `Could not run the connection check: ${connsErr ?? "no reason given"}.`}
            </div>
          ) : (
            conns.map((c) => {
              const color = c.ok === true ? "var(--ok)" : c.ok === false ? "var(--crit)" : "var(--ink3)"
              const label = c.ok === true ? "OK" : c.ok === false ? "FAILING" : c.configured ? "UNKNOWN" : "not set"
              return (
                <div
                  key={c.name}
                  style={{ display: "flex", alignItems: "baseline", gap: 10, padding: "8px 0", borderBottom: "1px solid var(--rule)" }}
                >
                  <span style={{ width: 8, height: 8, borderRadius: "50%", background: color, flex: "none", transform: "translateY(2px)" }} />
                  <div style={{ flex: 1, minWidth: 0 }}>
                    <div style={{ fontSize: 13, fontWeight: 500 }}>
                      {c.name}
                      <span className="sx-mono" style={{ fontSize: 10.5, color, marginLeft: 8, letterSpacing: ".06em" }}>{label}</span>
                    </div>
                    <div style={{ fontSize: 12, color: "var(--ink2)", marginTop: 1 }}>{c.detail}</div>
                  </div>
                </div>
              )
            })
          )}
        </div>

        <div className="sx-tabs">
          <button className={tab === "infra" ? "on" : ""} onClick={() => setTab("infra")}>Infrastructure</button>
          <button className={tab === "integrations" ? "on" : ""} onClick={() => setTab("integrations")}>Integrations</button>
          <button className={tab === "ai" ? "on" : ""} onClick={() => setTab("ai")}>AI &amp; metrics</button>
          <button className={tab === "safety" ? "on" : ""} onClick={() => setTab("safety")}>Safety</button>
        </div>

        {tab === "infra" && (
          <div style={{ marginTop: 6 }}>
            <SectionTitle title="Endpoints" meta="how the platform reaches your infrastructure" />
            <div style={{ display: "flex", flexDirection: "column", gap: 14, marginTop: 12 }}>
              <div>
                <label className="sx-label" htmlFor="set-name">Cluster name</label>
                <input id="set-name" className="sx-input" value={endpoints.name} onChange={(e) => setEndpoints({ ...endpoints, name: e.target.value })} />
              </div>
              <div>
                <label className="sx-label" htmlFor="set-prom">Prometheus URL</label>
                <input id="set-prom" className="sx-input" placeholder="https://prometheus.your-infra:9090" value={endpoints.prometheus_url} onChange={(e) => setEndpoints({ ...endpoints, prometheus_url: e.target.value })} />
              </div>
              <div>
                <label className="sx-label" htmlFor="set-loki">Loki URL</label>
                <input id="set-loki" className="sx-input" placeholder="https://loki.your-infra:3100" value={endpoints.loki_url} onChange={(e) => setEndpoints({ ...endpoints, loki_url: e.target.value })} />
              </div>
              <div>
                <label className="sx-label" htmlFor="set-repo">GitHub repo</label>
                <input id="set-repo" className="sx-input" placeholder="org/repo" value={endpoints.github_repo} onChange={(e) => setEndpoints({ ...endpoints, github_repo: e.target.value })} />
              </div>
              <div>
                <label className="sx-label" htmlFor="set-gh-token">GitHub PAT</label>
                <input
                  id="set-gh-token"
                  type="password"
                  autoComplete="new-password"
                  className="sx-input sx-mono"
                  style={{ fontSize: 12 }}
                  placeholder={cluster?.github_repo ? "•••••••••••••••• (already set — leave blank to keep)" : "ghp_… (repo scope)"}
                  value={endpoints.github_token}
                  onChange={(e) => setEndpoints({ ...endpoints, github_token: e.target.value })}
                />
                <div style={{ color: "var(--ink3)", fontSize: 11, marginTop: 4 }}>
                  Used to read the repo above. Pull requests are opened with this deployment&apos;s own token, and refused if it writes to a different repo. Write-only — never echoed back.
                </div>
              </div>
              <div>
                <label className="sx-label" htmlFor="set-k8s-server">Kubernetes API server</label>
                <input
                  id="set-k8s-server"
                  className="sx-input sx-mono"
                  style={{ fontSize: 12 }}
                  placeholder="https://<host>:6443"
                  value={endpoints.k8s_api_server}
                  onChange={(e) => setEndpoints({ ...endpoints, k8s_api_server: e.target.value })}
                />
              </div>
              <div>
                <label className="sx-label" htmlFor="set-k8s-token">Kubernetes token</label>
                <input
                  id="set-k8s-token"
                  type="password"
                  autoComplete="new-password"
                  className="sx-input sx-mono"
                  style={{ fontSize: 12 }}
                  placeholder={cluster?.k8s_api_server ? "•••••••••••••••• (already set — leave blank to keep)" : "service account bearer token"}
                  value={endpoints.k8s_token}
                  onChange={(e) => setEndpoints({ ...endpoints, k8s_token: e.target.value })}
                />
                <div style={{ color: "var(--ink3)", fontSize: 11, marginTop: 4 }}>
                  Used to read this cluster. Fixes (rollback, restart, scale) use this deployment&apos;s own credentials, and are refused if it writes to a different API server. Write-only — never echoed back.
                </div>
              </div>
            </div>

            <SectionTitle title="Scope" meta="what this cluster monitors" />
            <p style={{ color: "var(--ink2)", fontSize: 12.5, marginTop: 8, lineHeight: 1.6 }}>
              Required. Every cluster is scoped to one Kubernetes namespace — its metrics, service view, and remediation blast radius are limited to that namespace. That&apos;s how multiple apps on the same Kubernetes each become their own cluster, and how tenants stay isolated from each other.
            </p>
            <div style={{ display: "flex", flexDirection: "column", gap: 14, marginTop: 12, maxWidth: 320 }}>
              <div>
                <label className="sx-label" htmlFor="set-ns">Namespace</label>
                <input id="set-ns" className="sx-input sx-mono" style={{ fontSize: 12 }} placeholder="e.g. production" value={endpoints.namespace} onChange={(e) => setEndpoints({ ...endpoints, namespace: e.target.value })} />
              </div>
            </div>

            <SectionTitle title="Operations" meta="how this cluster is labelled and how long approvals live" />
            <p style={{ color: "var(--ink2)", fontSize: 12.5, marginTop: 8, lineHeight: 1.6 }}>
              Optional. Leave either blank to inherit the deployment default. These are per-cluster
              because one setting shared by every cluster cannot describe a staging namespace and a
              production one served by the same platform.
            </p>
            <div style={{ display: "flex", flexDirection: "column", gap: 14, marginTop: 12, maxWidth: 320 }}>
              <div>
                <label className="sx-label" htmlFor="set-env">Environment</label>
                <select
                  id="set-env"
                  className="sx-input"
                  value={endpoints.environment}
                  onChange={(e) => setEndpoints({ ...endpoints, environment: e.target.value })}
                >
                  <option value="">(deployment default)</option>
                  <option value="production">production</option>
                  <option value="staging">staging</option>
                  <option value="development">development</option>
                  <option value="testing">testing</option>
                </select>
                <div className="sx-mono" style={{ fontSize: 11, color: "var(--ink3)", marginTop: 6 }}>
                  Labels this cluster&apos;s traces and run manifests. An unrecognised value always
                  reads back as production, so this never silently downgrades a production cluster.
                </div>
              </div>
              <div>
                <label className="sx-label" htmlFor="set-ttl">Approval window (minutes)</label>
                <input
                  id="set-ttl"
                  className="sx-input sx-mono"
                  style={{ fontSize: 12 }}
                  inputMode="numeric"
                  placeholder="(deployment default: 30)"
                  value={endpoints.approval_ttl_minutes}
                  onChange={(e) => setEndpoints({ ...endpoints, approval_ttl_minutes: e.target.value })}
                />
                <div className="sx-mono" style={{ fontSize: 11, color: "var(--ink3)", marginTop: 6 }}>
                  How long a proposed remediation stays approvable before it goes stale.
                </div>
              </div>
            </div>
          </div>
        )}

        {tab === "integrations" && (
          <div style={{ marginTop: 6 }}>
            <SectionTitle title="Runbooks" meta="Notion (required — no runbooks without it)" />
            <p style={{ color: "var(--ink2)", fontSize: 12.5, marginTop: 8, lineHeight: 1.6 }}>
              Point Sentinel at your team&apos;s runbook database in Notion. Share the database with a Notion integration and paste its token + the database ID. Notion is the only runbook source — without this configured, the catalog stays empty and the agent has no runbooks to search.
            </p>
            <div style={{ display: "flex", flexDirection: "column", gap: 14, marginTop: 12 }}>
              <div>
                <label className="sx-label" htmlFor="set-notion-db">Notion database ID</label>
                <input id="set-notion-db" className="sx-input sx-mono" style={{ fontSize: 12 }} autoComplete="off" placeholder="32-char database id" value={endpoints.notion_database_id} onChange={(e) => setEndpoints({ ...endpoints, notion_database_id: e.target.value })} />
              </div>
              <div>
                <label className="sx-label" htmlFor="set-notion-key">Notion integration token</label>
                <input id="set-notion-key" className="sx-input sx-mono" style={{ fontSize: 12 }} type="password" autoComplete="new-password" placeholder={cluster?.notion_database_id ? "•••••• (set — leave blank to keep)" : "ntn_…"} value={endpoints.notion_api_key} onChange={(e) => setEndpoints({ ...endpoints, notion_api_key: e.target.value })} />
              </div>
            </div>

            <SectionTitle title="Slack" meta="incident notifications for the organization" />
            <p style={{ color: "var(--ink2)", fontSize: 12.5, marginTop: 8, lineHeight: 1.6 }}>
              Connect Slack once per organization — every cluster&apos;s incidents post to it. Paste your Slack app&apos;s Bot User OAuth Token (<span className="sx-mono">xoxb-…</span>) from its &quot;OAuth &amp; Permissions&quot; page — verified against Slack before saving.
            </p>
            <div style={{ marginTop: 8 }}>
              <span className="sx-mono" style={{ fontSize: 11, color: "var(--ink3)" }}>
                {slackTeamId ? `connected (${slackTeamId})` : slackLoadErr ? `unknown: ${slackLoadErr}` : "not connected"}
              </span>
              {slackErr && <div className="sx-dry" style={{ textAlign: "left", marginTop: 6, color: "var(--crit)" }}>{slackErr}</div>}
            </div>
            <div style={{ display: "flex", gap: 8, marginTop: 10, maxWidth: 420 }}>
              <input
                type="password"
                autoComplete="new-password"
                className="sx-input sx-mono"
                style={{ fontSize: 12 }}
                placeholder="xoxb-…"
                value={slackManualToken}
                onChange={(e) => setSlackManualToken(e.target.value)}
              />
              <button
                className="sx-btn"
                style={{ flex: "none", padding: "6px 12px", fontSize: 12 }}
                disabled={!isAdmin || slackSavingToken || !slackManualToken.trim()}
                onClick={async () => {
                  setSlackSavingToken(true)
                  setSlackErr(null)
                  try {
                    const { data } = await api.post<{ slack_team_id: string | null }>(
                      "/organization/slack/bot-token",
                      { bot_token: slackManualToken.trim() }
                    )
                    setSlackTeamId(data.slack_team_id ?? null)
                    setSlackManualToken("")
                  } catch (e) {
                    const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
                    setSlackErr(detail || "Slack rejected this token.")
                  } finally {
                    setSlackSavingToken(false)
                  }
                }}
              >
                {slackSavingToken ? "Verifying…" : "Save token"}
              </button>
            </div>
          </div>
        )}

        {tab === "ai" && (
          <div style={{ marginTop: 6 }}>
            <SectionTitle title="Agent brain" meta="Anthropic (Claude) — the only supported provider" />
            <p style={{ color: "var(--ink2)", fontSize: 12.5, marginTop: 8, lineHeight: 1.6 }}>
              There is no platform default: leave the API key unset and investigations for this cluster refuse to run until one is configured here. Once set, it&apos;s validated against operator policy at run start and recorded as configured runtime metadata.
            </p>
            <div style={{ display: "flex", flexDirection: "column", gap: 14, marginTop: 12, maxWidth: 420 }}>
              <div>
                <label className="sx-label" htmlFor="set-llm-key">API key</label>
                <input id="set-llm-key" className="sx-input sx-mono" style={{ fontSize: 12 }} type="password" autoComplete="new-password" placeholder={cluster?.llm_provider ? "•••••• (set — leave blank to keep)" : "sk-ant-…"} value={endpoints.llm_api_key} onChange={(e) => setEndpoints({ ...endpoints, llm_api_key: e.target.value })} />
              </div>
              <div>
                <label className="sx-label" htmlFor="set-llm-url">Base URL (self-hosted / proxy)</label>
                <input id="set-llm-url" className="sx-input sx-mono" style={{ fontSize: 12 }} placeholder="(default: api.anthropic.com)" value={endpoints.llm_base_url} onChange={(e) => setEndpoints({ ...endpoints, llm_base_url: e.target.value })} />
                <p style={{ color: "var(--ink2)", fontSize: 11.5, marginTop: 4, lineHeight: 1.5 }}>
                  Moving to another host needs the API key entered again: the saved key is never sent to a new address.
                </p>
              </div>

              <div style={{ padding: 12, border: "1px solid var(--rule)", borderRadius: 6 }}>
                <label style={{ display: "flex", alignItems: "flex-start", gap: 8, cursor: "pointer" }}>
                  <input
                    type="checkbox"
                    style={{ marginTop: 3 }}
                    checked={endpoints.llm_router_enabled}
                    onChange={(e) => setEndpoints({ ...endpoints, llm_router_enabled: e.target.checked })}
                  />
                  <span>
                    <div style={{ fontSize: 13, fontWeight: 500 }}>Auto-route to the best model per task (recommended)</div>
                    <div style={{ color: "var(--ink2)", fontSize: 11.5, marginTop: 2, lineHeight: 1.5 }}>
                      Dynamically picks a faster/cheaper Claude model for routing and narration, and a stronger model for high-stakes reflection and planning steps. When on, there is no fixed model: every step gets the model its task calls for.
                    </div>
                  </span>
                </label>
              </div>

              {!endpoints.llm_router_enabled && (
                <div>
                  <label className="sx-label" htmlFor="set-llm-model">Model</label>
                  <div style={{ display: "flex", gap: 8 }}>
                    {models.length > 0 ? (
                      <select
                        id="set-llm-model"
                        className="sx-input"
                        style={{ flex: 1 }}
                        value={endpoints.llm_model}
                        onChange={(e) => setEndpoints({ ...endpoints, llm_model: e.target.value })}
                      >
                        <option value="">Not configured</option>
                        {models.map((m) => (
                          <option key={m.id} value={m.id}>{m.display_name}</option>
                        ))}
                      </select>
                    ) : (
                      <input
                        id="set-llm-model"
                        className="sx-input sx-mono"
                        style={{ fontSize: 12, flex: 1 }}
                        placeholder="e.g. claude-sonnet-5"
                        value={endpoints.llm_model}
                        onChange={(e) => setEndpoints({ ...endpoints, llm_model: e.target.value })}
                      />
                    )}
                    <button
                      type="button"
                      className="sx-btn"
                      style={{ flex: "none", padding: "5px 10px", fontSize: 11.5 }}
                      onClick={loadModels}
                      disabled={modelsLoading}
                    >
                      {modelsLoading ? "Loading…" : "Load available models"}
                    </button>
                  </div>
                  {modelsError && <div style={{ color: "var(--crit)", fontSize: 11, marginTop: 4 }}>{modelsError}</div>}
                </div>
              )}
            </div>

            <SectionTitle
              title="Observability profile"
              meta="your Prometheus conventions"
              action={
                <button
                  type="button"
                  className="sx-btn"
                  style={{ flex: "none", padding: "5px 10px", fontSize: 11.5 }}
                  onClick={discoverMetrics}
                  disabled={discovering || !cluster?.prometheus_url}
                  title={!cluster?.prometheus_url ? "Save a Prometheus URL on the Infrastructure tab first" : undefined}
                >
                  {discovering ? "Discovering…" : "Discover from Prometheus"}
                </button>
              }
            />
            <p style={{ color: "var(--ink2)", fontSize: 12.5, marginTop: 8, lineHeight: 1.6 }}>
              Every field except the two marked optional is required — the example shown as each placeholder is illustration only, never a fallback. Metrics, CPU/memory, and per-service views stay disabled until each required field is set explicitly, since the platform can&apos;t safely guess your metric names. Discovery only suggests values found on your own Prometheus — nothing is applied until you pick it and save.
            </p>
            <p style={{ color: "var(--ink2)", fontSize: 12.5, marginTop: 6, lineHeight: 1.6 }}>
              The two optional fields let the severity engine measure urgency. Without them it cannot score urgency at all, so every incident classifies as unknown severity and every remediation plan waits for a human — safe, but never autonomous.
            </p>
            {discoveryError && <div style={{ color: "var(--crit)", fontSize: 11, marginTop: 4 }}>{discoveryError}</div>}
            <div style={{ display: "flex", flexDirection: "column", gap: 14, marginTop: 12 }}>
              {METRIC_FIELDS.map((f) => {
                const d = discovery?.[f.key]
                const current = metrics[f.key] ?? ""
                const candidates = d?.candidates ?? []
                const selectOptions =
                  current && !candidates.includes(current) ? [current, ...candidates] : candidates

                return (
                  <div key={f.key}>
                    <label className="sx-label" htmlFor={`set-metric-${f.key}`}>{f.label}</label>
                    {f.kind === "select" && selectOptions.length > 0 ? (
                      <select
                        id={`set-metric-${f.key}`}
                        className="sx-input sx-mono"
                        style={{ fontSize: 12 }}
                        value={current}
                        onChange={(e) => setMetrics({ ...metrics, [f.key]: e.target.value })}
                      >
                        <option value="">Not set</option>
                        {selectOptions.map((opt) => (
                          <option key={opt} value={opt}>{opt}</option>
                        ))}
                      </select>
                    ) : (
                      <input
                        id={`set-metric-${f.key}`}
                        className="sx-input sx-mono"
                        style={{ fontSize: 12 }}
                        placeholder={f.def}
                        value={current}
                        onChange={(e) => setMetrics({ ...metrics, [f.key]: e.target.value })}
                      />
                    )}
                    {f.help && (
                      <div style={{ fontSize: 11, color: "var(--ink2)", marginTop: 4, lineHeight: 1.5 }}>
                        {f.help}
                      </div>
                    )}
                    {f.kind === "input" && d?.suggestion && (
                      <div style={{ display: "flex", alignItems: "center", gap: 8, marginTop: 4 }}>
                        <span className="sx-mono" style={{ fontSize: 11, color: "var(--ink2)" }}>
                          Suggested: {d.suggestion}
                        </span>
                        <button
                          type="button"
                          className="sx-btn"
                          style={{ flex: "none", padding: "2px 8px", fontSize: 10.5 }}
                          onClick={() => setMetrics({ ...metrics, [f.key]: d.suggestion as string })}
                        >
                          Use
                        </button>
                      </div>
                    )}
                    {d?.note && <div style={{ color: "var(--ink3)", fontSize: 11, marginTop: 4 }}>{d.note}</div>}
                  </div>
                )
              })}
            </div>
          </div>
        )}

        {tab === "safety" && (
          <>
            <BreakGlassControl clusterId={id} />
            <RemoveClusterControl clusterId={id} clusterName={cluster?.name ?? ""} />
          </>
        )}

        {err && <div className="sx-empty" style={{ borderColor: "var(--crit-t)", color: "var(--crit)", padding: 14, marginTop: 18 }}>{err}</div>}
      </div>

      {/* The break glass acts the moment it is clicked, so the save bar would be
          lying if it sat under it -- "Applies to all tabs above" is exactly the
          claim that tab breaks. */}
      {tab !== "safety" && (
        <div
          style={{
            position: "sticky",
            bottom: 0,
            marginTop: 28,
            maxWidth: 620,
            padding: "14px 0",
            background: "var(--paper)",
            borderTop: "1px solid var(--rule2)",
            display: "flex",
            alignItems: "center",
            gap: 12,
          }}
        >
          <button className="sx-btn primary" style={{ flex: "none", padding: "7px 18px" }} onClick={save} disabled={!isAdmin || saving}>
            {saving ? "Saving…" : saved ? "Saved ✓" : "Save changes"}
          </button>
          {!isAdmin && <span className="sx-dry" style={{ textAlign: "left" }}>Only admins can change cluster settings.</span>}
          <span style={{ color: "var(--ink3)", fontSize: 11 }}>Applies to all tabs above.</span>
        </div>
      )}
    </ConsolePage>
  )
}
