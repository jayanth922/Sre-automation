"use client"

import { useState } from "react"
import { ErrorNote } from "@/components/console/ui"
import { api, useAuth } from "@/lib/auth-context"

/**
 * Removes a cluster from Sentinel. Admin-only, acts at once, cannot be undone.
 *
 * The confirmation asks for the cluster's name, not a second click: the delete
 * takes the cluster's whole history with it, and a name typed on purpose is
 * hard to give by accident. The backend refuses while work is in flight and
 * says why; that reason is shown as it comes.
 */
export function RemoveClusterControl({ clusterId, clusterName }: { clusterId: string; clusterName: string }) {
  const { user } = useAuth()
  const isAdmin = (user?.role ?? "member") === "admin"
  const [confirming, setConfirming] = useState(false)
  const [typed, setTyped] = useState("")
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const matches = clusterName !== "" && typed.trim() === clusterName

  const remove = async () => {
    setBusy(true)
    setErr(null)
    try {
      await api.delete(`/clusters/${clusterId}`)
      // A full load, not a client-side push: every cached view of this cluster
      // (rail, toasts, live streams) has to go with it.
      window.location.assign("/")
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      setErr(detail ?? `Could not remove “${clusterName}”. It is unchanged.`)
      setBusy(false)
    }
  }

  const cancel = () => {
    setConfirming(false)
    setTyped("")
    setErr(null)
  }

  return (
    <section style={{ marginTop: 40 }}>
      <div className="sx-secttl">
        <h2>Remove this cluster</h2>
      </div>
      <p className="sx-lede">
        Deletes the cluster from Sentinel with its incidents, agent runs, SLOs, audit history, settings and credentials.
        Nothing in the cluster itself changes. This cannot be undone, and it is refused while an incident is being
        investigated, fixed or waiting for approval.
      </p>
      {err && <ErrorNote>{err}</ErrorNote>}
      {confirming ? (
        <div className="sx-note crit">
          <label className="sx-label" htmlFor="remove-cluster-name">
            Type <b className="sx-mono" style={{ textTransform: "none", letterSpacing: 0 }}>{clusterName}</b> to confirm
          </label>
          <input
            id="remove-cluster-name"
            className="sx-input"
            style={{ maxWidth: 380 }}
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            autoComplete="off"
            spellCheck={false}
            disabled={busy}
          />
          <div className="sx-btnrow">
            <button className="sx-btn danger" onClick={remove} disabled={!matches || busy}>
              {busy ? "Removing" : "Remove cluster"}
            </button>
            <button className="sx-btn" onClick={cancel} disabled={busy}>Cancel</button>
          </div>
        </div>
      ) : (
        <div className="sx-btnrow" style={{ alignItems: "center" }}>
          <button className="sx-btn danger" onClick={() => setConfirming(true)} disabled={!isAdmin || clusterName === ""}>
            Remove cluster
          </button>
          {!isAdmin && <span className="sx-help" style={{ margin: 0 }}>Only admins can remove a cluster.</span>}
        </div>
      )}
    </section>
  )
}
