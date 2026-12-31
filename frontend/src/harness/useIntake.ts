import { useCallback, useState } from 'react'
import { API } from '../lib/api'
import { nextSeq } from './seq'

export type IntakeItem = {
  seq: number
  fileName: string
  kind: 'spreadsheet' | 'document' | 'unsupported'
  status: string
  text: string
  trace: { tick: 'ok' | 'warn'; tool: string; text: string } | null
  warnings: string[]
}

export type Pending = { count: number; files: string[]; folder: string }

export function useIntake(projectId: string) {
  const [items, setItems] = useState<IntakeItem[]>([])
  const [pending, setPending] = useState<Pending>({ count: 0, files: [], folder: '' })
  const [reading, setReading] = useState(false)

  // The peek reads nothing and takes no lock — it is safe on focus and on a
  // slow tick. It is also advisory: a failed poll must not shout at the user.
  const peek = useCallback(async () => {
    try {
      const response = await fetch(`${API}/harness/projects/${projectId}/intake/pending`)
      if (response.ok) setPending(await response.json())
    } catch { /* advisory only */ }
  }, [projectId])

  const patchLast = (fn: (item: IntakeItem) => IntakeItem) =>
    setItems(prev => prev.map((item, i) => (i === prev.length - 1 ? fn(item) : item)))

  const read = useCallback(async (ready: string[] = []) => {
    setReading(true)
    try {
      const response = await fetch(`${API}/harness/projects/${projectId}/intake`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ ready }),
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
          if (event.event === 'intake') {
            setItems(prev => [...prev, {
              seq: nextSeq(), fileName: event.file_name, kind: event.kind,
              status: event.status, text: event.text_de, trace: null, warnings: [],
            }])
          } else if (event.event === 'trace') {
            patchLast(item => ({ ...item, trace: { tick: event.tick, tool: event.tool, text: event.text_de } }))
          } else if (event.event === 'warning') {
            patchLast(item => ({ ...item, warnings: [...item.warnings, event.text_de] }))
          }
        }
      }
    } catch (error) {
      setItems(prev => [...prev, {
        seq: nextSeq(), fileName: '', kind: 'unsupported', status: 'REFUSED',
        text: `Der Eingang konnte nicht gelesen werden: ${error}`, trace: null, warnings: [],
      }])
    } finally {
      setReading(false)
      void peek()
    }
  }, [projectId, peek])

  // A chat drop writes into the same Eingang folder and then runs the same
  // scan — the two intake paths are one path from here on.
  const drop = useCallback(async (files: FileList) => {
    const stored: string[] = []
    for (const file of Array.from(files)) {
      const form = new FormData()
      form.append('file', file)
      const response = await fetch(`${API}/harness/projects/${projectId}/files`, {
        method: 'POST', body: form,
      })
      if (response.ok) stored.push((await response.json()).file_name)
    }
    await read(stored)
  }, [projectId, read])

  return { items, pending, reading, peek, read, drop }
}
