import { useEffect, useState } from 'react'
import { EvidencePanel } from './EvidencePanel'
import { useHarnessTurn, type HarnessFact } from './useHarnessTurn'
import { useIntake } from './useIntake'
import { API } from '../lib/api'
import { DatevPanel } from '../components/DatevPanel'
import './harness.css'

const PEEK_INTERVAL_MS = 20000

export function HarnessView({ projectId, mandantName }: { projectId: string; mandantName: string }) {
  const { ask, turns, busy } = useHarnessTurn(projectId)
  const { items, pending, reading, peek, read, drop } = useIntake(projectId)
  const [draft, setDraft] = useState('')
  const [openFact, setOpenFact] = useState<HarnessFact | null>(null)
  const [emptyState, setEmptyState] = useState<{ lines: string[]; model: string }>({ lines: [], model: '' })
  const [datevOffen, setDatevOffen] = useState(false)

  const blocked = busy || reading

  useEffect(() => {
    fetch(`${API}/harness/projects/${projectId}/empty-state`)
      .then(r => r.json())
      .then(body => setEmptyState({ lines: body.lines ?? [], model: body.model ?? '' }))
      .catch(() => setEmptyState({ lines: [], model: '' }))
  }, [projectId])

  // Startup reads (D3); everything after that waits for the user's button.
  useEffect(() => { void read() }, [projectId])

  // Notification without reading: peek on focus and on a slow tick.
  useEffect(() => {
    const onFocus = () => void peek()
    window.addEventListener('focus', onFocus)
    const timer = window.setInterval(onFocus, PEEK_INTERVAL_MS)
    return () => { window.removeEventListener('focus', onFocus); window.clearInterval(timer) }
  }, [peek])

  const send = () => {
    const question = draft.trim()
    if (!question || blocked) return
    setDraft('')
    void ask(question)
  }

  const openFolder = () => {
    const shell = (window as any).electron
    if (shell?.openPath) void shell.openPath(pending.folder)
  }

  const entries = [
    ...turns.map(turn => ({ seq: turn.seq, kind: 'turn' as const, turn })),
    ...items.map(item => ({ seq: item.seq, kind: 'intake' as const, item })),
  ].sort((a, b) => a.seq - b.seq)

  if (datevOffen) {
    return (
      <div className="harness" style={{ display: 'flex', flexDirection: 'column' }}>
        <div className="top">
          <span className="mandant"><span className="sw" />{mandantName}</span>
          <span className="sp" />
          <button className="hbtn" onClick={() => setDatevOffen(false)}>← zurück</button>
          <span className="local"><span className="dot" />lokal · {emptyState.model}</span>
        </div>
        <DatevPanel projectId={projectId} mandantName={mandantName} onStatus={() => {}} />
      </div>
    )
  }

  return (
    <div className="harness"
         onDragOver={e => e.preventDefault()}
         onDrop={e => { e.preventDefault(); if (!blocked && e.dataTransfer.files.length) void drop(e.dataTransfer.files) }}>
      <div className="top">
        <span className="mandant"><span className="sw" />{mandantName}</span>
        <span className="sp" />
        <button className="hbtn" onClick={openFolder} disabled={!pending.folder}>Ordner öffnen</button>
        <button className="hbtn" onClick={() => void read()} disabled={blocked}>
          Neue Dateien einlesen{pending.count > 0 ? ` (${pending.count})` : ''}
        </button>
        <button className="hbtn" onClick={() => setDatevOffen(true)}>DATEV-Export</button>
        <span className="local"><span className="dot" />lokal · {emptyState.model}</span>
      </div>

      <div className="col">
        {entries.length === 0 && (
          <div className="answer">
            <p>Guten Tag. Sie arbeiten gerade an <b>{mandantName}</b>.</p>
            {emptyState.lines.map(line => <p key={line} className="quiet">{line}</p>)}
            <p className="quiet">Alles läuft lokal auf diesem Rechner.</p>
          </div>
        )}

        {entries.map(entry => entry.kind === 'intake' ? (
          <div key={`i${entry.seq}`}>
            {entry.item.trace && (
              <ul className="trace">
                <li>
                  <span className={`tick${entry.item.trace.tick === 'warn' ? ' w' : ''}`}>
                    {entry.item.trace.tick === 'warn' ? '!' : '✓'}
                  </span>
                  <span className="t">{entry.item.trace.text}</span>
                  <span className="tool">{entry.item.trace.tool}</span>
                </li>
              </ul>
            )}
            <div className="answer">
              <p>{entry.item.text}</p>
              {entry.item.warnings.map((warning, i) => (
                <div className="note" key={i}><b>{warning}</b></div>
              ))}
            </div>
          </div>
        ) : (
          <div key={`t${entry.seq}`}>
            <p className="ask">{entry.turn.question}</p>
            {entry.turn.trace.length > 0 && (
              <ul className="trace">
                {entry.turn.trace.map((line, i) => (
                  <li key={i}>
                    <span className={`tick${line.tick === 'warn' ? ' w' : ''}`}>{line.tick === 'warn' ? '!' : '✓'}</span>
                    <span className="t">{line.text}</span>
                    <span className="tool">{line.tool}</span>
                  </li>
                ))}
              </ul>
            )}
            <div className="answer">
              <p>
                {entry.turn.segments.map((segment, i) =>
                  segment.factId ? (
                    <button key={i} className={`f${segment.badge === 'ERKANNT' ? ' erk' : ''}`}
                            onClick={() => setOpenFact(entry.turn.facts[segment.factId!] ?? null)}>
                      {segment.text}<span className="m">✓</span>
                    </button>
                  ) : (
                    <span key={i}>{segment.text}</span>
                  ),
                )}
              </p>
              {entry.turn.warnings.map((warning, i) => (
                <div className="note" key={i}><b>{warning}</b></div>
              ))}
            </div>
          </div>
        ))}

        {pending.count > 0 && !reading && (
          <p className="quiet">
            {pending.count === 1
              ? '1 neue Datei im Eingang — einlesen?'
              : `${pending.count} neue Dateien im Eingang — einlesen?`}
          </p>
        )}
      </div>

      <div className="comp">
        <div className="compin">
          <input className="ph" style={{ border: 0, background: 'none', outline: 'none', color: 'inherit' }}
                 value={draft} disabled={blocked}
                 placeholder={reading ? 'Dateien werden eingelesen …' : 'Fragen oder Datei hierher ziehen …'}
                 onChange={e => setDraft(e.target.value)}
                 onKeyDown={e => { if (e.key === 'Enter') send() }} />
          <span className="send" role="button" onClick={send}>↑</span>
        </div>
      </div>

      <EvidencePanel fact={openFact} projectId={projectId} onClose={() => setOpenFact(null)} />
    </div>
  )
}
