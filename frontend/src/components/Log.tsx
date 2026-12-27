import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { subscribe, invalidate } from '../api/live'
import { read } from '../api/client'
import type { Chunk } from '../api/types'
const capacity = 256 * 1024

// Append text nodes directly so React never has to reconcile the entire tail.
function append(view: HTMLElement, chunk: Chunk) {
  if (chunk.reset) view.replaceChildren()
  if (!chunk.log) return
  const tail = view.lastChild as Text | null
  // Bound node count even for a stream of individual characters.
  if (tail && tail.length + chunk.log.length <= 4096) tail.appendData(chunk.log)
  else view.append(document.createTextNode(chunk.log))
  let excess = 0
  for (const node of view.childNodes) excess += (node as Text).length
  excess -= capacity
  if (excess <= 0) return
  const height = view.scrollHeight
  const top = view.scrollTop
  while (excess > 0) {
    const node = view.firstChild as Text
    const size = node.length
    if (size <= excess) node.remove()
    else node.deleteData(0, excess)
    excess -= size
  }
  view.scrollTop = Math.max(0, top - (height - view.scrollHeight))
}
export function Log({ id, visible = true }: { id: number; visible?: boolean }) {
  const view = useRef<HTMLPreElement>(null)
  const follow = useRef(true)
  const [away, setAway] = useState(false)
  const [error, setError] = useState('')
  function jump() {
    const el = view.current!
    el.scrollTop = el.scrollHeight
    follow.current = true
    setAway(false)
  }
  useLayoutEffect(() => {
    if (visible && follow.current) jump()
  }, [visible])
  useEffect(() => {
    let cursor = ''
    const el = view.current!
    return subscribe(
      'job.log.changed jobs.changed',
      async (signal) => {
        try {
          let more = true
          while (more && !signal.aborted) {
            const chunk = await read<Chunk>(
              'jobs/' + id + '/logs/stream?cursor=' + encodeURIComponent(cursor),
              signal,
            )
            if (signal.aborted) return
            append(el, chunk)
            if (follow.current) jump()
            cursor = chunk.cursor
            more = chunk.more
          }
          setError('')
        } catch (e) {
          if (!signal.aborted) setError(String(e))
        }
      },
      id,
    )
  }, [id])
  return (
    <section className="card">
      <div className="between mb-3">
        <h2>Codex log</h2>
        <div>
          {away && (
            <button className="btn btn-outline-secondary" onClick={jump}>
              Jump to latest
            </button>
          )}
          <button className="btn btn-link" onClick={() => invalidate('job.log.changed')}>
            Refresh
          </button>
        </div>
      </div>
      {error && <p role="alert">{error}</p>}
      <pre
        className="log"
        tabIndex={0}
        ref={view}
        onScroll={(event) => {
          if (!visible) return
          const el = event.currentTarget
          follow.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 8
          setAway(!follow.current)
        }}
      />
    </section>
  )
}
