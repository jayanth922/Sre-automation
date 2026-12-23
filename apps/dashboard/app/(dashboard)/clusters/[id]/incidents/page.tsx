"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api, useAuth } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { Spinner, Empty, ErrorNote, useFreshness, Pager, usePaged } from "@/components/console/ui"
import { IncidentRow } from "@/components/console/IncidentRow"
import { type Incident, type Severity, incidentName, sev } from "@/lib/console"

type Tab = "open" | "all" | "resolved"
type SevFilter = "all" | Severity

/** Severity starts empty because the API refuses to guess one, and so should this. */
type TriggerForm = { title: string; description: string; severity: Severity | "" }
const EMPTY_TRIGGER: TriggerForm = { title: "", description: "", severity: "" }

/** `matchedExisting` separates "opened an investigation" from "found one already
 *  running", which the endpoint reports with the same response body. */
type TriggerResult = { incident: Incident; matchedExisting: boolean }

export default function IncidentsPage() {
  const { id } = useParams<{ id: string }>()
  const { isAdmin } = useAuth()
  // Live incident lifecycle feed — opens/resolves push here so the list reflects
  // them within ~1s instead of waiting for the fallback poll.
  const { received, connected } = useLiveStream(undefined, { channel: "incidents" })
  const [incidents, setIncidents] = useState<Incident[]>([])
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState(false)
  const [updatedAt, setUpdatedAt] = useState<number>(Date.now())
  const [tab, setTab] = useState<Tab>("open")
  const [q, setQ] = useState("")
  const [sevFilter, setSevFilter] = useState<SevFilter>("all")
  const lastSeen = useRef(received)
  const [showTrigger, setShowTrigger] = useState(false)
  const [trigger, setTrigger] = useState<TriggerForm>(EMPTY_TRIGGER)
  const [triggering, setTriggering] = useState(false)
  const [triggerError, setTriggerError] = useState<string | null>(null)
  const [triggerResult, setTriggerResult] = useState<TriggerResult | null>(null)

  const load = useCallback(async () => {
    try {
      const { data } = await api.get<Incident[]>(`/clusters/${id}/incidents`)
      setIncidents(data)
      setErr(false)
      setUpdatedAt(Date.now())
    } catch {
      setErr(true)
    } finally {
      setLoading(false)
    }
  }, [id])

  useEffect(() => {
    load()
    // Live push covers real-time; the interval is just a slow safety net.
    const t = setInterval(load, 30000)
    return () => clearInterval(t)
  }, [load])

  // Refetch the instant an incident opens or resolves.
  useEffect(() => {
    if (received !== lastSeen.current) {
      lastSeen.current = received
      load()
    }
  }, [received, load])

  const open = incidents.filter((i) => i.status !== "resolved")
  const resolved = incidents.filter((i) => i.status === "resolved")
  const shown = tab === "open" ? open : tab === "resolved" ? resolved : incidents
  const ql = q.trim().toLowerCase()
  const filtered = shown.filter((i) => {
    if (sevFilter !== "all" && i.severity !== sevFilter) return false
    if (ql && !`${i.title} ${incidentName(i.title)} ${i.id} ${i.description ?? ""} ${i.summary ?? ""}`.toLowerCase().includes(ql)) return false
    return true
  })
  const paged = usePaged(
    filtered.slice().sort((a, b) => +new Date(b.created_at) - +new Date(a.created_at)),
    `${tab} ${sevFilter} ${ql}`,
  )
  const filtersActive = ql !== "" || sevFilter !== "all"
  const freshness = useFreshness(updatedAt)

  const closeTrigger = () => {
    setShowTrigger(false)
    setTrigger(EMPTY_TRIGGER)
    setTriggerError(null)
  }

  const startInvestigation = async () => {
    const title = trigger.title.trim()
    const severity = trigger.severity
    if (!title) {
      setTriggerError("Give it a title. That title is the alert name the agent investigates.")
      return
    }
    if (!severity) {
      setTriggerError("Pick a severity. There is no default.")
      return
    }
    setTriggering(true)
    setTriggerError(null)
    // Captured before the POST: an open incident with this exact title is
    // returned as-is rather than duplicated, and the response looks identical
    // either way. Whether we already knew the id is the only honest signal.
    const known = new Set(incidents.map((i) => i.id))
    const postedAt = Date.now()
    try {
      const { data } = await api.post<Incident>(`/clusters/${id}/trigger`, {
        title,
        description: trigger.description.trim() || null,
        severity,
      })
      // The id check is exact but only as current as the last poll; the age
      // check catches one opened since. A minute of slack keeps clock skew
      // between browser and server from reading a new incident as an old one.
      const predatesThisRequest = +new Date(data.created_at) < postedAt - 60_000
      setTriggerResult({
        incident: data,
        matchedExisting: known.has(data.id) || predatesThisRequest,
      })
      closeTrigger()
      await load()
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      setTriggerError(detail ?? "Could not start the investigation. No incident was opened.")
    } finally {
      setTriggering(false)
    }
  }

  const triggerPanel = showTrigger && (
    <div className="sx-card" style={{ marginTop: 16 }}>
      <div className="sx-form sx-field">
        <div>
          <label className="sx-label" htmlFor="trigger-title">What is wrong</label>
          <input
            id="trigger-title"
            className="sx-input"
            placeholder="Slow responses since the last deploy"
            value={trigger.title}
            onChange={(e) => setTrigger({ ...trigger, title: e.target.value })}
          />
          <p className="sx-help">
            The agent treats this as the alert name. If an incident with the same title is already open, you get that one
            and no second investigation starts.
          </p>
        </div>
        <div role="group" aria-labelledby="trigger-sev">
          <span className="sx-label" id="trigger-sev">Severity</span>
          <div className="sx-row">
            {(["critical", "high", "medium", "low"] as Severity[]).map((s) => (
              <button
                key={s}
                type="button"
                aria-pressed={trigger.severity === s}
                className={`sx-btn small${trigger.severity === s ? " primary" : ""}`}
                onClick={() => setTrigger({ ...trigger, severity: s })}
              >
                {sev(s).label}
              </button>
            ))}
          </div>
          <p className="sx-help">
            Pick what you observed. It sets how urgently the agent plans and what approval it needs before changing anything.
          </p>
        </div>
        <div>
          <label className="sx-label" htmlFor="trigger-desc">Context (optional)</label>
          <textarea
            id="trigger-desc"
            className="sx-input"
            rows={3}
            style={{ resize: "vertical" }}
            placeholder="What you saw, and where"
            value={trigger.description}
            onChange={(e) => setTrigger({ ...trigger, description: e.target.value })}
          />
          <p className="sx-help">
            To point the agent at a service, add a line such as{" "}
            <code className="sx-mono">{'Labels: {"service": "your-service"}'}</code>
          </p>
        </div>
        {triggerError && <div className="sx-help crit" role="alert">{triggerError}</div>}
        <div className="sx-row">
          <button type="button" className="sx-btn primary" onClick={startInvestigation} disabled={triggering}>
            {triggering ? "Starting" : "Start investigation"}
          </button>
          <button type="button" className="sx-btn" onClick={closeTrigger} disabled={triggering}>Cancel</button>
        </div>
      </div>
    </div>
  )

  const triggerNote = triggerResult && (
    <div className={`sx-note ${triggerResult.matchedExisting ? "warn" : "ok"}`} role="status">
      {triggerResult.matchedExisting
        ? "An incident with that title is already open, so no new one was started."
        : "Investigation started."}{" "}
      <Link href={`/clusters/${id}/incidents/${triggerResult.incident.id}`}>
        Open {incidentName(triggerResult.incident.title)}
      </Link>
    </div>
  )

  const tabs: [Tab, string, number][] = [["open", "Open", open.length], ["resolved", "Resolved", resolved.length], ["all", "All", incidents.length]]

  return (
    <ConsolePage title="Incidents" live={connected} updated={freshness}>
      {loading ? (
        <Spinner />
      ) : err ? (
        <ErrorNote>Incidents could not be loaded. The API may be unreachable; this page retries every 30 seconds.</ErrorNote>
      ) : (
        <>
          <div className="sx-row" style={{ marginTop: 20, justifyContent: "space-between" }}>
            <div className="sx-tabs" style={{ margin: 0 }}>
              {tabs.map(([t, label, n]) => (
                <button key={t} className={tab === t ? "on" : ""} aria-pressed={tab === t} onClick={() => setTab(t)}>
                  {label}<span className="n">{n}</span>
                </button>
              ))}
            </div>
            {isAdmin && !showTrigger && (
              <button
                type="button"
                className="sx-btn"
                onClick={() => {
                  setTriggerError(null)
                  setTriggerResult(null)
                  setShowTrigger(true)
                }}
              >
                Start investigation
              </button>
            )}
          </div>

          {triggerPanel}
          {triggerNote}

          {incidents.length > 0 && (
            <div className="sx-row" style={{ marginTop: 14 }}>
              <input
                className="sx-input"
                style={{ flex: "1 1 220px", maxWidth: 380 }}
                aria-label="Search incidents"
                placeholder="Search by title, service or finding"
                value={q}
                onChange={(e) => setQ(e.target.value)}
              />
              <select
                className="sx-input"
                style={{ width: "auto" }}
                aria-label="Severity"
                value={sevFilter}
                onChange={(e) => setSevFilter(e.target.value as SevFilter)}
              >
                <option value="all">Any severity</option>
                {(["critical", "high", "medium", "low"] as Severity[]).map((s) => (
                  <option key={s} value={s}>{sev(s).label}</option>
                ))}
              </select>
            </div>
          )}

          {filtered.length === 0 ? (
            <Empty>
              {filtersActive ? (
                <>
                  No incident here matches.{" "}
                  <button className="sx-link" onClick={() => { setQ(""); setSevFilter("all") }}>Clear the filters</button>
                </>
              ) : incidents.length === 0 ? (
                "No incidents yet. One opens when an alert arrives, or when you start an investigation yourself."
              ) : tab === "open" ? (
                <>
                  No incident is open.{" "}
                  <button className="sx-link" onClick={() => setTab("resolved")}>See the {resolved.length} resolved</button>
                </>
              ) : (
                "No incident has been resolved yet."
              )}
            </Empty>
          ) : (
            <>
              <div className="sx-list">{paged.rows.map((i) => <IncidentRow key={i.id} inc={i} clusterId={id} />)}</div>
              <Pager {...paged} what="incidents" />
            </>
          )}
        </>
      )}
    </ConsolePage>
  )
}
