// A small markdown reader for text the agent writes and for runbooks. It covers
// what those contain (headings, lists, tables, code, bold, links) and returns
// data, so nothing here builds HTML from a string.

export type Inline =
  | { t: "text" | "strong" | "em" | "code"; text: string }
  | { t: "link"; text: string; href: string }

export type Block =
  | { t: "h"; level: number; text: string }
  | { t: "p"; text: string }
  | { t: "list"; ordered: boolean; items: { text: string; children: Block[] }[] }
  | { t: "pre"; text: string }
  | { t: "table"; head: string[]; rows: string[][] }
  | { t: "hr" }

const ITEM = /^(\s*)([-*•+]|\d+[.)])\s+(.*)$/
const HEAD = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/
const FENCE = /^\s*```/
const RULE = /^\s*([-*_])(\s*\1){2,}\s*$/

const cells = (l: string) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim())
const isTableRule = (l: string | undefined) => !!l && l.includes("-") && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(l)

export function parseMarkdown(src: string): Block[] {
  const lines = src.replace(/\r\n?/g, "\n").split("\n")
  const out: Block[] = []
  let para: string[] = []
  const flush = () => {
    if (para.length) out.push({ t: "p", text: para.join(" ") })
    para = []
  }
  let i = 0
  while (i < lines.length) {
    const line = lines[i]
    if (FENCE.test(line)) {
      flush()
      const body: string[] = []
      for (i++; i < lines.length && !FENCE.test(lines[i]); i++) body.push(lines[i])
      i++
      out.push({ t: "pre", text: body.join("\n") })
      continue
    }
    if (!line.trim()) {
      flush()
      i++
      continue
    }
    const h = HEAD.exec(line)
    if (h) {
      flush()
      out.push({ t: "h", level: h[1].length, text: h[2] })
      i++
      continue
    }
    if (RULE.test(line)) {
      flush()
      out.push({ t: "hr" })
      i++
      continue
    }
    if (line.includes("|") && isTableRule(lines[i + 1])) {
      flush()
      const head = cells(line)
      const rows: string[][] = []
      for (i += 2; i < lines.length && lines[i].includes("|") && lines[i].trim(); i++) rows.push(cells(lines[i]))
      out.push({ t: "table", head, rows })
      continue
    }
    const m = ITEM.exec(line)
    if (m) {
      flush()
      const indent = m[1].length
      const ordered = /\d/.test(m[2])
      const items: { text: string; body: string[] }[] = []
      while (i < lines.length) {
        const n = ITEM.exec(lines[i])
        if (n && n[1].length <= indent + 1) {
          if (/\d/.test(n[2]) !== ordered || n[1].length < indent) break
          items.push({ text: n[3], body: [] })
          i++
        } else if (!lines[i].trim()) {
          // A blank line ends the list unless the list plainly goes on.
          const next = lines[i + 1] ?? ""
          const nm = ITEM.exec(next)
          if (!(nm && (nm[1].length > indent + 1 || /\d/.test(nm[2]) === ordered)) && !/^\s{2,}\S/.test(next)) break
          items[items.length - 1].body.push("")
          i++
        } else if (n || /^\s{2,}\S/.test(lines[i])) {
          items[items.length - 1].body.push(lines[i])
          i++
        } else break
      }
      out.push({
        t: "list",
        ordered,
        items: items.map((it) => {
          const pad = Math.min(...it.body.filter((l) => l.trim()).map((l) => l.length - l.trimStart().length), 99)
          return { text: it.text, children: parseMarkdown(it.body.map((l) => l.slice(pad)).join("\n")) }
        }),
      })
      continue
    }
    para.push(line.trim())
    i++
  }
  flush()
  return out
}

const INLINE = /(`+)(.+?)\1|\*\*(.+?)\*\*|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)|(?<![\w*])\*(?!\s)([^*]+?)\*(?![\w*])/g

export function parseInline(text: string): Inline[] {
  const out: Inline[] = []
  let at = 0
  for (const m of text.matchAll(INLINE)) {
    if (m.index > at) out.push({ t: "text", text: text.slice(at, m.index) })
    if (m[2] !== undefined) out.push({ t: "code", text: m[2] })
    else if (m[3] !== undefined) out.push({ t: "strong", text: m[3] })
    else if (m[4] !== undefined) out.push({ t: "link", text: m[4], href: m[5] })
    else out.push({ t: "em", text: m[6] })
    at = m.index + m[0].length
  }
  if (at < text.length) out.push({ t: "text", text: text.slice(at) })
  return out
}

/** The text without its marks, for one-line previews. */
export function plainText(src: string): string {
  const inline = (s: string) => parseInline(s).map((x) => x.text).join("")
  const walk = (bs: Block[]): string[] =>
    bs.flatMap((b) =>
      b.t === "p" ? [inline(b.text)]
      : b.t === "list" ? b.items.flatMap((i) => [inline(i.text), ...walk(i.children)])
      : [])
  return walk(parseMarkdown(src)).join(" ").replace(/\s+/g, " ").trim()
}

/** Whole sentences from the start of `text`, up to about `max` characters. A
 *  first sentence longer than that is cut at a word, with an ellipsis. */
export function opening(text: string, max = 220): string {
  if (text.length <= max) return text
  const ends = [...text.matchAll(/[.!?](?=\s+[A-Z0-9“"(])/g)].map((m) => m.index + 1)
  const fit = ends.filter((e) => e <= max).pop()
  if (fit && fit > 30) return text.slice(0, fit)
  return `${text.slice(0, text.lastIndexOf(" ", max)).replace(/[\s,;:]+$/, "")}…`
}
