export const PAGE_SIZE = 10

/** One page of a list. A page past the end, as after a filter, is the last one. */
export function pageOf<T>(rows: T[], page: number, size = PAGE_SIZE) {
  const pages = Math.max(1, Math.ceil(rows.length / size))
  const at = Math.min(Math.max(1, page), pages)
  const from = (at - 1) * size
  const shown = rows.slice(from, from + size)
  return { rows: shown, page: at, pages, first: shown.length ? from + 1 : 0, last: from + shown.length, total: rows.length }
}

/** The page numbers to offer: the ends and those around the current one. A 0 is a gap. */
export function pageNumbers(page: number, pages: number): number[] {
  const keep = [...new Set([1, page - 1, page, page + 1, pages])].filter((n) => n >= 1 && n <= pages).sort((a, b) => a - b)
  return keep.flatMap((n, i) => {
    const hole = i > 0 ? n - keep[i - 1] : 1
    return hole === 1 ? [n] : hole === 2 ? [n - 1, n] : [0, n]
  })
}
