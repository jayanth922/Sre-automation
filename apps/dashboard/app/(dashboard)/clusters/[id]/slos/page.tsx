"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { SectionTitle, Spinner, Empty, ErrorNote, useFreshness } from "@/components/console/ui"
import { type SLO, type SLOStatus, type BudgetView, budgetView, burnText, round } from "@/lib/console"

const emptyForm = { name: "", sli_metric: "", target: "99.9", window_days: "30" }

interface Row extends BudgetView {
  slo: SLO
}

export default function SlosPage() {
  const { id } = useParams<{ id: string }>()
  const { received, connected } = useLiveStream(undefined, { channel: "incidents" })
  const [rows, setRows] = useState<Row[]>([])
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
      setCreateError("Name and SLI metric are required.")
      return
    }
    if (!Number.isFinite(target) || target <= 0 || target > 100) {
      setCreateError("Target must be a percentage between 0 and 100.")
      return
    }
    if (!Number.isFinite(windowDays) || windowDays <= 0) {
      setCreateError("Window (days) must be a positive number.")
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
      setCreateError(detail || (editingId ? "Could not save changes." : "Could not create SLO."))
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

  const newSloButton = (
    <button
      type="button"
      className="sx-btn"
      style={{ flex: "none", padding: "5px 10px", fontSize: 11.5 }}
      onClick={() => {
        if (showForm) {
          closeForm()
        } else {
          setCreateError(null)
          setShowForm(true)
        }
      }}
    >
      {showForm ? "Cancel" : "New SLO"}
    </button>
  )

  const form_panel = showForm && (
    <div className="sx-dry" style={{ textAlign: "left", marginBottom: 18 }}>
      <div style={{ display: "flex", flexDirection: "column", gap: 12, maxWidth: 420 }}>
        <div style={{ fontWeight: 500, fontSize: 12.5 }}>{editingId ? "Edit SLO" : "New SLO"}</div>
        <div>
          <label className="sx-label" htmlFor="slo-name">Objective name</label>
          <input
            id="slo-name"
            className="sx-input"
            placeholder="e.g. Checkout availability"
            value={form.name}
            onChange={(e) => setForm({ ...form, name: e.target.value })}
          />
        </div>
        <div>
          <label className="sx-label" htmlFor="slo-metric">SLI query (raw PromQL, resolves to a 0-100 value)</label>
          <input
            id="slo-metric"
            className="sx-input sx-mono"
            style={{ fontSize: 12 }}
            placeholder='e.g. 100 * (1 - sum(rate(http_requests_total{status=~"5.."}[5m])) / sum(rate(http_requests_total[5m])))'
            value={form.sli_metric}
            onChange={(e) => setForm({ ...form, sli_metric: e.target.value })}
          />
          <small style={{ color: "var(--ink3)", fontSize: 10.5 }}>
            Measured against this cluster&apos;s Prometheus when this page loads, then every 20s while it stays open. The budget is the SLI&apos;s average across the whole window, not its current value. Needs a Prometheus URL saved on the Infrastructure tab — without one, or without data, the budget shows as unmeasured, never as full.
          </small>
        </div>
        <div style={{ display: "flex", gap: 12 }}>
          <div style={{ flex: 1 }}>
            <label className="sx-label" htmlFor="slo-target">Target %</label>
            <input
              id="slo-target"
              className="sx-input sx-mono"
              style={{ fontSize: 12 }}
              placeholder="99.9"
              value={form.target}
              onChange={(e) => setForm({ ...form, target: e.target.value })}
            />
          </div>
          <div style={{ flex: 1 }}>
            <label className="sx-label" htmlFor="slo-window">Window (days)</label>
            <input
              id="slo-window"
              className="sx-input sx-mono"
              style={{ fontSize: 12 }}
              placeholder="30"
              value={form.window_days}
              onChange={(e) => setForm({ ...form, window_days: e.target.value })}
            />
          </div>
        </div>
        {createError && <div style={{ color: "var(--crit)", fontSize: 11 }}>{createError}</div>}
        <button
          type="button"
          className="sx-btn primary"
          style={{ flex: "none", padding: "7px 18px", alignSelf: "flex-start" }}
          onClick={saveSlo}
          disabled={creating}
        >
          {creating ? "Saving…" : editingId ? "Save changes" : "Create SLO"}
        </button>
      </div>
    </div>
  )

  return (
    <ConsolePage title="Service level objectives" live={connected} updated={freshness}>
      {loading ? (
        <Spinner />
      ) : err ? (
        <ErrorNote>Couldn’t load SLOs — the API may be unreachable.</ErrorNote>
      ) : rows.length === 0 ? (
        <>
          <SectionTitle title="Objectives" meta="0 tracked" action={newSloButton} />
          {form_panel}
          <Empty>No SLOs defined for this cluster yet.</Empty>
        </>
      ) : (
        <>
          <SectionTitle title="Objectives" meta={`${rows.length} tracked`} action={newSloButton} />
          {form_panel}
          {deleteError && (
            <div
              className="sx-empty"
              style={{
                textAlign: "left",
                padding: 12,
                marginTop: 0,
                marginBottom: 12,
                borderColor: "var(--crit-t)",
                color: "var(--crit)",
                fontSize: 12,
              }}
            >
              {deleteError}
            </div>
          )}
          <table className="sx-tbl">
            <thead>
              <tr>
                <th className="l">Objective</th>
                <th className="l">SLI</th>
                <th>Target</th>
                <th>Current</th>
                <th className="l" style={{ width: 200 }}>
                  Error budget
                </th>
                <th>Status</th>
                <th style={{ width: 210 }}></th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r) => (
                <tr key={r.slo.id}>
                  <td className="l" style={{ fontWeight: 500 }}>
                    {r.slo.name}
                  </td>
                  <td className="l" style={{ color: "var(--ink2)" }}>
                    {r.slo.sli_metric}
                  </td>
                  <td>{r.slo.target}%</td>
                  <td className={r.tone === "crit" ? "bad" : r.tone === "warn" ? "warnc" : ""}>{r.current === null ? "—" : `${round(r.current, 2)}%`}</td>
                  <td className="l">
                    <div className="sx-track" style={{ height: 6 }}>
                      <span style={{ width: `${r.remaining ?? 0}%`, background: r.tone === "unknown" ? "var(--ink3)" : `var(--${r.tone})` }} />
                    </div>
                    <small className="sx-mono" style={{ fontSize: 10, color: "var(--ink3)", display: "block" }}>
                      {r.remaining === null ? r.note : `${r.remaining}% remaining`} · {r.slo.window_days}d
                      {r.coverage !== null && r.coverage < 99.5 ? ` · data for ${Math.round(r.coverage)}% of it` : ""}
                    </small>
                    {burnText(r) && (
                      <small className="sx-mono" style={{ fontSize: 10, color: "var(--ink3)", display: "block" }}>{burnText(r)}</small>
                    )}
                  </td>
                  <td>
                    <span className={`sx-badge ${r.breaching ? "crit" : r.tone === "unknown" ? "" : r.tone}`}>
                      {r.breaching ? "Breaching" : r.tone === "unknown" ? "Unknown" : r.tone === "ok" ? "Healthy" : "At risk"}
                    </span>
                  </td>
                  <td>
                    {confirmDelete === r.slo.id ? (
                      <div style={{ display: "flex", alignItems: "center", gap: 6, justifyContent: "flex-end" }}>
                        <span style={{ fontSize: 10.5, color: "var(--ink3)", lineHeight: 1.4, textAlign: "right" }}>
                          Delete this objective and its recorded budget history? Alerting is unaffected.
                        </span>
                        <button
                          type="button"
                          className="sx-btn"
                          style={{ flex: "none", padding: "3px 9px", fontSize: 11, color: "var(--crit)", borderColor: "var(--crit-t)" }}
                          onClick={() => deleteSlo(r.slo)}
                          disabled={deletingId === r.slo.id}
                        >
                          {deletingId === r.slo.id ? "Deleting…" : "Delete"}
                        </button>
                        <button
                          type="button"
                          className="sx-btn"
                          style={{ flex: "none", padding: "3px 9px", fontSize: 11 }}
                          onClick={() => setConfirmDelete(null)}
                          disabled={deletingId === r.slo.id}
                        >
                          Cancel
                        </button>
                      </div>
                    ) : (
                      <div style={{ display: "flex", gap: 6, justifyContent: "flex-end" }}>
                        <button
                          type="button"
                          className="sx-btn"
                          style={{ flex: "none", padding: "3px 9px", fontSize: 11 }}
                          onClick={() => startEdit(r.slo)}
                        >
                          Edit
                        </button>
                        <button
                          type="button"
                          className="sx-btn"
                          style={{ flex: "none", padding: "3px 9px", fontSize: 11 }}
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
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </ConsolePage>
  )
}
