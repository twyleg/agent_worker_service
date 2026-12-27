import { useEffect, useState } from 'react'
import { read } from './client'
import { subscribe } from './live'
import type { ActivitySnapshot } from './types'

const capacity = 150
interface ActivityResource {
  data?: ActivitySnapshot
  error?: string
}

// The server sends current rows by revision, including updates to existing items.
// Keep a bounded live window; older pages are loaded explicitly by sequence.
export function useActivity(id: number, attempt?: number) {
  const identity = `${id}:${attempt || 'latest'}`
  const [resource, setResource] = useState<ActivityResource & { identity: string }>({ identity })
  useEffect(() => {
    let cursor = ''
    let snapshot: ActivitySnapshot | undefined
    return subscribe(
      'job.activity.changed jobs.changed',
      async (signal) => {
        try {
          let more = true
          while (more && !signal.aborted) {
            const params = new URLSearchParams({ cursor })
            if (attempt) params.set('attempt', String(attempt))
            const next = await read<ActivitySnapshot>(`jobs/${id}/activity?${params}`, signal)
            if (signal.aborted) return
            if (next.error) throw new Error(next.error)
            const reset = next.reset || !snapshot || next.attempt?.number !== snapshot.attempt?.number
            const entries = new Map(
              (reset ? [] : snapshot!.entries).map((entry) => [entry.sequence, entry]),
            )
            for (const entry of next.entries) entries.set(entry.sequence, entry)
            if (next.attempt?.status !== 'running') {
              for (const [sequence, entry] of entries) {
                if (entry.status === 'running')
                  entries.set(sequence, { ...entry, status: 'interrupted' })
              }
            }
            const ordered = [...entries.values()].sort((a, b) => a.sequence - b.sequence)
            snapshot = {
              ...next,
              entries: ordered.slice(-capacity),
              has_earlier: reset
                ? next.has_earlier
                : ordered.length > capacity || !!snapshot?.has_earlier,
            }
            cursor = next.cursor
            more = next.more
            setResource({ identity, data: snapshot })
          }
        } catch (error) {
          if (!signal.aborted) setResource({ identity, data: snapshot, error: String(error) })
        }
      },
      id,
    )
  }, [id, attempt, identity])
  return resource.identity === identity ? resource : { identity }
}
