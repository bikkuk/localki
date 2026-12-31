import { useState } from 'react'
import { deviationStream, API } from '../lib/api'

interface DocRef {
  document_id: string
  filename: string
  fiscal_year?: string
}

interface Props {
  projectId: string
  documents: DocRef[]
  onStatus: (msg: string, kind?: 'idle' | 'busy' | 'success' | 'error') => void
}

export function ComparePanel({ projectId, documents, onStatus }: Props) {
  const [docIdA, setDocIdA] = useState('')
  const [docIdB, setDocIdB] = useState('')
  const [labelA, setLabelA] = useState('Vorjahr')
  const [labelB, setLabelB] = useState('Aktuelles Jahr')
  const [report, setReport] = useState('')
  const [header, setHeader] = useState('')
  const [busy, setBusy] = useState(false)

  const runComparison = async () => {
    if (!docIdA || !docIdB) { onStatus('Bitte beide Dokumente auswählen.', 'error'); return }
    if (docIdA === docIdB) { onStatus('Bitte zwei verschiedene Dokumente auswählen.', 'error'); return }
    setReport('')
    setHeader('')
    setBusy(true)
    onStatus('Abweichungsanalyse läuft…', 'busy')
    try {
      let full = ''
      for await (const chunk of deviationStream(projectId, docIdA, docIdB, labelA, labelB)) {
        if (chunk.type === 'header') {
          setHeader(chunk.value)
        } else {
          full += chunk.value
          setReport(full)
        }
      }
      onStatus('✓ Abweichungsanalyse abgeschlossen', 'success')
    } catch (e: any) {
      onStatus(`✗ ${e.message}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const exportReport = async (fmt: 'pdf' | 'docx') => {
    if (!report) return
    const [la, lb] = header.split('|')
    const payload = {
      export_type: 'deviation_report',
      format: fmt,
      title: `Abweichungsanalyse — ${la ?? labelA} vs ${lb ?? labelB}`,
      project_id: projectId,
      content: [{ role: 'assistant', text: report, sources: [] }],
      metadata: {},
    }
    try {
      onStatus('Exportiere…', 'busy')
      const res = await fetch(`${API}/knowledge/export`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      })
      if (!res.ok) throw new Error(await res.text())
      const blob = await res.blob()
      const el = window as any
      if (el.electron?.saveFile) {
        const bytes = await blob.arrayBuffer()
        const result = await el.electron.saveFile(Array.from(new Uint8Array(bytes)), fmt === 'pdf' ? 'abweichung.pdf' : 'abweichung.docx')
        if (result?.saved) onStatus(`✓ Gespeichert: ${result.path}`, 'success')
        else onStatus('Export abgebrochen', 'idle')
      } else {
        const url = URL.createObjectURL(blob)
        const a = document.createElement('a')
        a.href = url
        a.download = fmt === 'pdf' ? 'abweichung.pdf' : 'abweichung.docx'
        a.click()
        onStatus('✓ Export heruntergeladen', 'success')
      }
    } catch (e: any) {
      onStatus(`✗ Export fehlgeschlagen: ${e.message}`, 'error')
    }
  }

  const docOptions = documents.map(d => ({
    value: d.document_id,
    label: `${d.filename}${d.fiscal_year ? ` (${d.fiscal_year})` : ''}`,
  }))

  return (
    <>
      <div style={{ padding: '10px 20px', borderBottom: '0.5px solid #E2E0F0', background: '#FFFFFF', flexShrink: 0 }}>
        <span style={{ fontSize: 13, fontWeight: 500, color: '#1A1A2E' }}>Abweichungsanalyse</span>
      </div>

      <div style={{ padding: '14px 20px', background: '#F4F3FB', borderBottom: '0.5px solid #E2E0F0', flexShrink: 0, display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
          <div style={{ flex: 1, minWidth: 180 }}>
            <div style={{ fontSize: 10, color: '#6B6B8A', marginBottom: 4, textTransform: 'uppercase', letterSpacing: '0.4px' }}>Dokument A</div>
            <select
              className="project-input"
              value={docIdA}
              onChange={e => setDocIdA(e.target.value)}
              disabled={busy}
            >
              <option value="">— Dokument wählen —</option>
              {docOptions.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
            <input
              className="project-input"
              placeholder="Label (z.B. Vorjahr)"
              value={labelA}
              onChange={e => setLabelA(e.target.value)}
              disabled={busy}
              style={{ marginTop: 4 }}
            />
          </div>
          <div style={{ flex: 1, minWidth: 180 }}>
            <div style={{ fontSize: 10, color: '#6B6B8A', marginBottom: 4, textTransform: 'uppercase', letterSpacing: '0.4px' }}>Dokument B</div>
            <select
              className="project-input"
              value={docIdB}
              onChange={e => setDocIdB(e.target.value)}
              disabled={busy}
            >
              <option value="">— Dokument wählen —</option>
              {docOptions.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
            </select>
            <input
              className="project-input"
              placeholder="Label (z.B. Aktuelles Jahr)"
              value={labelB}
              onChange={e => setLabelB(e.target.value)}
              disabled={busy}
              style={{ marginTop: 4 }}
            />
          </div>
        </div>
        <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
          <button
            className="btn primary"
            onClick={() => void runComparison()}
            disabled={busy || !docIdA || !docIdB}
          >
            {busy ? '⟳ Analysiere…' : '⚖ Vergleich starten'}
          </button>
          {report && !busy && (
            <>
              <button className="export-btn" onClick={() => void exportReport('pdf')}>↓ PDF</button>
              <button className="export-btn" onClick={() => void exportReport('docx')}>↓ Word</button>
            </>
          )}
        </div>
      </div>

      <div className="chat-area" style={{ fontFamily: 'var(--font)', whiteSpace: 'pre-wrap' }}>
        {!report && !busy && (
          <div className="no-messages">
            <div className="big-icon">⚖</div>
            <p>Zwei Dokumente auswählen und vergleichen</p>
            <p style={{ fontSize: 12, color: 'var(--text3)' }}>
              {documents.length < 2
                ? 'Mindestens 2 Dokumente benötigt'
                : `${documents.length} Dokumente verfügbar`}
            </p>
          </div>
        )}
        {(report || busy) && (
          <div className="message assistant" style={{ margin: '16px 20px' }}>
            {header && (
              <div className="message-label" style={{ marginBottom: 6 }}>
                Abweichungsanalyse: {header.replace('|', ' → ')}
              </div>
            )}
            <div className="message-bubble" style={{ whiteSpace: 'pre-wrap', lineHeight: 1.7 }}>
              {report}
              {busy && !report && (
                <span className="thinking-dots"><span /><span /><span /></span>
              )}
            </div>
          </div>
        )}
      </div>
    </>
  )
}
