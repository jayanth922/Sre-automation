"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api, useAuth } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SectionTitle, Spinner, Empty, ErrorNote, useFreshness, Pager, usePaged } from "@/components/console/ui"
import { ServiceBudgetList } from "@/components/console/Budgets"
import { type SLO, type SLOStatus, type BudgetView, type ServiceBudgets, apiErrorDetail, budgetView, burnText, round, windowText } from "@/lib/console"

const emptyForm = { name: "", sli_metric: "", target: "99.9", window_days: "1" }

interface Row extends BudgetView {
  slo: SLO
}

export default function SlosPage() {
  const { id } = useParams<{ id: string }>()
  const { isAdmin } = useAuth()
  const { received, connected } = useLiveStream(undefined, { channel: "incidents" })
  const [rows, setRows] = useState<Row[]>([])
  const [budgets, setBudgets] = useState<ServiceBudgets | null>(null)
  // Why the last budget refresh failed, else null.
  const [budgetsErr, setBudgetsErr] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState(false)
  const [updatedAt, setUpdatedAt] = useState<number>(Date.now())
  const lastSeen = useRef(received)
  const [showForm, setShowForm] = useState(false)
  const [editingId, setEditingId] = useState<string | null>(null)
  const [form, setForm] = useState(emptyForm)
  const [creating, setCreating] = useState(false)
  const [createError, setCreateError] = useState<string | null>(null)
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null)
  const [deletingId, setDeletingId] = useState<string | null>(null)
  const [deleteError, setDeleteError] = useState<string | null>(null)

  const load = useCallback(async () => {
    api.get<ServiceBudgets>(`/clusters/${id}/budgets`).then(
      ({ data }) => {
        setBudgets(data)
        setBudgetsErr(null)
      },
      (e) => {
        setBudgets(null)
        setBudgetsErr(apiErrorDetail(e, "The API may be unreachable."))
      },
    )
    try {
      const { data: slos } = await api.get<SLO[]>(`/clusters/${id}/slos`)
      const built = await Promise.all(
        slos.map(async (s) => {
          try {
            const { data } = await api.get<SLOStatus>(`/clusters/${id}/slos/${s.id}/status`)
            return { slo: s, ...budgetView(data) }
          } catch {
            return { slo: s, ...budgetView(null) }
          }
        }),
      )
      setRows(built)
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
    const t = setInterval(load, 20000)
    return () => clearInterval(t)
  }, [load])

  // A firing/clearing incident often coincides with an error-budget change —
  // refresh burn rates immediately rather than on the next 20s tick.
  useEffect(() => {
    if (received !== lastSeen.current) {
      lastSeen.current = received
      load()
    }
  }, [received, load])

  const freshness = useFreshness(updatedAt)

  const closeForm = () => {
    setShowForm(false)
    setEditingId(null)
    setForm(emptyForm)
    setCreateError(null)
  }

  const startEdit = (slo: SLO) => {
    setCreateError(null)
    setEditingId(slo.id)
    setForm({
      name: slo.name,
      sli_metric: slo.sli_metric,
      target: String(slo.target),
      window_days: String(slo.window_days),
    })
    setShowForm(true)
  }

  const saveSlo = async () => {
    setCreateError(null)
    const target = parseFloat(form.target)
    const windowDays = parseInt(form.window_days, 10)
    if (!form.name.trim() || !form.sli_metric.trim()) {
      setCreateError("Give it a name and a query.")
      return
    }
    if (!Number.isFinite(target) || target <= 0 || target > 100) {
      setCreateError("The target must be a percentage above 0 and up to 100.")
      return
    }
    if (!Number.isFinite(windowDays) || windowDays <= 0) {
      setCreateError("The window must be a whole number of days, 1 or more.")
      return
    }
    setCreating(true)
    try {
      const body = {
        name: form.name.trim(),
        sli_metric: form.sli_metric.trim(),
        target,
        window_days: windowDays,
      }
      if (editingId) {
        await api.patch(`/clusters/${id}/slos/${editingId}`, body)
      } else {
        await api.post(`/clusters/${id}/slos`, body)
      }
      closeForm()
      await load()
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      setCreateError(detail || (editingId ? "The changes could not be saved." : "The SLO could not be added."))
    } finally {
      setCreating(false)
    }
  }

  const deleteSlo = async (slo: SLO) => {
    setDeletingId(slo.id)
    setDeleteError(null)
    try {
      await api.delete(`/clusters/${id}/slos/${slo.id}`)
      setConfirmDelete(null)
      // Editing the row that just went away would PATCH a 404 on save.
      if (editingId === slo.id) closeForm()
      await load()
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      // The delete is all-or-nothing server-side, so on any failure the
      // objective is still there — say that rather than leaving the operator
      // to guess from a row that did not disappear.
      setDeleteError(detail ?? `Could not delete “${slo.name}”. It is unchanged.`)
    } finally {
      setDeletingId(null)
    }
  }

  const openForm = () => {
    setCreateError(null)
    setShowForm(true)
  }
  const newSloButton = isAdmin && !showForm && <button type="button" className="sx-btn small" onClick={openForm}>Add an SLO</button>

  const form_panel = showForm && (
    <div className="sx-card" style={{ marginTop: 16 }}>
      <div className="sx-form" style={{ maxWidth: 640 }}>
        <h2 style={{ margin: 0, fontSize: 17, fontWeight: 650 }}>{editingId ? "Edit this SLO" : "Add an SLO"}</h2>
        <div>
          <label className="sx-label" htmlFor="slo-name">Name</label>
          <input id="slo-name" className="sx-input" placeholder="Checkout availability" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} />
        </div>
        <div>
          <label className="sx-label" htmlFor="slo-metric">What to measure, as a PromQL query</label>
          <textarea
            id="slo-metric"
            className="sx-input sx-mono"
            rows={3}
            style={{ resize: "vertical", fontSize: 13 }}
            placeholder='100 * (1 - sum(rate(http_requests_total{status=~"5.."}[5m])) / sum(rate(http_requests_total[5m])))'
            value={form.sli_metric}
            onChange={(e) => setForm({ ...form, sli_metric: e.target.value })}
          />
          <p className="sx-help">
            It must return a percentage from 0 to 100, where higher is better. The budget uses its average over the whole
            window. Without a Prometheus URL or without data, the budget shows as unmeasured, never as full.
          </p>
        </div>
        <div className="sx-row" style={{ alignItems: "flex-start", gap: 16 }}>
          <div style={{ flex: "1 1 140px" }}>
            <label className="sx-label" htmlFor="slo-target">Target, %</label>
            <input id="slo-target" className="sx-input" inputMode="decimal" placeholder="99.9" value={form.target} onChange={(e) => setForm({ ...form, target: e.target.value })} />
          </div>
          <div style={{ flex: "1 1 140px" }}>
            <label className="sx-label" htmlFor="slo-window">Window, days</label>
            <input id="slo-window" className="sx-input" inputMode="numeric" placeholder="1" value={form.window_days} onChange={(e) => setForm({ ...form, window_days: e.target.value })} />
          </div>
        </div>
        {createError && <div className="sx-help crit" role="alert">{createError}</div>}
        <div className="sx-row">
          <button type="button" className="sx-btn primary" onClick={saveSlo} disabled={creating}>
            {creating ? "Saving" : editingId ? "Save changes" : "Add SLO"}
          </button>
          <button type="button" className="sx-btn" onClick={closeForm} disabled={creating}>Cancel</button>
        </div>
      </div>
    </div>
  )

  const paged = usePaged(rows)
  return (
    <ConsolePage title="SLOs" live={connected} updated={freshness}>
      {loading ? (
        <Spinner />
      ) : err ? (
        <ErrorNote>SLOs could not be loaded. The API may be unreachable; this page retries every 20 seconds.</ErrorNote>
      ) : (
        <>
          <p className="sx-lede">
            An SLO sets how reliable a service must be. The error budget is the failure it can still afford before it
            misses that target.
          </p>
          <SectionTitle
            title="Every service"
            meta={budgets?.target_percent != null ? `${budgets.target_percent}% of requests must succeed over ${windowText(budgets.window_days)}` : undefined}
            action={<Link href={`/clusters/${id}/settings`} className="more">Change the target in Settings</Link>}
          />
          {budgetsErr ? (
            <ErrorNote>The error budgets could not be read. {budgetsErr}</ErrorNote>
          ) : budgets ? (
            <ServiceBudgetList budgets={budgets} clusterId={id} />
          ) : (
            <Spinner />
          )}

          <SectionTitle title="Your own SLOs" meta="tracked here and on Overview; the agent does not use them" action={rows.length > 0 && newSloButton} />
          {rows.length === 0 ? (
            form_panel || (
              <Empty>
                {isAdmin ? (
                  <>
                    <p style={{ margin: "0 0 14px" }}>You have not added any. Add one to track something the target above does not cover, such as one endpoint.</p>
                    <button type="button" className="sx-btn" onClick={openForm}>Add an SLO</button>
                  </>
                ) : (
                  "None have been added. Only admins can add one."
                )}
              </Empty>
            )
          ) : (
            <>
              {form_panel}
              {deleteError && <ErrorNote>{deleteError}</ErrorNote>}
              <div className="sx-list">
                {paged.rows.map((r) => (
                  <div key={r.slo.id} className="sx-rec">
                    <div style={{ minWidth: 0 }}>
                      <b>{r.slo.name}</b>
                      <div className="m">
                        {r.current === null ? "Not measured" : `Averaging ${round(r.current, 2)}%`} against a target of {r.slo.target}% over {windowText(r.slo.window_days)}
                      </div>
                      <div className="sx-track" style={{ marginTop: 12, maxWidth: 520 }}>
                        <span style={{ width: `${r.remaining ?? 0}%`, background: r.tone === "unknown" ? "var(--ink3)" : `var(--${r.tone})` }} />
                      </div>
                      <div className="m">
                        {r.remaining === null ? r.note : `${r.remaining}% of the budget is left`}
                        {r.coverage !== null && r.coverage < 99.5 ? `, from data covering ${Math.round(r.coverage)}% of the window` : ""}
                        {burnText(r) && `. ${burnText(r)}`}
                      </div>
                      <details className="sx-raw" style={{ marginTop: 6 }}>
                        <summary>Show the query</summary>
                        <div className="sx-logbox">{r.slo.sli_metric}</div>
                      </details>
                    </div>
                    <div className="when">
                      <span className={`sx-badge ${r.breaching ? "crit" : r.tone === "unknown" ? "neutral" : r.tone}`}>
                        {r.breaching ? "Breaching" : r.tone === "unknown" ? "Unknown" : r.tone === "ok" ? "Healthy" : "At risk"}
                      </span>
                      {isAdmin && confirmDelete !== r.slo.id && (
                        <div className="sx-row" style={{ marginTop: 8 }}>
                          <button type="button" className="sx-btn small" aria-label={`Edit ${r.slo.name}`} onClick={() => startEdit(r.slo)}>Edit</button>
                          <button
                            type="button"
                            className="sx-btn small danger"
                            aria-label={`Delete ${r.slo.name}`}
                            onClick={() => {
                              setDeleteError(null)
                              setConfirmDelete(r.slo.id)
                            }}
                          >
                            Delete
                          </button>
                        </div>
                      )}
                    </div>
                    {confirmDelete === r.slo.id && (
                      <div className="sx-note crit" style={{ gridColumn: "1 / -1", marginTop: 8 }}>
                        Delete this objective and its recorded budget history? Alerting is unaffected.
                        <div className="sx-btnrow">
                          <button type="button" className="sx-btn small danger" onClick={() => deleteSlo(r.slo)} disabled={deletingId === r.slo.id}>
                            {deletingId === r.slo.id ? "Deleting" : "Delete"}
                          </button>
                          <button type="button" className="sx-btn small" onClick={() => setConfirmDelete(null)} disabled={deletingId === r.slo.id}>Keep it</button>
                        </div>
                      </div>
                    )}
                  </div>
                ))}
              </div>
              <Pager {...paged} what="SLOs" />
            </>
          )}
        </>
      )}
    </ConsolePage>
  )
}
