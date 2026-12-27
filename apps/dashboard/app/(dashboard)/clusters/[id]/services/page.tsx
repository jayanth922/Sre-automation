"use client"

import { useCallback, useEffect, useRef, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { useLiveStream } from "@/lib/useLiveStream"
import { ConsolePage } from "@/components/console/ConsolePage"
import { Spinner, Empty, ErrorNote, useFreshness } from "@/components/console/ui"
import { ServiceTable } from "@/components/console/ServiceTable"
import type { AlertRule } from "@/lib/chart"
import { type Incident, type ServiceHealth, type ServiceTrends, apiErrorDetail } from "@/lib/console"

export default function ServicesPage() {
  const { id } = useParams<{ id: string }>()
  const { received, connected } = useLiveStream(undefined, { channel: "incidents" })
  const [services, setServices] = useState<ServiceHealth[]>([])
  const [loading, setLoading] = useState(true)
  // The API names what is missing (no Prometheus URL, an incomplete metrics
  // profile); a generic "unreachable" sent people to the wrong fix.
  const [err, setErr] = useState<string | null>(null)
  const [updatedAt, setUpdatedAt] = useState<number>(Date.now())
  // Each service's last hour of failures from Prometheus; null when unreadable.
  const [trends, setTrends] = useState<Record<string, (number | null)[] | null>>({})
  // undefined while loading, null when the request failed.
  const [incidents, setIncidents] = useState<Incident[] | null | undefined>(undefined)
  // null when they could not be read: then nothing is said about coverage.
  const [rules, setRules] = useState<AlertRule[] | null>(null)
  const lastSeen = useRef(received)

  const load = useCallback(async () => {
    try {
      const { data } = await api.get<ServiceHealth[]>(`/clusters/${id}/services`)
      setServices(data)
      setErr(null)
      setUpdatedAt(Date.now())
    } catch (e) {
      setErr(apiErrorDetail(e, "Could not read per-service signals from this cluster's Prometheus."))
    } finally {
      setLoading(false)
    }
  }, [id])

  useEffect(() => {
    load()
    const t = setInterval(load, 12000)
    return () => clearInterval(t)
  }, [load])

  // Trends move a point a minute, so they load on their own slower beat.
  const names = services.map((s) => s.name).join("\n")
  useEffect(() => {
    if (!names) return
    let live = true
    const read = () => {
      api.get<Incident[]>(`/clusters/${id}/incidents`).then(
        ({ data }) => live && setIncidents(data),
        () => live && setIncidents(null),
      )
      api.get<AlertRule[]>(`/clusters/${id}/alert-rules`).then(
        ({ data }) => live && setRules(data),
        () => live && setRules(null),
      )
      for (const n of names.split("\n")) {
        api.get<ServiceTrends>(`/clusters/${id}/services/${encodeURIComponent(n)}/trends`).then(
          ({ data }) => live && setTrends((t) => ({ ...t, [n]: data.error_pct })),
          () => live && setTrends((t) => ({ ...t, [n]: null })),
        )
      }
    }
    read()
    const t = setInterval(read, 60000)
    return () => {
      live = false
      clearInterval(t)
    }
  }, [id, names])

  // An incident opening/resolving usually means a service just changed health —
  // refresh right away so the red service shows without waiting for the interval.
  useEffect(() => {
    if (received !== lastSeen.current) {
      lastSeen.current = received
      load()
    }
  }, [received, load])

  const freshness = useFreshness(updatedAt)

  return (
    <ConsolePage title="Services" live={connected} updated={freshness}>
      {loading ? (
        <Spinner />
      ) : err ? (
        <ErrorNote>
          {err}{" "}
          <Link href={`/clusters/${id}/settings`} style={{ color: "inherit" }}>Check this cluster’s connections</Link>
        </ErrorNote>
      ) : services.length === 0 ? (
        <Empty>
          Prometheus has no metrics with a service label. If your workloads name their metrics differently,{" "}
          <Link href={`/clusters/${id}/settings`} className="sx-link">map the names in Settings</Link>.
        </Empty>
      ) : (
        <>
          <p className="sx-lede">
            Every service Prometheus reports on. Select one for its history, the alerts that watch it and its incidents.
          </p>
          <ServiceTable services={services} clusterId={id} trends={trends} incidents={incidents} latest={incidents !== undefined} rules={rules} />
        </>
      )}
    </ConsolePage>
  )
}
