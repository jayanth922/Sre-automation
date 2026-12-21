"use client"

import { useState } from "react"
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
    <div style={{ maxWidth: 620, marginTop: 32, paddingTop: 20, borderTop: "1px solid var(--rule2)" }}>
      <div style={{ display: "flex", alignItems: "center", gap: 10, marginBottom: 10 }}>
        <span className="sx-badge crit">DANGER</span>
        <b style={{ fontSize: 13 }}>Remove this cluster</b>
      </div>

      <p style={{ fontSize: 12, color: "var(--ink2)", lineHeight: 1.7, margin: "0 0 12px" }}>
        Deletes the cluster from Sentinel with everything recorded under it: its incidents,
        investigation jobs, SLOs, audit history and saved settings and credentials. Nothing in the
        cluster itself is touched. This cannot be undone. It is refused while an incident is being
        investigated, awaiting approval or remediated.
      </p>

      {err && (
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
          {err}
        </div>
      )}

      {confirming ? (
        <div style={{ display: "flex", flexDirection: "column", gap: 8 }}>
          <label className="sx-label" htmlFor="remove-cluster-name">
            {/* The label style uppercases; the name must show exactly as it has to be typed. */}
            Type <b className="sx-mono" style={{ textTransform: "none", letterSpacing: 0 }}>{clusterName}</b> to confirm
          </label>
          <input
            id="remove-cluster-name"
            className="sx-input sx-mono"
            value={typed}
            onChange={(e) => setTyped(e.target.value)}
            autoComplete="off"
            spellCheck={false}
            disabled={busy}
          />
          <div style={{ display: "flex", gap: 10 }}>
            <button
              className="sx-btn primary"
              style={{ flex: "none", padding: "6px 14px" }}
              onClick={remove}
              disabled={!matches || busy}
            >
              {busy ? "Removing…" : "Remove cluster"}
            </button>
            <button className="sx-btn" style={{ flex: "none", padding: "6px 14px" }} onClick={cancel} disabled={busy}>
              Cancel
            </button>
          </div>
        </div>
      ) : (
        <div style={{ display: "flex", alignItems: "center", gap: 12 }}>
          <button
            className="sx-btn"
            style={{ flex: "none", padding: "6px 14px" }}
            onClick={() => setConfirming(true)}
            disabled={!isAdmin || clusterName === ""}
          >
            Remove cluster…
          </button>
          {!isAdmin && <span className="sx-dry">Only admins can remove a cluster.</span>}
        </div>
      )}
    </div>
  )
}
