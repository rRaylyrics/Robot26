/** Poll the XR host for the selected session's independently finalized recordings. */

import { useEffect, useState } from 'react'
import type { SessionId } from '@deepseek-ai/dsh-session/types'

/** Recording coordinates in epoch milliseconds, aligned with Brain record timestamps. */
export interface SessionRecording {
  id: string
  taskId: string
  start: number
  end: number
  status: 'recording' | 'finalizing' | 'ready' | 'error'
  mode: 'collection' | 'log' | null
  replayUrl: string | null
}

const POLL_MS = 4_000

function readRecordings(value: unknown): readonly SessionRecording[] {
  if (typeof value !== 'object' || value === null || !('recordings' in value)
    || !Array.isArray(value.recordings)) return []
  const asOf = 'as_of_unix_ms' in value ? value.as_of_unix_ms : null
  const embedded = new URL(document.baseURI)
  let replay: URL | null = null
  try {
    const base = /\/xxrh\/$/.test(embedded.pathname)
      ? new URL('../', embedded)
      : 'replay_base' in value && typeof value.replay_base === 'string'
        ? new URL(value.replay_base)
        : null
    if (base?.protocol === 'http:' || base?.protocol === 'https:') replay = base
  } catch (_error) {
    // A malformed replay address leaves the recording visible without a link.
  }
  return value.recordings.flatMap((row: unknown): SessionRecording[] => {
    if (typeof row !== 'object' || row === null
      || !('task_id' in row) || typeof row.task_id !== 'string'
      || !('record_request_id' in row) || typeof row.record_request_id !== 'string'
      || !('started_at_unix_ms' in row) || typeof row.started_at_unix_ms !== 'number'
      || !Number.isFinite(row.started_at_unix_ms) || !('status' in row)) return []
    const { status, started_at_unix_ms: start } = row
    if (status !== 'recording' && status !== 'finalizing' && status !== 'ready' && status !== 'error') return []
    const end = 'ended_at_unix_ms' in row && typeof row.ended_at_unix_ms === 'number'
      ? row.ended_at_unix_ms : status === 'recording' ? asOf : start
    if (typeof end !== 'number' || !Number.isFinite(end)) return []
    const mode = 'mode' in row && (row.mode === 'collection' || row.mode === 'log') ? row.mode : null
    return [{
      id: row.record_request_id,
      taskId: row.task_id,
      start,
      end: Math.max(start, end),
      status,
      mode,
      replayUrl: replay === null ? null : new URL(`#/replay/${encodeURIComponent(row.task_id)}`, replay).href,
    }]
  })
}

/**
 * Read recording spans until the selected session changes or the view unmounts.
 * @param sessionId - Session whose recording links are visible in the trajectory.
 * @returns Recording spans, or null until the XR host endpoint is available.
 */
export function useSessionRecordings(sessionId: SessionId | undefined): readonly SessionRecording[] | null {
  const [snapshot, setSnapshot] = useState<{
    sessionId: SessionId
    recordings: readonly SessionRecording[]
  } | null>(null)
  useEffect(() => {
    if (sessionId === undefined) return
    const controller = new AbortController()
    const url = new URL('api/xrAgent/recordings', document.baseURI)
    url.searchParams.set('sessionId', sessionId)
    let timer: ReturnType<typeof setTimeout> | undefined
    let available = true
    const refresh = async () => {
      try {
        const response = await fetch(url, {
          cache: 'no-store',
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(10_000)]),
        })
        if (response.status === 404) available = false
        if (response.ok && response.headers.get('content-type')?.includes('application/json')) {
          const recordings = readRecordings(await response.json())
          if (!controller.signal.aborted) setSnapshot({ sessionId, recordings })
        }
      } catch (_error) {
        // Keep the last source timestamps through a transient polling failure.
      } finally {
        if (available && !controller.signal.aborted) timer = setTimeout(() => { void refresh() }, POLL_MS)
      }
    }
    void refresh()
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [sessionId])
  return snapshot !== null && snapshot.sessionId === sessionId ? snapshot.recordings : null
}
