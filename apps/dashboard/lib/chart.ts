// Scales and marks for the charts. A chart always starts at zero and never
// stretches a small reading to look like a large one.

/** The top of a scale: a round number no lower than `floor`, so 0.07% failing
 *  stays near the baseline of a chart whose first alarming level is 1%. */
export function niceTop(peak: number | null, floor: number): number {
  const want = Math.max(peak ?? 0, floor)
  if (want <= 0) return 1
  const unit = 10 ** Math.floor(Math.log10(want))
  const step = [1, 2, 2.5, 5, 10].find((m) => m * unit >= want * (1 - 1e-9)) ?? 10
  return Number((step * unit).toPrecision(3))
}

/** Three to six round local clock times across a window, in Unix seconds. */
export function timeTicks(start: number, end: number): number[] {
  const every = [600, 900, 1800, 3600, 7200, 14400, 21600, 43200, 86400].find((s) => (end - start) / s <= 6) ?? 86400
  // Count from local midnight, so ticks fall on 06:00 and not on 06:00 UTC.
  const shift = new Date(start * 1000).getTimezoneOffset() * 60
  const out: number[] = []
  for (let t = Math.ceil((start - shift) / every) * every + shift; t <= end; t += every) out.push(t)
  return out
}

export interface Span { id: string; from: number; to: number }

/** When each incident was open, cut to the window. Unix seconds. */
export function openSpans(incidents: { id: string; created_at: string; resolved_at: string | null }[], start: number, end: number): Span[] {
  return incidents
    .map((i) => ({
      id: i.id,
      from: Date.parse(i.created_at) / 1000,
      to: i.resolved_at ? Date.parse(i.resolved_at) / 1000 : end,
    }))
    .filter((s) => s.to >= start && s.from <= end)
    .map((s) => ({ ...s, from: Math.max(start, s.from), to: Math.min(end, s.to) }))
}

const DAY = 86_400_000

/** Incidents opened on each of the last `days` UTC days, oldest first. */
export function daily(opened: string[], days: number, now: number): { day: number; count: number }[] {
  const today = Math.floor(now / DAY)
  const out = Array.from({ length: days }, (_, i) => ({ day: (today - days + 1 + i) * DAY, count: 0 }))
  for (const iso of opened) {
    const i = Math.floor(Date.parse(iso) / DAY) - (today - days + 1)
    if (out[i]) out[i].count += 1
  }
  return out
}

export interface AlertRule {
  name: string
  /** The one service it is about; null when it may cover any. */
  service: string | null
  severity: string | null
  state: string | null
  for_seconds: number
  query: string
}

/** The alerts that name a service, and the general ones that may also cover it. */
export function watching(rules: AlertRule[], service: string): { own: AlertRule[]; general: AlertRule[] } {
  return {
    own: rules.filter((r) => r.service?.toLowerCase() === service.toLowerCase()),
    general: rules.filter((r) => r.service === null),
  }
}
