import { useEffect, useMemo, useRef, useState } from 'react'
import { Sidebar } from './components/Sidebar'
import { ChatPanel, type Message } from './components/ChatPanel'
import { ComparePanel } from './components/ComparePanel'
import { ExcelPanel } from './components/ExcelPanel'
import { MandantTopbar } from './components/MandantTopbar'
import { MetricCards } from './components/MetricCards'
import { DocumentList } from './components/DocumentList'
import { ExportPanel } from './components/ExportPanel'
import { DatevPanel } from './components/DatevPanel'
import { getHealth, deleteDocument, listDocuments, saveSession, loadLastSession, loadSessionById, createNewSession, type WorkbookIngestResult } from './lib/api'
import { VERTICALS, DEFAULT_VERTICAL, VerticalConfigProvider } from './config/VerticalConfigContext'
import { HarnessView } from './harness/HarnessView'

const VERTICAL_LABELS: Record<string, string> = {
  steuerberater: 'Steuer',
  pflege: 'Pflege',
  rechtsanwalt: 'Recht',
}

type StatusKind = 'idle' | 'busy' | 'success' | 'error'

export function App() {
  const [vertical, setVertical] = useState(DEFAULT_VERTICAL)
  const [projectId, setProjectId] = useState('default')
  const [messages, setMessages] = useState<Message[]>([])
  const [sessionId, setSessionId] = useState<string | null>(null)
  const [sessionListVersion, setSessionListVersion] = useState(0)
  const [status, setStatus] = useState('Ready')

  // The harness is the app; the old tabbed UI stays reachable at ?dev=1.
  const devMode = new URLSearchParams(window.location.search).get('dev') === '1'

  const messagesRef = useRef<Message[]>([])
  const sessionIdRef = useRef<string | null>(null)
  const prevProjectIdRef = useRef<string | null>(null)
  const saveTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const suppressSaveRef = useRef(false)

  useEffect(() => { messagesRef.current = messages }, [messages])
  useEffect(() => { sessionIdRef.current = sessionId }, [sessionId])

  // On projectId change: save outgoing session, load last session for new mandant
  useEffect(() => {
    if (prevProjectIdRef.current && prevProjectIdRef.current !== projectId) {
      const sid = sessionIdRef.current
      if (sid) void saveSession(sid, prevProjectIdRef.current, messagesRef.current)
    }
    prevProjectIdRef.current = projectId
    suppressSaveRef.current = true
    if (saveTimerRef.current) clearTimeout(saveTimerRef.current)
    setMessages([])
    setSessionId(null)
    void loadLastSession(projectId).then(({ sessionId: sid, messages: msgs }) => {
      setSessionId(sid)
      setMessages(msgs as Message[])
      suppressSaveRef.current = false
    })
  }, [projectId])

  // Debounced save on every messages change (skip during loads, skip mid-stream)
  useEffect(() => {
    if (suppressSaveRef.current) return
    if (messages.some(m => m.streaming)) return
    if (saveTimerRef.current) clearTimeout(saveTimerRef.current)
    saveTimerRef.current = setTimeout(async () => {
      let sid = sessionIdRef.current
      if (!sid && messagesRef.current.some(m => m.role === 'user')) {
        sid = await createNewSession(projectId)
        setSessionId(sid)
      }
      if (sid) {
        await saveSession(sid, projectId, messagesRef.current)
        setSessionListVersion(v => v + 1)
      }
    }, 2000)
  }, [messages, projectId])

  const handleSessionSelect = async (sid: string) => {
    const cur = sessionIdRef.current
    if (cur && cur !== sid) void saveSession(cur, projectId, messagesRef.current)
    suppressSaveRef.current = true
    setMessages([])
    const msgs = await loadSessionById(sid)
    setSessionId(sid)
    setMessages(msgs as Message[])
    suppressSaveRef.current = false
  }

  const handleNewChat = async () => {
    const cur = sessionIdRef.current
    if (cur) void saveSession(cur, projectId, messagesRef.current)
    const sid = await createNewSession(projectId)
    setSessionId(sid)
    setMessages([])
  }
  const [statusKind, setStatusKind] = useState<StatusKind>('idle')
  const [documents, setDocuments] = useState<Array<{
    id: string, filename: string, doc_category: string,
    fiscal_year: string, status: string, created_at: string
  }>>([])
  const [topK, setTopK] = useState(5)
  const [online, setOnline] = useState(false)
  const [showExport, setShowExport] = useState(false)
  const [mainTab, setMainTab] = useState<'chat' | 'compare' | 'excel' | 'datev'>('chat')
  const [pendingWorkbook, setPendingWorkbook] = useState<WorkbookIngestResult | null>(null)
  const [docsForCompare, setDocsForCompare] = useState<Array<{ document_id: string; filename: string; fiscal_year?: string }>>([])

  const [selectedMandant, setSelectedMandant] = useState<{
    name: string
    steuernummer: string
    lastActivity: string
    docCount: number
    fiscalYears: string
  } | null>(null)

  useEffect(() => {
    const check = async () => {
      const h = await getHealth()
      setOnline(!!h)
    }
    void check()
    const interval = setInterval(check, 10_000)
    return () => clearInterval(interval)
  }, [])

  useEffect(() => {
    if (!selectedMandant) setDocuments([])
  }, [selectedMandant])

  const derivedDocCount = useMemo(() => documents.length, [documents])

  const derivedLastImport = useMemo(() => {
    if (documents.length === 0) return '—'
    const latest = documents.reduce((a, b) =>
      new Date(a.created_at) > new Date(b.created_at) ? a : b
    )
    const d = new Date(latest.created_at)
    const dd = String(d.getDate()).padStart(2, '0')
    const mm = String(d.getMonth() + 1).padStart(2, '0')
    const yyyy = d.getFullYear()
    return `${latest.filename} · ${dd}.${mm}.${yyyy}`
  }, [documents])

  const derivedFiscalYears = useMemo(() => {
    const years = [...new Set(documents.map(d => d.fiscal_year).filter(Boolean))].sort()
    return years.length > 0 ? years.join(' · ') : '—'
  }, [documents])

  const handleStatus = (msg: string, kind: StatusKind = 'idle') => {
    setStatus(msg)
    setStatusKind(kind)
  }

  const handleDeleteDocument = async (docId: string) => {
    try {
      await deleteDocument(projectId, docId)
      const updated = await listDocuments(projectId)
      setDocuments(updated.map(d => ({
        id: d.document_id,
        filename: d.filename,
        doc_category: d.doc_category,
        fiscal_year: d.fiscal_year,
        status: 'indexed',
        created_at: d.created_at,
      })))
      handleStatus('✓ Dokument gelöscht', 'success')
    } catch (e: any) {
      handleStatus(`✗ Löschen fehlgeschlagen: ${e.message}`, 'error')
    }
  }

  if (!devMode) {
    return <HarnessView projectId={projectId} mandantName={projectId} />
  }

  return (
    <VerticalConfigProvider vertical={vertical}>
    <div style={{ display: 'flex', height: '100vh', minHeight: 680, overflow: 'hidden' }}>
      {/* left column — 220px fixed */}
      <div style={{
        width: 220,
        flexShrink: 0,
        height: '100%',
        background: '#F8F7FF',
        borderRight: '0.5px solid #E2E0F0',
        display: 'flex',
        flexDirection: 'column',
        overflow: 'hidden',
      }}>
        {/* vertical selector */}
        <div style={{ display: 'flex', gap: 4, padding: '8px 10px', borderBottom: '0.5px solid #E2E0F0', flexShrink: 0 }}>
          {Object.keys(VERTICALS).map(key => (
            <button
              key={key}
              onClick={() => { setVertical(key); setSelectedMandant(null) }}
              style={{
                flex: 1,
                fontSize: 10,
                fontWeight: vertical === key ? 600 : 400,
                padding: '4px 0',
                borderRadius: 12,
                border: 'none',
                cursor: 'pointer',
                background: vertical === key ? '#4A3F9F' : '#EEEDF8',
                color: vertical === key ? '#FFFFFF' : '#6B6B8A',
                fontFamily: 'var(--font)',
              }}
            >
              {VERTICAL_LABELS[key] ?? key}
            </button>
          ))}
        </div>
        <Sidebar
          projectId={projectId}
          sessionId={sessionId}
          sessionListVersion={sessionListVersion}
          onProjectIdChange={setProjectId}
          onStatus={handleStatus}
          onClearChat={() => void handleNewChat()}
          onMandantSelect={setSelectedMandant}
          onDocumentsLoaded={(docs) => { setDocuments(docs); setDocsForCompare(docs.map(d => ({ document_id: d.id, filename: d.filename, fiscal_year: d.fiscal_year }))) }}
          onSessionSelect={(sid) => void handleSessionSelect(sid)}
          onNewChat={() => void handleNewChat()}
          onSpreadsheetIngested={(result) => { setPendingWorkbook(result); setMainTab('excel') }}
        />
      </div>

      {/* right column — fills remaining space */}
      <main className="main" style={{ background: '#F4F3FB', height: '100%' }}>
        {selectedMandant && (
          <MandantTopbar
            mandantName={selectedMandant.name}
            steuernummer={selectedMandant.steuernummer}
            lastActivity={selectedMandant.lastActivity}
            docCount={derivedDocCount}
            fiscalYears={derivedFiscalYears}
            onExportClick={() => setShowExport(true)}
          />
        )}
        {selectedMandant && (
          <MetricCards
            docCount={derivedDocCount}
            lastImport={derivedLastImport}
            fiscalYears={derivedFiscalYears}
            openHints={0}
          />
        )}
        <div className={`status-bar ${statusKind}`}>
          {statusKind === 'busy' && (
            <div className="thinking-dots" style={{ display: 'inline-flex', gap: 3, marginRight: 4 }}>
              <span style={{ width: 5, height: 5, borderRadius: '50%', background: 'var(--yellow)', display: 'inline-block', animation: 'bounce 1.2s infinite' }} />
              <span style={{ width: 5, height: 5, borderRadius: '50%', background: 'var(--yellow)', display: 'inline-block', animation: 'bounce 1.2s infinite', animationDelay: '0.2s' }} />
              <span style={{ width: 5, height: 5, borderRadius: '50%', background: 'var(--yellow)', display: 'inline-block', animation: 'bounce 1.2s infinite', animationDelay: '0.4s' }} />
            </div>
          )}
          {status}
          {!online && (
            <span style={{ marginLeft: 'auto', color: 'var(--red)', fontSize: 11 }}>
              ⚠ Backend not reachable — make sure uvicorn is running
            </span>
          )}
        </div>

        {/* tab bar */}
        <div style={{ display: 'flex', borderBottom: '0.5px solid #E2E0F0', background: '#FFFFFF', flexShrink: 0 }}>
          {(['chat', 'compare', 'excel', 'datev'] as const).map(tab => (
            <button
              key={tab}
              onClick={() => setMainTab(tab)}
              style={{
                padding: '7px 18px',
                fontSize: 12,
                fontWeight: mainTab === tab ? 600 : 400,
                color: mainTab === tab ? '#4A3F9F' : '#6B6B8A',
                background: 'none',
                border: 'none',
                borderBottom: mainTab === tab ? '2px solid #4A3F9F' : '2px solid transparent',
                cursor: 'pointer',
                fontFamily: 'var(--font)',
              }}
            >
              {tab === 'chat' ? '💬 Chat'
                : tab === 'compare' ? '⚖ Vergleich'
                : tab === 'excel' ? '📊 Excel/Zahlen'
                : '📤 DATEV-Export'}
            </button>
          ))}
        </div>

        {/* chat + document list side by side */}
        <div style={{ flex: 1, display: 'flex', flexDirection: 'row', overflow: 'hidden' }}>
          <div style={{ flex: 1, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
            {mainTab === 'chat' ? (
            <ChatPanel
              projectId={projectId}
              docCount={derivedDocCount}
              topK={topK}
              onTopKChange={setTopK}
              onStatus={handleStatus}
              mandantName={selectedMandant?.name ?? null}
              messages={messages}
              onMessagesChange={setMessages}
            />
            ) : mainTab === 'datev' ? (
            <DatevPanel
              projectId={selectedMandant ? projectId : null}
              mandantName={selectedMandant?.name ?? null}
              onStatus={handleStatus}
            />
            ) : mainTab === 'compare' ? (
            <ComparePanel
              projectId={projectId}
              documents={docsForCompare}
              onStatus={handleStatus}
            />
            ) : (
            <ExcelPanel
              projectId={projectId}
              onStatus={handleStatus}
              pendingWorkbook={pendingWorkbook}
              onPendingWorkbookConsumed={() => setPendingWorkbook(null)}
            />
            )}
          </div>
          {mainTab !== 'excel' && mainTab !== 'datev' && (
          <DocumentList
            projectId={selectedMandant ? projectId : null}
            documents={documents}
            onDelete={docId => void handleDeleteDocument(docId)}
          />
          )}
        </div>
      </main>

      {showExport && (
        <ExportPanel
          projectId={projectId}
          mandantName={selectedMandant?.name ?? null}
          onClose={() => setShowExport(false)}
        />
      )}
    </div>
    </VerticalConfigProvider>
  )
}
