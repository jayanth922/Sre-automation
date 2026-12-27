"use client"

import { useCallback, useEffect, useState, type ReactNode } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api, useAuth } from "@/lib/auth-context"
import { useCluster } from "@/components/console/ClusterContext"
import { ConsolePage } from "@/components/console/ConsolePage"
import { AgentAccess } from "@/components/console/AgentAccess"
import { BreakGlassControl } from "@/components/console/BreakGlass"
import { LiveFixesControl } from "@/components/console/LiveFixes"
import { RemoveClusterControl } from "@/components/console/RemoveCluster"
import { ErrorNote, SectionTitle } from "@/components/console/ui"
import { apiErrorDetail } from "@/lib/console"

interface ConnCheck {
  name: string
  configured: boolean
  ok: boolean | null
  detail: string
}

// Mirrors backend examples (src/sre_agent/metrics_profile.EXAMPLES and
// SEVERITY_EXAMPLES) — shown only as placeholder illustrations. The fields
// not marked optional are required: Prometheus-backed queries refuse to run for this
// cluster until every one is set explicitly. The usage
// fields answer questions on Ask the metrics; the other optional ones feed the
// severity engine. Leaving the saturation query or the availability
// target unset is safe, it just means every remediation plan needs a human.
// The two latency fields are set together or not at all.
const METRIC_FIELDS: {
  key: string
  label: string
  def: string
  kind: "select" | "input"
  optional?: boolean
  usage?: boolean
  help?: string
}[] = [
  { key: "service_label", label: "Service label", def: "service", kind: "select" },
  { key: "request_metric", label: "Request counter metric", def: "http_requests_total", kind: "select" },
  { key: "status_label", label: "Status label", def: "status", kind: "select" },
  { key: "error_regex", label: "Error status selector", def: "5..", kind: "input" },
  { key: "latency_histogram", label: "Latency histogram metric", def: "http_request_duration_seconds", kind: "select" },
  { key: "cpu_query", label: "CPU query (optional)", def: "avg(rate(container_cpu_usage_seconds_total[5m])) * 100", kind: "input", optional: true, usage: true, help: "Answers CPU questions on Ask the metrics. Leave it empty if your Prometheus has no CPU metrics." },
  { key: "mem_query", label: "Memory query (optional)", def: "sum(container_memory_usage_bytes) / (1024*1024*1024)", kind: "input", optional: true, usage: true, help: "The same, for memory questions." },
  {
    key: "saturation_query",
    label: "Saturation ratio query",
    def: 'max(label_replace(avg(rate(process_cpu_seconds_total{job="$service"}[5m])) / avg(kube_pod_container_resource_limits{resource="cpu",container="$service"}), "resource", "cpu", "", "") or label_replace(max(process_resident_memory_bytes{job="$service"}) / max(kube_pod_container_resource_limits{resource="memory",container="$service"}), "resource", "memory", "", ""))',
    kind: "input",
    optional: true,
    help: "Must return 0.0–1.0, not a percentage. $service is replaced with the alerting service's name, so the reading describes that service rather than a cluster-wide average. The example takes the larger of CPU and memory use. Separate from the CPU query above, whose unit is yours to choose.",
  },
  {
    key: "memory_saturation_query",
    label: "Memory-to-limit query",
    def: 'max(process_resident_memory_bytes{job="$service"}) / max(kube_pod_container_resource_limits{resource="memory",container="$service"})',
    kind: "input",
    optional: true,
    help: "Memory as a fraction of its limit, where 1.0 is the limit and the container is killed. $service is replaced as above. Severity reads it and its trend: a leak that will reach the limit within 30 minutes is rated at least SEV2 for a user-facing service (SEV3 otherwise), though no request has failed yet. The saturation query cannot stand in for it, because its max() hides which resource it read.",
  },
  {
    key: "slo_target",
    label: "Availability SLO target",
    def: "0.99",
    kind: "input",
    optional: true,
    help: "A fraction between 0 and 1. The error budget is 1 − this, and the burn rate is measured against it.",
  },
  {
    key: "latency_slo_seconds",
    label: "Latency SLO threshold in seconds",
    def: "1",
    kind: "input",
    optional: true,
    help: "Must be one of the latency histogram's own bucket bounds. Without a latency SLO, a service that is slow but never fails is rated as healthy. Set it together with the target below.",
  },
  {
    key: "latency_slo_target",
    label: "Latency SLO target",
    def: "0.95",
    kind: "input",
    optional: true,
    help: "The fraction of requests, between 0 and 1, that must finish within the threshold above.",
  },
]

const CRITICAL = "critical_services"

/** The comma list the admin edits, from the JSON list the profile stores. */
function criticalText(saved: string | undefined): string | null {
  if (saved === undefined) return null
  try {
    const names: unknown = JSON.parse(saved)
    return Array.isArray(names) ? names.join(", ") : null
  } catch {
    return null
  }
}

const splitNames = (text: string) => [...new Set(text.split(",").map((n) => n.trim()).filter(Boolean))]

interface MetricFieldDiscovery {
  by_label?: Record<string, string[]>
  candidates?: string[]
  suggestion?: string | null
  note?: string | null
}

/** One setting: its name, its control, and what it is for. */
function Field({ id, label, help, children }: { id: string; label: string; help?: ReactNode; children: ReactNode }) {
  return (
    <div>
      <label className="sx-label" htmlFor={id}>{label}</label>
      {children}
      {help && <p className="sx-help">{help}</p>}
    </div>
  )
}

const KEEP = "Leave blank to keep the saved one"
const TABS = [
  ["infra", "Infrastructure"],
  ["integrations", "Integrations"],
  ["ai", "AI & metrics"],
  ["safety", "Safety"],
] as const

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
    k8s_ca_cert: "",
    notion_database_id: "",
    notion_api_key: "",
    namespace: "",
    llm_provider: "",
    llm_model: "",
    llm_base_url: "",
    llm_api_key: "",
    llm_router_enabled: false,
    approval_ttl_minutes: "",
    sandbox_runner_image: "",
  })
  const [models, setModels] = useState<{ id: string; display_name: string }[]>([])
  const [modelsLoading, setModelsLoading] = useState(false)
  const [modelsError, setModelsError] = useState<string | null>(null)
  const [discovery, setDiscovery] = useState<Record<string, MetricFieldDiscovery> | null>(null)
  // null: never said, so the agent treats every service as critical.
  const [critical, setCritical] = useState<string | null>(null)
  const [discovering, setDiscovering] = useState(false)
  const [discoveryError, setDiscoveryError] = useState<string | null>(null)
  const [slackTeamId, setSlackTeamId] = useState<string | null>(null)
  const [slackLoadErr, setSlackLoadErr] = useState<string | null>(null)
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
  }, [])

  useEffect(() => {
    if (!cluster) return
    setEndpoints({
      name: cluster.name ?? "",
      approval_ttl_minutes:
        cluster.approval_ttl_minutes == null ? "" : String(cluster.approval_ttl_minutes),
      sandbox_runner_image: cluster.sandbox_runner_image ?? "",
      prometheus_url: cluster.prometheus_url ?? "",
      loki_url: cluster.loki_url ?? "",
      github_repo: cluster.github_repo ?? "",
      github_token: "",
      k8s_api_server: cluster.k8s_api_server ?? "",
      k8s_token: "",
      k8s_ca_cert: cluster.k8s_ca_cert ?? "",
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
      const saved = cluster.metrics_config ? (JSON.parse(cluster.metrics_config) as Record<string, string>) : {}
      setMetrics(saved)
      setCritical(criticalText(saved[CRITICAL]))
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
        endpoints.llm_api_key ? { api_key: endpoints.llm_api_key, base_url: endpoints.llm_base_url } : {}
      )
      setModels(data.models)
      if (data.models.length === 0) {
        setModelsError("Anthropic returned no models for this key.")
      }
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      setModelsError(detail || "The model list could not be loaded.")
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
      setDiscoveryError(detail || "Prometheus could not be read, so nothing was suggested.")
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
      if (critical !== null) cleanMetrics[CRITICAL] = JSON.stringify(splitNames(critical))
      await api.patch(`/clusters/${id}`, {
        name: endpoints.name || undefined,
        // Sent blank so they can be cleared, once the saved values have loaded.
        prometheus_url: cluster ? endpoints.prometheus_url : undefined,
        loki_url: cluster ? endpoints.loki_url : undefined,
        github_repo: endpoints.github_repo || undefined,
        github_token: endpoints.github_token || undefined,
        k8s_api_server: endpoints.k8s_api_server || undefined,
        k8s_token: endpoints.k8s_token || undefined,
        k8s_ca_cert: cluster ? endpoints.k8s_ca_cert : undefined,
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
        // Blank means "use the built-in default", so this goes as null
        // rather than being dropped -- omitting it could never clear one.
        approval_ttl_minutes: endpoints.approval_ttl_minutes.trim()
          ? Number(endpoints.approval_ttl_minutes)
          : null,
        sandbox_runner_image: endpoints.sandbox_runner_image,
      })
      setSaved(true)
      setTimeout(() => window.location.reload(), 700)
    } catch (e) {
      const ax = e as { response?: { data?: { detail?: string }; status?: number } }
      setErr(ax.response?.status === 403 ? "Only admins can change cluster settings." : ax.response?.data?.detail ?? "The settings could not be saved. Nothing was changed.")
    } finally {
      setSaving(false)
    }
  }

  const failing = conns?.filter((c) => c.ok === false) ?? []
  const working = conns?.filter((c) => c.ok === true).length ?? 0
  const required = METRIC_FIELDS.filter((f) => !f.optional)
  const optional = METRIC_FIELDS.filter((f) => f.optional && !f.usage)
  const usage = METRIC_FIELDS.filter((f) => f.usage)
  const marked = new Set(splitNames(critical ?? ""))
  const suggestedServices = (discovery?.[CRITICAL]?.by_label?.[metrics.service_label ?? ""] ?? []).filter((n) => !marked.has(n))

  const metricField = (f: (typeof METRIC_FIELDS)[number]) => {
    const d = discovery?.[f.key]
    const current = metrics[f.key] ?? ""
    const candidates = d?.candidates ?? []
    const selectOptions = current && !candidates.includes(current) ? [current, ...candidates] : candidates
    const fieldId = `set-metric-${f.key}`
    return (
      <Field key={f.key} id={fieldId} label={f.label} help={f.help}>
        {f.kind === "select" && selectOptions.length > 0 ? (
          <select id={fieldId} className="sx-input" value={current} onChange={(e) => setMetrics({ ...metrics, [f.key]: e.target.value })}>
            <option value="">Not set</option>
            {selectOptions.map((opt) => <option key={opt} value={opt}>{opt}</option>)}
          </select>
        ) : (
          <input
            id={fieldId}
            className={`sx-input ${f.key.endsWith("_query") ? "sx-mono" : ""}`}
            placeholder={f.def}
            value={current}
            onChange={(e) => setMetrics({ ...metrics, [f.key]: e.target.value })}
          />
        )}
        {f.kind === "input" && d?.suggestion && (
          <div className="sx-row" style={{ marginTop: 6 }}>
            <span className="sx-help" style={{ margin: 0 }}>Found on your Prometheus: <span className="sx-mono">{d.suggestion}</span></span>
            <button type="button" className="sx-btn small" onClick={() => setMetrics({ ...metrics, [f.key]: d.suggestion as string })}>Use it</button>
          </div>
        )}
        {d?.note && <p className="sx-help">{d.note}</p>}
      </Field>
    )
  }

  return (
    <ConsolePage title="Settings">
      <div className="sx-tabs" role="group" aria-label="Settings sections">
        {TABS.map(([key, label]) => (
          <button key={key} className={tab === key ? "on" : ""} aria-pressed={tab === key} onClick={() => setTab(key)}>{label}</button>
        ))}
      </div>

      <div className="sx-console">
        <div style={{ minWidth: 0 }}>
          {tab === "infra" && (
            <div className="sx-form" style={{ maxWidth: 620 }}>
              <SectionTitle title="This cluster" />
              <Field id="set-name" label="Cluster name">
                <input id="set-name" className="sx-input" value={endpoints.name} onChange={(e) => setEndpoints({ ...endpoints, name: e.target.value })} />
              </Field>
              <Field id="set-ns" label="Namespace" help="Required. The agent reads and changes only this Kubernetes namespace. Connect each app or tenant as its own cluster.">
                <input id="set-ns" className="sx-input" placeholder="production" value={endpoints.namespace} onChange={(e) => setEndpoints({ ...endpoints, namespace: e.target.value })} />
              </Field>
              <Field id="set-ttl" label="Minutes to approve a fix" help="After this long without an answer in Slack, a proposed fix expires.">
                <input id="set-ttl" className="sx-input" placeholder="30 if left blank" value={endpoints.approval_ttl_minutes} onChange={(e) => setEndpoints({ ...endpoints, approval_ttl_minutes: e.target.value })} inputMode="numeric" />
              </Field>

              <SectionTitle title="Where the agent looks" />
              <Field id="set-prom" label="Prometheus URL">
                <input id="set-prom" className="sx-input" placeholder="https://prometheus.example.com:9090" value={endpoints.prometheus_url} onChange={(e) => setEndpoints({ ...endpoints, prometheus_url: e.target.value })} />
              </Field>
              <Field id="set-loki" label="Loki URL">
                <input id="set-loki" className="sx-input" placeholder="https://loki.example.com:3100" value={endpoints.loki_url} onChange={(e) => setEndpoints({ ...endpoints, loki_url: e.target.value })} />
              </Field>
              <Field id="set-k8s-server" label="Kubernetes API server">
                <input id="set-k8s-server" className="sx-input" placeholder="https://host:6443" value={endpoints.k8s_api_server} onChange={(e) => setEndpoints({ ...endpoints, k8s_api_server: e.target.value })} />
              </Field>
              <Field id="set-k8s-token" label="Kubernetes token" help="The agent reads this cluster and runs approved fixes with this token, so it can do only what the token allows. A saved token is never shown.">
                <input id="set-k8s-token" className="sx-input" placeholder={cluster?.k8s_api_server ? KEEP : "Service account token"} value={endpoints.k8s_token} onChange={(e) => setEndpoints({ ...endpoints, k8s_token: e.target.value })} type="password" autoComplete="new-password" />
              </Field>
              <Field id="set-k8s-ca" label="Kubernetes CA certificate" help="Needed when the API server's certificate is self-signed, as on most private clusters. Paste the PEM text, or the certificate-authority-data value from a kubeconfig. Without it, a self-signed server is refused.">
                <textarea id="set-k8s-ca" className="sx-input sx-mono" rows={4} placeholder="-----BEGIN CERTIFICATE-----" value={endpoints.k8s_ca_cert} onChange={(e) => setEndpoints({ ...endpoints, k8s_ca_cert: e.target.value })} autoComplete="off" spellCheck={false} />
              </Field>
              <Field id="set-repo" label="GitHub repository">
                <input id="set-repo" className="sx-input" placeholder="org/repo" value={endpoints.github_repo} onChange={(e) => setEndpoints({ ...endpoints, github_repo: e.target.value })} />
              </Field>
              <Field id="set-gh-token" label="GitHub token" help="The agent reads the repository and opens pull requests with this token, so it needs write access to code and pull requests. A saved token is never shown.">
                <input id="set-gh-token" className="sx-input" placeholder={cluster?.github_repo ? KEEP : "ghp_…"} value={endpoints.github_token} onChange={(e) => setEndpoints({ ...endpoints, github_token: e.target.value })} type="password" autoComplete="new-password" />
              </Field>
              <Field id="set-runner" label="Test image" help="The container image Sentinel tests a code fix in before it opens a pull request. It needs git, your project's dependencies, and the repository as its working directory. Without one, Sentinel writes no code fixes.">
                <input id="set-runner" className="sx-input" placeholder="registry.example.com/org/repo-tests:latest" value={endpoints.sandbox_runner_image} onChange={(e) => setEndpoints({ ...endpoints, sandbox_runner_image: e.target.value })} spellCheck={false} />
              </Field>
            </div>
          )}

          {tab === "integrations" && (
            <div className="sx-form" style={{ maxWidth: 620 }}>
              <div>
                <SectionTitle title="Notion runbooks" />
                <p className="sx-lede">
                  The agent only applies fixes a runbook prescribes, and Notion is where it reads them. Share your runbook
                  database with a Notion integration, then paste both values here.
                </p>
              </div>
              <Field id="set-notion-db" label="Database ID">
                <input id="set-notion-db" className="sx-input" placeholder="32 characters, from the database URL" value={endpoints.notion_database_id} onChange={(e) => setEndpoints({ ...endpoints, notion_database_id: e.target.value })} autoComplete="off" />
              </Field>
              <Field id="set-notion-key" label="Integration token" help="A saved token is never shown.">
                <input id="set-notion-key" className="sx-input" placeholder={cluster?.notion_database_id ? KEEP : "ntn_…"} value={endpoints.notion_api_key} onChange={(e) => setEndpoints({ ...endpoints, notion_api_key: e.target.value })} type="password" autoComplete="new-password" />
              </Field>

              <div>
                <SectionTitle
                  title="Slack"
                  meta={slackTeamId ? `connected to workspace ${slackTeamId}` : slackLoadErr ? `unknown: ${slackLoadErr}` : "not connected"}
                />
                <p className="sx-lede">
                  Incidents are posted here, and fixes are approved here. One Slack connection serves every cluster in the
                  organization. It is set on the{" "}
                  <Link className="sx-link" href={`/clusters/${id}/team#connections`}>Team page</Link>.
                </p>
              </div>

              <AgentAccess clusterId={id} isAdmin={isAdmin} />
            </div>
          )}

          {tab === "ai" && (
            <div className="sx-form" style={{ maxWidth: 620 }}>
              <div>
                <SectionTitle title="Model" />
                <p className="sx-lede">{cluster?.llm_key_saved
                    ? "The agent runs on Claude, using the Anthropic key saved here."
                    : cluster
                      ? "The agent runs on Claude. There is no Anthropic key yet, so it cannot investigate anything until you save one."
                      : "The agent runs on Claude."}</p>
              </div>
              <Field id="set-llm-key" label="Anthropic API key" help="A saved key is never shown.">
                <input id="set-llm-key" className="sx-input" placeholder={cluster?.llm_key_saved ? KEEP : "sk-ant-…"} value={endpoints.llm_api_key} onChange={(e) => setEndpoints({ ...endpoints, llm_api_key: e.target.value })} type="password" autoComplete="new-password" />
              </Field>
              <Field id="set-llm-url" label="API address (optional)" help="Only for a proxy or self-hosted gateway. If you change it, enter the key again: a saved key is never sent to a new address.">
                <input id="set-llm-url" className="sx-input" placeholder="api.anthropic.com" value={endpoints.llm_base_url} onChange={(e) => setEndpoints({ ...endpoints, llm_base_url: e.target.value })} />
              </Field>
              <label className="sx-check">
                <input type="checkbox" checked={endpoints.llm_router_enabled} onChange={(e) => setEndpoints({ ...endpoints, llm_router_enabled: e.target.checked })} />
                <span>
                  <b>Choose the model for each step (recommended)</b>
                  <span className="sx-help" style={{ display: "block" }}>
                    Faster, cheaper Claude models route and summarize; stronger ones plan and review. Turn it off to use one
                    model for everything.
                  </span>
                </span>
              </label>
              {!endpoints.llm_router_enabled && (
                <Field id="set-llm-model" label="Model for every step">
                  <div className="sx-row" style={{ flexWrap: "nowrap" }}>
                    {models.length > 0 ? (
                      <select id="set-llm-model" className="sx-input" value={endpoints.llm_model} onChange={(e) => setEndpoints({ ...endpoints, llm_model: e.target.value })}>
                        <option value="">Not set</option>
                        {endpoints.llm_model && !models.some((m) => m.id === endpoints.llm_model) && (
                          <option value={endpoints.llm_model}>{endpoints.llm_model}</option>
                        )}
                        {models.map((m) => <option key={m.id} value={m.id}>{m.display_name}</option>)}
                      </select>
                    ) : (
                      <input id="set-llm-model" className="sx-input" placeholder="claude-sonnet-5" value={endpoints.llm_model} onChange={(e) => setEndpoints({ ...endpoints, llm_model: e.target.value })} />
                    )}
                    <button type="button" className="sx-btn" onClick={loadModels} disabled={!isAdmin || modelsLoading}>{modelsLoading ? "Loading" : "List models"}</button>
                  </div>
                  {modelsError && <ErrorNote>{modelsError}</ErrorNote>}
                </Field>
              )}

              <div>
                <SectionTitle
                  title="Your metric names"
                  action={
                    <button type="button" className="sx-btn small" onClick={discoverMetrics} disabled={!isAdmin || discovering || !cluster?.prometheus_url}>
                      {discovering ? "Looking" : "Suggest from Prometheus"}
                    </button>
                  }
                />
                <p className="sx-lede">
                  The first {required.length} are required: until they are set, the agent and the Services page cannot read this
                  cluster&apos;s metrics. The grey text is only an example. Suggestions are not applied until you pick them
                  and save.
                </p>
                {!cluster?.prometheus_url && <p className="sx-help">Save a Prometheus URL on the Infrastructure tab to get suggestions.</p>}
                {discoveryError && <ErrorNote>{discoveryError}</ErrorNote>}
              </div>
              {required.map(metricField)}
              {usage.map(metricField)}

              <div>
                <SectionTitle title="How severity is judged" meta="optional" />
                <p className="sx-lede">
                  These let the agent measure how urgent an incident is. Without the saturation query or the availability
                  target, every fix waits for a person.
                </p>
              </div>
              <Field
                id="set-critical"
                label="Critical services"
                help="Services your customers or revenue depend on. A failure in one of these is rated more severe."
              >
                <select
                  id="set-critical"
                  className="sx-input"
                  value={critical === null ? "all" : "some"}
                  onChange={(e) => setCritical(e.target.value === "all" ? null : "")}
                >
                  <option value="all">Treat every service as critical</option>
                  <option value="some">Only the ones I name</option>
                </select>
                {critical !== null && (
                  <>
                    <input
                      className="sx-input"
                      style={{ marginTop: 8 }}
                      aria-label="Names of the critical services, separated by commas"
                      placeholder="Service names, separated by commas"
                      value={critical}
                      onChange={(e) => setCritical(e.target.value)}
                    />
                    {suggestedServices.length > 0 && (
                      <div className="sx-row" style={{ marginTop: 6, flexWrap: "wrap" }}>
                        <span className="sx-help" style={{ margin: 0 }}>Found on your Prometheus:</span>
                        {suggestedServices.map((name) => (
                          <button key={name} type="button" className="sx-btn small" onClick={() => setCritical([...splitNames(critical), name].join(", "))}>
                            Add {name}
                          </button>
                        ))}
                      </div>
                    )}
                    {splitNames(critical).length === 0 && <p className="sx-help">Saved empty, no service counts as critical.</p>}
                  </>
                )}
              </Field>
              {optional.map(metricField)}
            </div>
          )}

        {tab === "safety" && (
          <>
            <LiveFixesControl clusterId={id} saved={cluster?.live_fixes_enabled} />
            <BreakGlassControl clusterId={id} />
            <RemoveClusterControl clusterId={id} clusterName={cluster?.name ?? ""} />
          </>
        )}

          {err && <ErrorNote>{err}</ErrorNote>}

          {/* The emergency lock acts the moment it is clicked, so a save bar
              under it would be lying: "Saves every tab" is exactly the claim
              that tab breaks. */}
          {tab !== "safety" && (
            <div className="sx-savebar">
              <button className="sx-btn primary" onClick={save} disabled={!isAdmin || saving}>
                {saving ? "Saving" : saved ? "Saved" : "Save changes"}
              </button>
              <span className="sx-help">{isAdmin ? "Saves the changes on every tab." : "Only admins can change cluster settings."}</span>
            </div>
          )}
        </div>

        <aside className="sx-side">
          <SectionTitle
            title="Connections"
            action={<button className="sx-btn small" onClick={checkConnections} disabled={checking}>{checking ? "Checking" : "Check again"}</button>}
          />
          {conns === null ? (
            checking ? <p className="sx-help">Checking each connection.</p> : <ErrorNote>{`Could not run the connection check: ${connsErr ?? "no reason given"}.`}</ErrorNote>
          ) : (
            <>
              <p className="sx-help" style={{ marginTop: 8 }}>
                {working} of {conns.length} work{failing.length > 0 ? `. Failing: ${failing.map((c) => c.name).join(", ")}` : ""}.
              </p>
              {conns.map((c) => {
                const tone = c.ok === true ? "ok" : c.ok === false ? "crit" : c.configured ? "warn" : "neutral"
                const label = c.ok === true ? "Working" : c.ok === false ? "Failing" : c.configured ? "Unknown" : "Not set"
                return (
                  <div key={c.name} style={{ padding: "11px 0", borderBottom: "1px solid var(--rule)" }}>
                    <div className="sx-row" style={{ justifyContent: "space-between" }}>
                      <b style={{ fontWeight: 600 }}>{c.name}</b>
                      <span className={`sx-badge ${tone}`}>{label}</span>
                    </div>
                    <div className="sx-help" style={{ overflowWrap: "anywhere" }}>{c.detail}</div>
                  </div>
                )
              })}
            </>
          )}
        </aside>
      </div>
    </ConsolePage>
  )
}
