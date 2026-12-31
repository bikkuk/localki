import { useEffect } from 'react'
import { API } from '../lib/api'
import type { HarnessFact } from './useHarnessTurn'

export function EvidencePanel(
  { fact, projectId, onClose }: { fact: HarnessFact | null; projectId: string; onClose: () => void },
) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') onClose() }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  const erkannt = fact?.badge === 'ERKANNT'
  return (
    <>
      <div className={`scrim${fact ? ' on' : ''}`} onClick={onClose} />
      <aside className={`ev${fact ? ' on' : ''}`} aria-hidden={!fact}>
        <button className="x" onClick={onClose} aria-label="Schließen">✕</button>
        <div>
          <h2>Nachweis</h2>
          <div className="val">{fact?.display ?? '—'}</div>
          <div style={{ marginTop: 8 }}>
            <span className={`tag ${erkannt ? 'e' : 'v'}`}>
              {erkannt ? 'Erkannt' : fact?.badge === 'UNGEPRUEFT' ? 'Ungeprüft' : 'Verifiziert'}
            </span>
          </div>
        </div>

        {erkannt ? (
          <>
            <dl>
              <dt>Datei</dt><dd>{fact?.source.file || '—'}</dd>
              <dt>Seite</dt><dd>{fact?.source.page || '—'}</dd>
              <dt>Sicherheit</dt>
              <dd>{fact ? `${Math.round(fact.source.confidence * 100)} %` : '—'}</dd>
            </dl>
            <div>
              <h2 style={{ marginBottom: 8 }}>Stelle im Beleg</h2>
              {fact && (
                <img
                  className="crop"
                  alt={`Ausschnitt Seite ${fact.source.page}`}
                  src={`${API}/harness/projects/${projectId}/documents/${encodeURIComponent(
                    fact.source.file,
                  )}/crop?page=${fact.source.page}&bbox=${fact.source.bbox.join(',')}`}
                  onError={e => { (e.currentTarget as HTMLImageElement).style.display = 'none' }}
                />
              )}
            </div>
          </>
        ) : (
          <>
            <dl>
              <dt>Datei</dt><dd>{fact?.source.file || '—'}</dd>
              <dt>Blatt</dt><dd>{fact?.source.sheet || '—'}</dd>
              <dt>Rechenweg</dt><dd>{fact?.source.calc || '—'}</dd>
            </dl>
            <div>
              <h2 style={{ marginBottom: 8 }}>Zellen</h2>
              <div className="cells">
                {(fact?.source.cells ?? []).map(cell => <span key={cell}>{cell}</span>)}
              </div>
            </div>
          </>
        )}

        <p className="why">
          {erkannt
            ? 'Diese Zahl hat ein Programm von einem Bild abgelesen. Sie ist nicht geprüft — vergleichen Sie sie mit dem Ausschnitt oben.'
            : 'Diese Zahl wurde nicht vom Modell geschrieben, sondern aus der geprüften Engine eingesetzt — im Text wie im Dokument.'}
        </p>
      </aside>
    </>
  )
}
