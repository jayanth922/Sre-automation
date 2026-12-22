"use client"

import { createContext, useCallback, useContext, useEffect, useState } from "react"
import { ErrorNote } from "@/components/console/ui"
import { api, useAuth } from "@/lib/auth-context"

/**
 * The emergency lock (break glass), as the console sees it.
 *
 * `locked === null` means "could not find out" and is deliberately not the same
 * value as `false`. The backend read fails open — `is_cluster_locked` returns
 * False when Redis is unavailable — so a console that collapsed the two would
 * report the break glass as off at exactly the moment nobody can say. The
 * endpoint sends `state_available` alongside so the two stay apart here.
 */
interface LockState {
  locked: boolean | null
  stateAvailable: boolean
  refresh: () => Promise<void>
}

const LockContext = createContext<LockState>({
  locked: null,
  stateAvailable: false,
  refresh: async () => {},
})

export function useClusterLock(): LockState {
  return useContext(LockContext)
}

export function LockProvider({
  clusterId,
  children,
}: {
  clusterId: string
  children: React.ReactNode
}) {
  const [locked, setLocked] = useState<boolean | null>(null)
  const [stateAvailable, setStateAvailable] = useState(false)

  const refresh = useCallback(async () => {
    try {
      const { data } = await api.get<{ locked: boolean; state_available?: boolean }>(
        `/clusters/${clusterId}/lock`,
      )
      // An older API that does not send the field is treated as available:
      // absent is not the same as explicitly false.
      const available = data.state_available !== false
      setStateAvailable(available)
      setLocked(available ? data.locked : null)
    } catch {
      setStateAvailable(false)
      setLocked(null)
    }
  }, [clusterId])

  useEffect(() => {
    // `refresh` is async: every setState in it runs after an await, so none is
    // the synchronous cascading render this rule guards against.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    refresh()
    // Nothing pushes the lock, and another admin — or a direct API call — can
    // set it, so asking on a timer is the only way the banner stays honest.
    const t = setInterval(refresh, 10000)
    return () => clearInterval(t)
  }, [refresh])

  return (
    <LockContext.Provider value={{ locked, stateAvailable, refresh }}>
      {children}
    </LockContext.Provider>
  )
}

/** Shown on every cluster page while the lock is engaged.
 *
 * Only `locked === true` renders. An unknown state is reported by the control
 * on the Safety tab, not shouted from a banner on every page. */
export function BreakGlassBanner() {
  const { locked } = useClusterLock()
  if (locked !== true) return null
  return (
    <div role="alert" className="sx-note crit" style={{ margin: "20px var(--gut) 0", maxWidth: "none" }}>
      <b>The emergency lock is on.</b> The agent still investigates and reports, but every fix on this cluster is
      refused until an admin turns the lock off in Settings, on the Safety tab.
    </div>
  )
}

/** The break-glass control itself. Admin-only, and it acts immediately. */
export function BreakGlassControl({ clusterId }: { clusterId: string }) {
  const { locked, stateAvailable, refresh } = useClusterLock()
  const { user } = useAuth()
  const isAdmin = (user?.role ?? "member") === "admin"
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  const [confirming, setConfirming] = useState(false)

  const apply = async (next: boolean) => {
    setBusy(true)
    setErr(null)
    try {
      await api.post(`/clusters/${clusterId}/lock`, { locked: next })
      await refresh()
      setConfirming(false)
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail
      // The lock is unchanged on any failure — the backend 500s rather than
      // half-applying — and saying so is the whole point of the message.
      setErr(detail ?? "The lock could not be reached. It is unchanged.")
    } finally {
      setBusy(false)
    }
  }

  const engaged = locked === true

  return (
    <section>
      <div className="sx-secttl">
        <h2>Emergency lock</h2>
        <span className={`sx-badge ${engaged ? "crit" : locked === false ? "neutral" : "warn"}`}>
          {engaged ? "On" : locked === false ? "Off" : "Unknown"}
        </span>
      </div>
      <p className="sx-lede">
        While the lock is on, every fix the agent proposes for this cluster is refused, whatever its severity and
        whoever approved it. The agent keeps investigating and reporting. It takes effect at once and is recorded in the
        audit trail.
      </p>

      {!stateAvailable && (
        <div className="sx-note warn">
          The console cannot reach the store that holds the lock, so it cannot say whether the lock is on. Fixes are
          refused either way, because the agent may not act on a lock nobody can read.
        </div>
      )}
      {err && <ErrorNote>{err}</ErrorNote>}

      {confirming ? (
        <div className="sx-note crit">
          {engaged
            ? "Turn the lock off? The agent can apply approved fixes again."
            : "Turn the lock on? Every fix on this cluster stops until an admin turns it off."}
          <div className="sx-btnrow">
            <button className={`sx-btn ${engaged ? "primary" : "danger"}`} onClick={() => apply(!engaged)} disabled={busy}>
              {busy ? "Working" : engaged ? "Turn the lock off" : "Turn the lock on"}
            </button>
            <button className="sx-btn" onClick={() => setConfirming(false)} disabled={busy}>Cancel</button>
          </div>
        </div>
      ) : (
        <div className="sx-btnrow" style={{ alignItems: "center" }}>
          <button
            className={`sx-btn ${engaged ? "" : "danger"}`}
            onClick={() => setConfirming(true)}
            disabled={!isAdmin || locked === null}
          >
            {engaged ? "Turn the lock off" : "Turn the lock on"}
          </button>
          {!isAdmin && <span className="sx-help" style={{ margin: 0 }}>Only admins can use the lock.</span>}
        </div>
      )}
    </section>
  )
}
