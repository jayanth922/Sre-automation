"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import { useParams, useRouter } from "next/navigation"
import { SignOut } from "@/components/console/SignOut"
import { Rail } from "@/components/console/Rail"
import { ClusterContext } from "@/components/console/ClusterContext"
import { BreakGlassBanner, LockProvider } from "@/components/console/BreakGlass"
import { IncidentToasts } from "@/components/console/IncidentToasts"
import { useLiveStream } from "@/lib/useLiveStream"
import { api } from "@/lib/auth-context"
import type { Cluster, Incident } from "@/lib/console"

export default function ClusterLayout({ children }: { children: React.ReactNode }) {
  const { id } = useParams<{ id: string }>()
  const router = useRouter()
  // Live incident feed so the rail's open-incident badge updates the instant one
  // opens or resolves, not on the next 15s poll.
  const { received } = useLiveStream(undefined, { channel: "incidents" })
  const [cluster, setCluster] = useState<Cluster | null>(null)
  // The rail's live copy. `cluster` stays as first loaded, because the settings
  // form refills itself whenever it changes and would lose unsaved edits.
  const [live, setLive] = useState<Cluster | null>(null)
  const [unreachable, setUnreachable] = useState(false)
  const [openIncidents, setOpenIncidents] = useState(0)
  const [awaitingApproval, setAwaitingApproval] = useState(0)
  const [approvalDegraded, setApprovalDegraded] = useState(false)
  const [state, setState] = useState<"loading" | "ready" | "missing" | "error">("loading")
  const lastSeen = useRef(received)

  useEffect(() => {
    let alive = true
    const load = async () => {
      try {
        const { data } = await api.get<Cluster[]>("/clusters")
        const found = data.find((c) => c.id === id)
        if (!alive) return
        if (!found) {
          setState("missing")
          return
        }
        setCluster(found)
        setState("ready")
      } catch {
        if (alive) setState("error")
      }
    }
    load()
    return () => {
      alive = false
    }
  }, [id])

  const refreshStatus = useCallback(async () => {
    try {
      const { data } = await api.get<Cluster[]>("/clusters")
      const found = data.find((c) => c.id === id)
      if (found) setLive(found)
      setUnreachable(false)
    } catch {
      setUnreachable(true)
    }
  }, [id])

  const refreshCount = useCallback(async () => {
    try {
      const { data } = await api.get<Incident[]>(`/clusters/${id}/incidents`)
      setOpenIncidents(data.filter((i) => i.status !== "resolved").length)
    } catch {
      /* ignore */
    }
  }, [id])

  const refreshApproval = useCallback(async () => {
    try {
      const { data } = await api.get<{ count: number; degraded?: boolean }>(`/clusters/${id}/incidents/awaiting-approval`)
      setAwaitingApproval(data.count ?? 0)
      // An incident the server could not read is not an incident it knows is
      // unpaused. Carry that doubt to the rail rather than rendering a partial
      // count as though it were the whole answer.
      setApprovalDegraded(Boolean(data.degraded))
    } catch {
      setApprovalDegraded(true)
    }
  }, [id])

  useEffect(() => {
    if (state !== "ready") return
    const refresh = () => {
      void refreshCount()
      void refreshApproval()
    }
    const initial = setTimeout(refresh, 0)
    const t = setInterval(refreshCount, 15000)
    // Approval state has no push event, so poll it a bit more eagerly.
    const t2 = setInterval(refreshApproval, 10000)
    const t3 = setInterval(refreshStatus, 10000)
    return () => {
      clearTimeout(initial)
      clearInterval(t)
      clearInterval(t2)
      clearInterval(t3)
    }
  }, [state, refreshCount, refreshApproval, refreshStatus])

  // Update badges immediately on any incident lifecycle event.
  useEffect(() => {
    if (state !== "ready") return
    if (received !== lastSeen.current) {
      lastSeen.current = received
      const refresh = setTimeout(() => {
        void refreshCount()
        void refreshApproval()
      }, 0)
      return () => clearTimeout(refresh)
    }
  }, [received, state, refreshCount, refreshApproval])

  useEffect(() => {
    if (state === "missing") router.replace("/")
  }, [state, router])

  if (state === "loading") {
    return (
      <div className="sx-app">
        <div />
        <div className="sx-main">
          <div className="sx-spinner" />
        </div>
      </div>
    )
  }

  if (state === "missing" || !cluster) {
    if (state === "error") {
      return (
        <div className="sx-app">
          <div />
          <main className="sx-main">
            <div className="sx-empty err" role="alert">
              Could not load this cluster. Check the API connection and try again.
            </div>
            <div className="sx-btnrow">
              <button className="sx-btn primary" onClick={() => window.location.reload()}>
                Retry
              </button>
              <SignOut className="sx-btn">Sign out</SignOut>
            </div>
          </main>
        </div>
      )
    }
    return null
  }

  return (
    <ClusterContext.Provider value={cluster}>
      <LockProvider clusterId={id}>
        <div className="sx-app">
          <Rail cluster={live?.id === cluster.id ? live : cluster} unreachable={unreachable} openIncidents={openIncidents} awaitingApproval={awaitingApproval} approvalDegraded={approvalDegraded} />
          <main className="sx-main sx-scroll">
            {/* Every page, not just Settings: an operator watching the agent's
                fixes get refused needs to find out why where they already are. */}
            <BreakGlassBanner />
            {children}
          </main>
          <IncidentToasts />
        </div>
      </LockProvider>
    </ClusterContext.Provider>
  )
}
