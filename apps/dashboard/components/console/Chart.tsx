"use client"

import { useId, useState } from "react"
import { round, trendLines } from "@/lib/console"
import { type Span, niceTop, timeTicks } from "@/lib/chart"

export interface ChartProps {
  label: string
  unit?: string
  dp: number
  series: (number | null)[]
  start: number
  step: number
  height?: number
  /** The least the scale may cover, so small readings do not fill the plot. */
  floor?: number
  /** A level worth marking; the line changes colour above it. */
  limit?: { at: number; label: string }
  /** When incidents were open, shaded behind the line. */
  spans?: Span[]
  /** The reading right now, shown large. */
  now?: { value: number | null; tone?: "alert" | "warn" }
  /** Point several charts at the same moment by sharing this. */
  at?: number | null
  onAt?: (i: number | null) => void
}

const W = 600

/** One measure over time, from zero. Point at it, or use the arrow keys, to read a moment. */
export function Chart({ label, unit = "", dp, series, start, step, height = 110, floor = 0, limit, spans = [], now, at, onAt }: ChartProps) {
  const [own, setOwn] = useState<number | null>(null)
  const clip = useId()
  const point = at === undefined ? own : at
  const move = onAt ?? setOwn

  const last = Math.max(1, series.length - 1)
  const end = start + last * step
  const readings = series.filter((v): v is number => v !== null)
  const top = niceTop(readings.length ? Math.max(...readings) : null, floor)
  const { lines, peak: drawn } = trendLines(series, W, height, top)
  // The live reading can be newer than the last point, and higher.
  const peak = drawn === null ? null : Math.max(drawn, now?.value ?? 0)
  const y = (v: number) => height - 1 - (v / top) * (height - 2)
  const x = (t: number) => ((t - start) / (end - start)) * W
  const show = (v: number | null) => (v === null ? "no reading" : `${round(v, dp)}${unit}`)

  const long = end - start > 86_400
  const clock = (t: number) =>
    new Date(t * 1000).toLocaleString([], { ...(long ? { weekday: "short" as const } : {}), hour: "2-digit", minute: "2-digit" })
  const moment = point === null ? null : start + point * step
  const within = moment !== null && spans.some((s) => moment >= s.from - step && moment <= s.to + step)
  const readout =
    moment !== null && point !== null
      ? `${clock(moment)}: ${show(series[point] ?? null)}${within ? ", incident open" : ""}`
      : peak === null ? "No readings" : peak === 0 ? "none" : `peak ${show(peak)}`
  const crossed = limit !== undefined && drawn !== null && drawn >= limit.at

  return (
    <figure className="sx-chart">
      <figcaption>
        <span className="k">{label}</span>
        <span className="r">{readout}</span>
      </figcaption>
      {now && <div className={`now ${now.tone ?? ""}`}>{now.value === null ? "No reading" : show(now.value)}</div>}
      <div className="plot" style={{ height }}>
        <span className="y" style={{ top: 0 }}>{top.toLocaleString()}{unit}</span>
        <span className="y" style={{ bottom: 0 }}>0</span>
        <svg
          role="img"
          tabIndex={0}
          aria-label={`${label}: ${peak === null ? "no readings" : `${show(series.findLast((v) => v !== null) ?? null)} at the end, ${show(peak)} at its peak`}. ${moment === null ? "Use the arrow keys to read each moment." : readout}`}
          viewBox={`0 0 ${W} ${height}`}
          preserveAspectRatio="none"
          onPointerMove={(e) => {
            const box = e.currentTarget.getBoundingClientRect()
            move(Math.min(last, Math.max(0, Math.round(((e.clientX - box.left) / box.width) * last))))
          }}
          onPointerLeave={() => move(null)}
          onBlur={() => move(null)}
          onKeyDown={(e) => {
            const by = e.key === "ArrowLeft" ? -1 : e.key === "ArrowRight" ? 1 : 0
            if (!by) return
            e.preventDefault()
            move(Math.min(last, Math.max(0, (point ?? (by > 0 ? -1 : last + 1)) + by)))
          }}
        >
          <rect width={W} height={height} fill="transparent" />
          {spans.map((s) => (
            <rect key={s.id} className="span" x={x(s.from)} width={Math.max(3, x(s.to) - x(s.from))} y="0" height={height} />
          ))}
          <line className="grid" x1="0" x2={W} y1={y(top / 2)} y2={y(top / 2)} />
          {lines.map((points, i) => {
            const p = points.split(" ")
            return <polygon key={i} className="area" points={`${p[0].split(",")[0]},${height} ${points} ${p[p.length - 1].split(",")[0]},${height}`} />
          })}
          {limit && limit.at <= top && <line className="limit" x1="0" x2={W} y1={y(limit.at)} y2={y(limit.at)} />}
          {lines.map((points, i) => <polyline key={i} className="line" points={points} />)}
          {crossed && (
            <>
              <clipPath id={clip}><rect width={W} height={y(limit.at)} /></clipPath>
              <g clipPath={`url(#${clip})`}>{lines.map((points, i) => <polyline key={i} className="line over" points={points} />)}</g>
            </>
          )}
          {point !== null && <line className="cross" x1={(point / last) * W} x2={(point / last) * W} y1="0" y2={height} />}
        </svg>
        {limit && limit.at <= top && <span className={`lim${limit.at < top / 2 ? " low" : ""}`} style={{ top: y(limit.at) }}>{limit.label}</span>}
        {point !== null && series[point] != null && (
          <i className="dot" style={{ left: `calc(var(--yl) + (100% - var(--yl)) * ${point / last})`, top: y(series[point]) }} />
        )}
      </div>
      <div className="x" aria-hidden>
        {timeTicks(start, end)
          .map((t) => ({ t, p: x(t) / W }))
          .filter(({ p }) => p > 0.04 && p < 0.96)
          .map(({ t, p }) => <span key={t} style={{ left: `${p * 100}%` }}>{clock(t)}</span>)}
      </div>
    </figure>
  )
}

/** A length beside a number, for comparing rows of a table. */
export function Bar({ value, max }: { value: number; max: number }) {
  return <span className="sx-hbar" aria-hidden><i style={{ width: `${max > 0 ? Math.max(0, Math.min(100, (value / max) * 100)) : 0}%` }} /></span>
}
