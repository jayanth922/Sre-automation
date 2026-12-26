"use client"

import { useCallback, useEffect, useState } from "react"
import Link from "next/link"
import { useParams, useRouter } from "next/navigation"
import { api } from "@/lib/auth-context"
import { ConsolePage } from "@/components/console/ConsolePage"
import { Spinner, Empty, ErrorNote, Pager, usePaged } from "@/components/console/ui"
import { cap, problemName, type Runbook } from "@/lib/console"

export default function RunbooksPage() {
  const { id } = useParams<{ id: string }>()
  const router = useRouter()
  const [runbooks, setRunbooks] = useState<Runbook[]>([])
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState(false)
  const [q, setQ] = useState("")

  const load = useCallback(async () => {
    try {
      const { data } = await api.get<Runbook[]>(`/clusters/${id}/runbooks`)
      setRunbooks(data)
      setErr(false)
    } catch {
      setErr(true)
    } finally {
      setLoading(false)
    }
  }, [id])

  useEffect(() => {
    load()
  }, [load])

  const shown = runbooks.filter((r) => `${r.title} ${r.service} ${r.incident_type} ${problemName(r.incident_type)} ${r.alert_name ?? ""} ${r.id}`.toLowerCase().includes(q.toLowerCase()))
    .sort((a, b) => a.title.localeCompare(b.title))
  const paged = usePaged(shown, q)

  return (
    <ConsolePage title="Runbooks">
      {loading ? (
        <Spinner />
      ) : err ? (
        <ErrorNote>Runbooks could not be loaded. The API may be unreachable; reload the page to try again.</ErrorNote>
      ) : runbooks.length === 0 ? (
        <Empty>
          There are no runbooks, and the agent only applies fixes a runbook prescribes, so every incident goes to a
          person. <Link href={`/clusters/${id}/settings`} className="sx-link">Connect a Notion runbook database</Link>, or add pages to the one you have.
        </Empty>
      ) : (
        <>
          <p className="sx-lede">
            The agent only applies fixes that one of these {runbooks.length} runbooks prescribes. They are read from Notion, so edit them there.
          </p>
          <input className="sx-input" style={{ maxWidth: 380, marginTop: 18 }} aria-label="Search runbooks" placeholder="Search by title, service, problem or alert" value={q} onChange={(e) => setQ(e.target.value)} />
          {shown.length === 0 ? (
            <Empty>
              No runbook matches “{q}”. <button className="sx-link" onClick={() => setQ("")}>Clear the search</button>
            </Empty>
          ) : (
            <>
            <div className="sx-tblwrap">
              <table className="sx-tbl">
                <thead>
                  <tr>
                    <th className="l">Runbook</th>
                    <th className="l">Service</th>
                    <th className="l">Problem it covers</th>
                    <th className="l">Severity</th>
                  </tr>
                </thead>
                <tbody>
                  {paged.rows.map((r) => {
                    const href = `/clusters/${id}/runbooks/${encodeURIComponent(r.id)}`
                    return (
                      <tr key={r.id} className="click" onClick={() => router.push(href)}>
                        <td className="l sx-svcn"><Link href={href} onClick={(e) => e.stopPropagation()}>{r.title}</Link></td>
                        <td className="l">{r.service}</td>
                        <td className="l">{problemName(r.incident_type)}</td>
                        <td className="l">{cap(r.severity)}</td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            </div>
            <Pager {...paged} what="runbooks" />
            </>
          )}
        </>
      )}
    </ConsolePage>
  )
}
