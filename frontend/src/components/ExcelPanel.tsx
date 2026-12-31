import { useEffect, useRef, useState } from 'react'
import {
  uploadWorkbook,
  getWorkbookHealth,
  querySpreadsheet,
  type WorkbookIngestResult,
  type SheetHealth,
  type SpreadsheetAnswer,
} from '../lib/api'

type StatusKind = 'idle' | 'busy' | 'success' | 'error'

interface ExcelPanelProps {
  projectId: string
  onStatus: (msg: string, kind?: StatusKind) => void
  // Set when a workbook was uploaded through the single Dokumente channel and
  // the backend classified + delegated it here — skips a redundant re-upload.
  pendingWorkbook?: WorkbookIngestResult | null
  onPendingWorkbookConsumed?: () => void
}

const STATUS_BADGE: Record<SpreadsheetAnswer['status'], { label: string; bg: string; fg: string }> = {
  VERIFIED:   { label: 'VERIFIZIERT',   bg: '#E4F3E5', fg: '#2E7D32' },
  AMBIGUOUS:  { label: 'RÜCKFRAGE',     bg: '#FBF3D9', fg: '#8A6D00' },
  UNVERIFIED: { label: 'UNGEPRÜFT',     bg: '#FCEBDD', fg: '#B45D0E' },
  REFUSED:    { label: 'ABGELEHNT',     bg: '#FBE3E3', fg: '#C62828' },
}

const COMPLETENESS_BANNER: Record<WorkbookIngestResult['completeness'], { text: string; bg: string; fg: string }> = {
  OK:          { text: 'Arbeitsmappe vollständig aufgenommen.', bg: '#E4F3E5', fg: '#2E7D32' },
  WITH_ERRORS: { text: 'Aufnahme mit Fehlern — Ergebnisse können unvollständig sein.', bg: '#FCEBDD', fg: '#B45D0E' },
  EMPTY:       { text: 'Keine auswertbaren Blätter gefunden.', bg: '#FBE3E3', fg: '#C62828' },
}

// 2.4 formula completeness: per-sheet formula capture state (tooltip = reason).
const FORMULA_STATUS_DISPLAY: Record<'COMPLETE' | 'PARTIAL' | 'NOT_LOADED', { label: string; color: string }> = {
  COMPLETE:   { label: 'vollständig', color: '#2E7D32' },
  PARTIAL:    { label: 'teilweise',   color: '#B45D0E' },
  NOT_LOADED: { label: 'nicht geladen', color: '#C62828' },
}

function fmtNumber(value: number): string {
  return value.toLocaleString('de-DE', { maximumFractionDigits: 2 })
}

function fmtConfidence(sheet: SheetHealth): string {
  const min = sheet.confidence_min
  const max = sheet.confidence_max
  if (min == null && max == null) return '—'
  const lo = Math.round((min ?? max ?? 0) * 100)
  const hi = Math.round((max ?? min ?? 0) * 100)
  return lo === hi ? `${hi} %` : `${lo}–${hi} %`
}

const th: React.CSSProperties = {
  textAlign: 'left', padding: '5px 10px', fontSize: 11, fontWeight: 600,
  color: '#6B6B8A', borderBottom: '0.5px solid #E2E0F0', whiteSpace: 'nowrap',
}
const td: React.CSSProperties = {
  padding: '5px 10px', fontSize: 12, color: '#33334D', borderBottom: '0.5px solid #EEEDF8',
}

export function ExcelPanel({ projectId, onStatus, pendingWorkbook, onPendingWorkbookConsumed }: ExcelPanelProps) {
  const [workbook, setWorkbook] = useState<WorkbookIngestResult | null>(null)
  const [healthWarnings, setHealthWarnings] = useState<string[]>([])
  const [ingesting, setIngesting] = useState(false)
  const [question, setQuestion] = useState('')
  const [querying, setQuerying] = useState(false)
  const [answer, setAnswer] = useState<SpreadsheetAnswer | null>(null)
  const [dragOver, setDragOver] = useState(false)
  const fileInputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    if (!pendingWorkbook) return
    setAnswer(null)
    setWorkbook(pendingWorkbook)
    setHealthWarnings([])
    void (async () => {
      try {
        const health = await getWorkbookHealth(projectId, pendingWorkbook.workbook_id)
        setHealthWarnings(health.warnings)
      } catch (_) {
        // health shown from ingest result; warnings are best-effort
      }
    })()
    onPendingWorkbookConsumed?.()
  }, [pendingWorkbook, projectId, onPendingWorkbookConsumed])

  const handleFile = async (file: File | undefined | null) => {
    if (!file || ingesting) return
    const suffix = file.name.toLowerCase()
    if (!suffix.endsWith('.xlsx') && !suffix.endsWith('.xls')) {
      onStatus('✗ Nur Excel-Arbeitsmappen (.xlsx/.xls) werden unterstützt', 'error')
      return
    }
    setIngesting(true)
    setAnswer(null)
    setWorkbook(null)
    setHealthWarnings([])
    onStatus(`Arbeitsmappe „${file.name}" wird ausgewertet — das kann einige Minuten dauern…`, 'busy')
    try {
      const result = await uploadWorkbook(projectId, file)
      setWorkbook(result)
      try {
        const health = await getWorkbookHealth(projectId, result.workbook_id)
        setHealthWarnings(health.warnings)
      } catch (_) {
        // health shown from ingest result; warnings are best-effort
      }
      onStatus(`✓ „${result.file_name}" aufgenommen: ${result.sheets_processed} Blätter, ${result.total_rows} Zeilen`, 'success')
    } catch (e: any) {
      onStatus(`✗ Aufnahme fehlgeschlagen: ${e.message}`, 'error')
    } finally {
      setIngesting(false)
    }
  }

  const handleAsk = async () => {
    const q = question.trim()
    if (!q || !workbook || querying) return
    setQuerying(true)
    setAnswer(null)
    onStatus('Frage wird zellgenau geprüft…', 'busy')
    try {
      const result = await querySpreadsheet(projectId, workbook.workbook_id, q)
      setAnswer(result)
      if (result.status === 'VERIFIED') onStatus('✓ Antwort zellgeprüft', 'success')
      else if (result.status === 'AMBIGUOUS') onStatus('Rückfrage erforderlich', 'idle')
      else if (result.status === 'UNVERIFIED') onStatus('Antwort ohne Zellnachweis', 'idle')
      else onStatus('Frage wurde abgelehnt', 'error')
    } catch (e: any) {
      onStatus(`✗ Abfrage fehlgeschlagen: ${e.message}`, 'error')
    } finally {
      setQuerying(false)
    }
  }

  return (
    <div style={{ flex: 1, overflowY: 'auto', padding: 18, fontFamily: 'var(--font)' }}>
      {/* upload zone */}
      <div
        onDragOver={e => { e.preventDefault(); setDragOver(true) }}
        onDragLeave={() => setDragOver(false)}
        onDrop={e => { e.preventDefault(); setDragOver(false); void handleFile(e.dataTransfer.files?.[0]) }}
        style={{
          border: `1.5px dashed ${dragOver ? '#4A3F9F' : '#C9C6E4'}`,
          borderRadius: 10,
          background: dragOver ? '#EEEDF8' : '#F8F7FF',
          padding: '22px 16px',
          textAlign: 'center',
        }}
      >
        <div style={{ fontSize: 13, fontWeight: 600, color: '#33334D', marginBottom: 4 }}>
          Excel-Arbeitsmappe auswerten
        </div>
        <div style={{ fontSize: 11.5, color: '#6B6B8A', marginBottom: 10 }}>
          Zahlen werden zellgenau erfasst und jede Antwort mit Zellnachweis belegt.
        </div>
        <input
          ref={fileInputRef}
          type="file"
          accept=".xlsx,.xls"
          style={{ display: 'none' }}
          onChange={e => { void handleFile(e.target.files?.[0]); e.target.value = '' }}
        />
        <button
          onClick={() => fileInputRef.current?.click()}
          disabled={ingesting}
          style={{
            padding: '7px 18px', fontSize: 12, fontWeight: 600, borderRadius: 8,
            border: 'none', cursor: ingesting ? 'wait' : 'pointer',
            background: ingesting ? '#C9C6E4' : '#4A3F9F', color: '#FFFFFF', fontFamily: 'var(--font)',
          }}
        >
          {ingesting ? 'Wird ausgewertet…' : 'Arbeitsmappe auswählen (.xlsx)'}
        </button>
        <div style={{ fontSize: 10.5, color: '#9A98B5', marginTop: 8 }}>
          oder Datei hierher ziehen
        </div>
      </div>

      {/* completeness + health */}
      {workbook && (
        <div style={{ marginTop: 16 }}>
          <div style={{
            padding: '7px 12px', borderRadius: 8, fontSize: 12, fontWeight: 600,
            background: COMPLETENESS_BANNER[workbook.completeness].bg,
            color: COMPLETENESS_BANNER[workbook.completeness].fg,
          }}>
            {COMPLETENESS_BANNER[workbook.completeness].text}
            <span style={{ fontWeight: 400, marginLeft: 8 }}>
              {workbook.file_name} · {workbook.sheets_processed} Blätter · {workbook.total_rows} Zeilen
            </span>
          </div>

          {workbook.errors.length > 0 && (
            <ul style={{ margin: '8px 0 0', paddingLeft: 18, fontSize: 11.5, color: '#C62828' }}>
              {workbook.errors.map((err, i) => <li key={i}>{err}</li>)}
            </ul>
          )}

          <table style={{ width: '100%', borderCollapse: 'collapse', marginTop: 10, background: '#FFFFFF', borderRadius: 8 }}>
            <thead>
              <tr>
                <th style={th}>Blatt</th>
                <th style={th}>Zeilen</th>
                <th style={th}>Datenblöcke</th>
                <th style={th}>Konfidenz</th>
                <th style={th}>Auffällige Fakten</th>
                <th style={th}>Formeln</th>
                <th style={th}>Status</th>
              </tr>
            </thead>
            <tbody>
              {workbook.health_report.map(sheet => (
                <tr key={sheet.sheet_name}>
                  <td style={{ ...td, fontWeight: 600 }}>{sheet.sheet_name}</td>
                  <td style={td}>{fmtNumber(sheet.row_count_ingested)}</td>
                  <td style={td}>{sheet.structural_block_count}</td>
                  <td style={td}>{fmtConfidence(sheet)}</td>
                  <td style={{ ...td, color: sheet.flagged_fact_count > 0 ? '#B45D0E' : td.color }}>
                    {sheet.flagged_fact_count}
                  </td>
                  <td
                    style={{ ...td, color: FORMULA_STATUS_DISPLAY[sheet.formula_status ?? 'NOT_LOADED'].color }}
                    title={sheet.formula_status_reason || undefined}
                  >
                    {FORMULA_STATUS_DISPLAY[sheet.formula_status ?? 'NOT_LOADED'].label}
                  </td>
                  <td style={{ ...td, color: sheet.skipped ? '#C62828' : '#2E7D32' }}>
                    {sheet.skipped ? 'übersprungen' : 'aufgenommen'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>

          {healthWarnings.length > 0 && (
            <ul style={{ margin: '8px 0 0', paddingLeft: 18, fontSize: 11.5, color: '#B45D0E' }}>
              {healthWarnings.map((warning, i) => <li key={i}>{warning}</li>)}
            </ul>
          )}
        </div>
      )}

      {/* question box */}
      <div style={{ display: 'flex', gap: 8, marginTop: 18 }}>
        <input
          type="text"
          value={question}
          onChange={e => setQuestion(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter') void handleAsk() }}
          placeholder={workbook
            ? 'z. B. Was ist die Summe der Revenue im Blatt Sales?'
            : 'Zuerst eine Arbeitsmappe aufnehmen…'}
          disabled={!workbook || querying}
          style={{
            flex: 1, padding: '8px 12px', fontSize: 12.5, borderRadius: 8,
            border: '0.5px solid #E2E0F0', background: '#FFFFFF', color: '#33334D',
            fontFamily: 'var(--font)', outline: 'none',
          }}
        />
        <button
          onClick={() => void handleAsk()}
          disabled={!workbook || querying || !question.trim()}
          style={{
            padding: '8px 18px', fontSize: 12, fontWeight: 600, borderRadius: 8, border: 'none',
            cursor: !workbook || querying || !question.trim() ? 'default' : 'pointer',
            background: !workbook || querying || !question.trim() ? '#C9C6E4' : '#4A3F9F',
            color: '#FFFFFF', fontFamily: 'var(--font)',
          }}
        >
          {querying ? 'Wird geprüft…' : 'Frage stellen'}
        </button>
      </div>

      {/* answer card */}
      {answer && (
        <div style={{
          marginTop: 14, background: '#FFFFFF', border: '0.5px solid #E2E0F0',
          borderRadius: 10, padding: 14,
        }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <span style={{
              fontSize: 10.5, fontWeight: 700, letterSpacing: 0.4, padding: '3px 10px',
              borderRadius: 12, background: STATUS_BADGE[answer.status].bg, color: STATUS_BADGE[answer.status].fg,
            }}>
              {STATUS_BADGE[answer.status].label}
            </span>
            {answer.value != null && (
              <span style={{ fontSize: 17, fontWeight: 700, color: '#33334D' }}>
                {fmtNumber(answer.value)}
              </span>
            )}
            {answer.selected_sheet && (
              <span style={{ fontSize: 11, color: '#6B6B8A' }}>Blatt: {answer.selected_sheet}</span>
            )}
          </div>

          <div style={{ fontSize: 12.5, color: '#33334D', marginTop: 10, whiteSpace: 'pre-wrap' }}>
            {answer.answer_de}
          </div>

          {answer.warnings.length > 0 && (
            <ul style={{ margin: '10px 0 0', paddingLeft: 18, fontSize: 11.5, color: '#B45D0E' }}>
              {answer.warnings.map((warning, i) => <li key={i}>{warning}</li>)}
            </ul>
          )}

          {answer.evidence.length > 0 && (
            <div style={{ marginTop: 12 }}>
              <div style={{ fontSize: 11, fontWeight: 600, color: '#6B6B8A', marginBottom: 4 }}>
                Zellnachweis ({answer.evidence.length})
              </div>
              <table style={{ width: '100%', borderCollapse: 'collapse' }}>
                <thead>
                  <tr>
                    <th style={th}>Blatt</th>
                    <th style={th}>Zelle</th>
                    <th style={th}>Wert</th>
                  </tr>
                </thead>
                <tbody>
                  {answer.evidence.map((item, i) => (
                    <tr key={i}>
                      <td style={td}>{item.sheet}</td>
                      <td style={{ ...td, fontFamily: 'monospace' }}>{item.cell_ref || '—'}</td>
                      <td style={td}>{item.raw_value ?? '—'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {(answer.route_used || answer.sql) && (
            <details style={{ marginTop: 10 }}>
              <summary style={{ fontSize: 11, color: '#9A98B5', cursor: 'pointer' }}>
                Details (Route/SQL)
              </summary>
              <div style={{ fontSize: 11, color: '#6B6B8A', marginTop: 6, fontFamily: 'monospace', whiteSpace: 'pre-wrap' }}>
                {answer.route_used && <div>Route: {answer.route_used}</div>}
                {answer.sql && <div>SQL: {answer.sql}</div>}
              </div>
            </details>
          )}
        </div>
      )}
    </div>
  )
}
