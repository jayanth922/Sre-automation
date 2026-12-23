import Link from "next/link"
import { type ServiceBudgets, budgetHistory, serviceBudgetView } from "@/lib/console"
import { Empty, Pager, usePaged } from "@/components/console/ui"

export function BudgetRow({ name, href, remaining, tone, left, why }: { name: string; href?: string; remaining: number | null; tone: string; left: string; why: string }) {
  const color = tone === "unknown" ? "var(--ink3)" : `var(--${tone})`
  return (
    <div className="row">
      <b>{href ? <Link href={href} className="sx-link">{name}</Link> : name}</b>
      <div className="sx-track"><span style={{ width: `${remaining ?? 0}%`, background: color }} /></div>
      <span className="p" style={{ color }}>{left}</span>
      <small>{why}</small>
    </div>
  )
}

/** Every service against the cluster's availability target, the one the agent uses. */
export function ServiceBudgetList({ budgets, clusterId }: { budgets: ServiceBudgets; clusterId: string }) {
  const paged = usePaged(budgets.services)
  if (budgets.target_percent === null) {
    return (
      <Empty>
        This cluster has no availability target, so there is no budget to measure and the agent sets severity without one.{" "}
        <Link href={`/clusters/${clusterId}/settings`} className="sx-link">Set a target</Link>
      </Empty>
    )
  }
  if (budgets.services.length === 0) return <Empty>Prometheus holds no requests for any service, so no budget can be measured.</Empty>
  const history = budgetHistory(budgets)
  return (
    <>
      <div className="sx-bud wide">
        {paged.rows.map((s) => {
          const { remaining, tone, left, why } = serviceBudgetView(s, budgets.target_percent ?? 100, budgets.window_days)
          return <BudgetRow key={s.name} name={s.name} href={`/clusters/${clusterId}/services/${encodeURIComponent(s.name)}`} {...{ remaining, tone, left, why }} />
        })}
      </div>
      <Pager {...paged} what="services" />
      <p className="sx-help" style={{ marginTop: 12 }}>
        The agent raises an incident&apos;s severity when a service fails faster than this target allows.
        {history && ` ${history}`}
      </p>
    </>
  )
}
