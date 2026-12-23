import { Fragment } from "react"
import { type Block, parseInline, parseMarkdown } from "@/lib/markdown"

export function InlineMarkdown({ text }: { text: string }) {
  return <Inline text={text} />
}

function Inline({ text }: { text: string }) {
  return (
    <>
      {parseInline(text).map((x, i) => {
        if (x.t === "strong") return <strong key={i}><Inline text={x.text} /></strong>
        if (x.t === "em") return <em key={i}>{x.text}</em>
        if (x.t === "code") return <code key={i}>{x.text}</code>
        if (x.t === "link") return <a key={i} href={x.href} target="_blank" rel="noreferrer">{x.text}</a>
        return <Fragment key={i}>{x.text}</Fragment>
      })}
    </>
  )
}

function Blocks({ blocks }: { blocks: Block[] }) {
  return (
    <>
      {blocks.map((b, i) => {
        if (b.t === "h") return b.level <= 2 ? <h3 key={i}><Inline text={b.text} /></h3> : <h4 key={i}><Inline text={b.text} /></h4>
        if (b.t === "pre") return <pre key={i}>{b.text}</pre>
        if (b.t === "hr") return <hr key={i} />
        if (b.t === "p") return <p key={i}><Inline text={b.text} /></p>
        if (b.t === "table") {
          return (
            <div className="sx-tblwrap" key={i} style={{ marginBottom: 14 }}>
              <table className="sx-tbl">
                <thead><tr>{b.head.map((c, j) => <th className="l" key={j}><Inline text={c} /></th>)}</tr></thead>
                <tbody>{b.rows.map((r, j) => <tr key={j}>{r.map((c, k) => <td className="l" key={k}><Inline text={c} /></td>)}</tr>)}</tbody>
              </table>
            </div>
          )
        }
        const List = b.ordered ? "ol" : "ul"
        return (
          <List key={i}>
            {b.items.map((it, j) => (
              <li key={j}>
                <Inline text={it.text} />
                {it.children.length > 0 && <Blocks blocks={it.children} />}
              </li>
            ))}
          </List>
        )
      })}
    </>
  )
}

/** Markdown the agent wrote, or a runbook, as a readable document. */
export function Markdown({ text }: { text: string }) {
  return <div className="sx-doc"><Blocks blocks={parseMarkdown(text)} /></div>
}
