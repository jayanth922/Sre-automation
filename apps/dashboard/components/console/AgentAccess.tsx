"use client"

import { useState } from "react"
import { ErrorNote, SectionTitle } from "@/components/console/ui"
import { api } from "@/lib/auth-context"
import { apiErrorDetail } from "@/lib/console"

interface Access {
  token: string
  endpoint_path: string
  card_path: string
}

/** How another AI agent connects to this cluster's Sentinel over the A2A protocol. */
export function AgentAccess({ clusterId, isAdmin }: { clusterId: string; isAdmin: boolean }) {
  const [access, setAccess] = useState<Access | null>(null)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)

  const show = async () => {
    setBusy(true)
    setErr(null)
    try {
      setAccess((await api.get<Access>(`/clusters/${clusterId}/agent-access`)).data)
    } catch (e) {
      setErr(apiErrorDetail(e, "Could not load the connection details."))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div>
      <SectionTitle title="Other AI agents" />
      <p className="sx-lede">
        Another agent can ask Sentinel to investigate a problem on this cluster, using the open A2A protocol. It sees only
        the incidents it asked about, and it can never approve a fix. Each request it opens costs a normal investigation, up
        to 10 an hour.
      </p>
      {err && <ErrorNote>{err}</ErrorNote>}
      {access ? (
        <>
          <dl className="sx-roles sx-can">
            <div>
              <dt>Agent card</dt>
              <dd className="sx-mono" style={{ overflowWrap: "anywhere" }}>{window.location.origin}{access.card_path}</dd>
            </div>
            <div>
              <dt>Access token</dt>
              <dd className="sx-mono" style={{ overflowWrap: "anywhere" }}>{access.token}</dd>
            </div>
          </dl>
          <p className="sx-help">
            Give the other agent both values; it sends the token as a bearer token. Anyone holding the token can start
            investigations here.
          </p>
          <button type="button" className="sx-btn" onClick={() => setAccess(null)}>Hide</button>
        </>
      ) : (
        <div className="sx-btnrow" style={{ alignItems: "center" }}>
          <button type="button" className="sx-btn" onClick={show} disabled={!isAdmin || busy}>
            {busy ? "Loading" : "Show connection details"}
          </button>
          {!isAdmin && <span className="sx-help" style={{ margin: 0 }}>Only admins can see these.</span>}
        </div>
      )}
    </div>
  )
}
