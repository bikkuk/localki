import { useCallback, useState } from 'react'
import { API } from '../lib/api'
import { nextSeq } from './seq'

export type HarnessFact = {
  id: string
  value: number
  display: string
  badge: 'VERIFIZIERT' | 'UNGEPRUEFT' | 'ERKANNT'
  source: {
    tool: string; file: string; sheet: string; calc: string
    cells: string[]; sql: string; route: string
    // OCR provenance (5.3): where on the page an ERKANNT figure was read.
    page: number; bbox: number[]; confidence: number
  }
}

export type TraceLine = { tick: 'ok' | 'warn'; tool: string; text: string }
export type AnswerSegment = { text: string; factId?: string; badge?: string }

export type Turn = {
  seq: number
  question: string
  trace: TraceLine[]
  segments: AnswerSegment[]
  warnings: string[]
  facts: Record<string, HarnessFact>
  done: boolean
}

const emptyTurn = (question: string): Turn => ({
  seq: nextSeq(), question, trace: [], segments: [], warnings: [], facts: {}, done: false,
})

export function useHarnessTurn(projectId: string) {
  const [turns, setTurns] = useState<Turn[]>([])
  const [busy, setBusy] = useState(false)

  const ask = useCallback(async (question: string) => {
    setBusy(true)
    setTurns(prev => [...prev, emptyTurn(question)])
    const patch = (fn: (turn: Turn) => Turn) =>
      setTurns(prev => prev.map((turn, i) => (i === prev.length - 1 ? fn(turn) : turn)))

    try {
      // Absolute base, not a relative /api: there is no Vite proxy, the dev
      // server is on 5173 and the backend on 8000.
      const response = await fetch(`${API}/harness/projects/${projectId}/turn`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ question_de: question }),
      })
      if (!response.ok || !response.body) throw new Error(`HTTP ${response.status}`)

      const reader = response.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        const frames = buffer.split('\n\n')
        buffer = frames.pop() ?? ''
        for (const frame of frames) {
          const line = frame.split('\n').find(l => l.startsWith('data: '))
          if (!line) continue
          const event = JSON.parse(line.slice(6))
          if (event.event === 'trace') {
            patch(t => ({ ...t, trace: [...t.trace, { tick: event.tick, tool: event.tool, text: event.text_de }] }))
          } else if (event.event === 'fact') {
            patch(t => ({ ...t, facts: { ...t.facts, [event.fact.id]: event.fact } }))
          } else if (event.event === 'delta') {
            patch(t => ({ ...t, segments: [...t.segments, { text: event.text, factId: event.fact_id, badge: event.badge }] }))
          } else if (event.event === 'warning' || event.event === 'error') {
            patch(t => ({ ...t, warnings: [...t.warnings, event.text_de] }))
          } else if (event.event === 'done') {
            patch(t => ({ ...t, done: true }))
          }
        }
      }
    } catch (error) {
      patch(t => ({ ...t, warnings: [...t.warnings, `Verbindung zum Backend fehlgeschlagen: ${error}`], done: true }))
    } finally {
      setBusy(false)
    }
  }, [projectId])

  return { ask, turns, busy }
}
