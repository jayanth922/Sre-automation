"use client"

import { useCallback, useEffect, useState } from "react"
import Link from "next/link"
import { useParams } from "next/navigation"
import { api } from "@/lib/auth-context"
import { ConsolePage } from "@/components/console/ConsolePage"
import { Spinner, Empty, ErrorNote } from "@/components/console/ui"
import { Markdown } from "@/components/console/Markdown"
import { cap, type RunbookDetail } from "@/lib/console"

export default function RunbookDetailPage() {
  const { id, rid } = useParams<{ id: string; rid: string }>()
  const [rb, setRb] = useState<RunbookDetail | null>(null)
  const [loading, setLoading] = useState(true)
  const [notFound, setNotFound] = useState(false)
  const [err, setErr] = useState(false)

  const load = useCallback(async () => {
    try {
      const { data } = await api.get<RunbookDetail>(`/clusters/${id}/runbooks/${encodeURIComponent(rid)}`)
      setRb(data)
      setNotFound(false)
      setErr(false)
    } catch (e) {
      const ax = e as { response?: { status?: number } }
      if (ax.response?.status === 404) setNotFound(true)
      else setErr(true)
    } finally {
      setLoading(false)
    }
  }, [id, rid])

  useEffect(() => {
    load()
  }, [load])

  return (
    <ConsolePage
      crumb={<Link href={`/clusters/${id}/runbooks`}>Runbooks</Link>}
      title={rb?.title ?? (loading ? "Runbook" : rid)}
    >
      {loading ? (
        <Spinner />
      ) : err ? (
        <ErrorNote>This runbook could not be loaded. The API may be unreachable; reload the page to try again.</ErrorNote>
      ) : notFound || !rb ? (
        <Empty>
          Notion has no runbook with the id “{rid}”. It may have been renamed or removed.{" "}
          <Link href={`/clusters/${id}/runbooks`} className="sx-link">See all runbooks</Link>
        </Empty>
      ) : (
        <div className="sx-console" style={{ marginTop: 24 }}>
          <article className="sx-card">
            <Markdown text={rb.content} />
          </article>
          <aside className="sx-side">
            <div className="sx-kv"><span className="k">Service</span><span className="v">{rb.service}</span></div>
            <div className="sx-kv"><span className="k">Problem it covers</span><span className="v">{cap(rb.incident_type.replace(/_/g, " "))}</span></div>
            <div className="sx-kv"><span className="k">Severity</span><span className="v">{rb.severity}</span></div>
            {rb.path && rb.path.startsWith("http") && (
              <div className="sx-btnrow">
                <a href={rb.path} target="_blank" rel="noreferrer" className="sx-btn">Edit in Notion</a>
              </div>
            )}
          </aside>
        </div>
      )}
    </ConsolePage>
  )
}
