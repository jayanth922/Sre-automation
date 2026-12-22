"use client"

import { useState, type CSSProperties, type ReactNode } from "react"
import { useAuth } from "@/lib/auth-context"

/** Signs out, or says why the server did not. */
export function SignOut({ className, style, children }: { className?: string; style?: CSSProperties; children: ReactNode }) {
  const { logout } = useAuth()
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState<string | null>(null)
  return (
    <>
      <button
        type="button"
        className={className}
        style={style}
        disabled={busy}
        onClick={async () => {
          setBusy(true)
          setErr(null)
          setErr(await logout())
          setBusy(false)
        }}
      >
        {children}
      </button>
      {err && (
        <div role="alert" style={{ fontSize: 11, lineHeight: 1.5, color: "var(--crit)", marginTop: 6 }}>
          {err}
        </div>
      )}
    </>
  )
}
