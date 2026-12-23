"use client"

import { useState } from "react"
import { ErrorNote } from "@/components/console/ui"
import { api, useAuth } from "@/lib/auth-context"
import { apiErrorDetail } from "@/lib/console"

/** Whether approved fixes are carried out on this cluster. Admin-only, and it acts immediately. */
export function LiveFixesControl({ clusterId, saved }: { clusterId: string; saved: boolean | undefined }) {
  const { user } = useAuth()
  const isAdmin = (user?.role ?? "member") === "admin"
  // What this page last set; until then, what the cluster has saved.
  const [changed, setChanged] = useState<boolean | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [confirming, setConfirming] = useState(false)
  const on = changed ?? saved

  const apply = async (next: boolean) => {
    setBusy(true)
    setErr(null)
    try {
      const { data } = await api.patch<{ live_fixes_enabled: boolean }>(`/clusters/${clusterId}`, { live_fixes_enabled: next })
      setChanged(data.live_fixes_enabled)
      setConfirming(false)
    } catch (e) {
      setErr(apiErrorDetail(e, "The setting could not be saved. It is unchanged."))
    } finally {
      setBusy(false)
    }
  }

  const action = on ? "Stop running fixes" : "Let the agent run fixes"

  return (
    <section>
      <div className="sx-secttl">
        <h2>Running fixes</h2>
        <span className={`sx-badge ${on ? "ok" : on === false ? "neutral" : "warn"}`}>
          {on ? "On" : on === false ? "Off" : "Unknown"}
        </span>
      </div>
      <p className="sx-lede">
        When this is on, the agent carries out a fix on this cluster once the fix is allowed or an admin approves it. When
        it is off, the agent still investigates and proposes fixes, but changes nothing.
      </p>
      {err && <ErrorNote>{err}</ErrorNote>}
      {confirming ? (
        <div className="sx-note warn">
          {on
            ? "Stop running fixes? The agent will only propose them."
            : "Let the agent run fixes? It can then change this cluster with the Kubernetes and GitHub tokens saved here."}
          <div className="sx-btnrow">
            <button className="sx-btn primary" onClick={() => apply(!on)} disabled={busy}>{busy ? "Working" : action}</button>
            <button className="sx-btn" onClick={() => setConfirming(false)} disabled={busy}>Cancel</button>
          </div>
        </div>
      ) : (
        <div className="sx-btnrow" style={{ alignItems: "center" }}>
          <button className="sx-btn" onClick={() => setConfirming(true)} disabled={!isAdmin || on === undefined}>{action}</button>
          {!isAdmin && <span className="sx-help" style={{ margin: 0 }}>Only admins can change this.</span>}
        </div>
      )}
    </section>
  )
}
