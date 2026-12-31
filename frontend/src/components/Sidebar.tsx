import { useEffect, useState, useRef } from 'react'
import {
  listDocuments, uploadFile, ingestFolder, watchFolder, deleteDocument, type Document,
  createProject, deleteProject, type UploadMetadata,
  fetchProjectsSummary, type ProjectSummary, getHealth,
  getWatchlist, addToWatchlist, removeFromWatchlist, type WatchlistEntry,
  getAuditLog, type AuditEntry,
  listSessions, type SessionEntry,
  getContextCard, updateContextCard,
  detectStructure, confirmStructure, type StructureDetectionResult,
  type WorkbookIngestResult,
} from '../lib/api'
import { AddMandantModal } from './AddMandantModal'
import { useVerticalConfig } from '../config/VerticalConfigContext'
import { getCategoryGroup } from '../lib/utils'

const DOC_CATEGORIES = [
  '', 'Tax / Accounting', 'Legal', 'HR / Admin', 'Other',
  'Bilanz', 'Jahresabschluss', 'Steuerbescheid', 'Umsatzsteuer', 'Betriebsprüfung',
  'Vertrag', 'Urteil', 'Beschluss', 'Vollmacht', 'Gutachten',
  'Arbeitsvertrag', 'Lohnabrechnung', 'Personalakte', 'Zeugnis', 'Krankmeldung',
  'Bericht', 'Forschung', 'Sonstiges',
]

const SENSITIVE_CATEGORIES = new Set([
  'Personalakte', 'Krankmeldung', 'Arztbrief', 'Patientendaten', 'Lohnabrechnung',
  'Arbeitsvertrag', 'Zeugnis', 'Betriebsprüfung',
])

const FILE_ICONS: Record<string, string> = {
  pdf: '📄', txt: '📝', md: '📋', docx: '📘',
  image: '🖼️', jpg: '🖼️', jpeg: '🖼️', png: '🖼️',
}


function slugify(name: string): string {
  return name.trim().toLowerCase().replace(/\s+/g, '-').replace(/[^a-z0-9-]/g, '')
}

function formatDate(iso: string): string {
  if (!iso) return ''
  const d = new Date(iso)
  return d.toLocaleDateString('de-DE', { day: '2-digit', month: '2-digit', year: 'numeric' })
}

interface Props {
  projectId: string
  sessionId: string | null
  sessionListVersion?: number
  onProjectIdChange: (id: string) => void
  onStatus: (msg: string, kind?: 'idle' | 'busy' | 'success' | 'error') => void
  onClearChat: () => void
  onMandantSelect: (m: { name: string, steuernummer: string, lastActivity: string, docCount: number, fiscalYears: string }) => void
  onDocumentsLoaded: (docs: Array<{ id: string, filename: string, doc_category: string, fiscal_year: string, status: string, created_at: string }>) => void
  onSessionSelect: (sessionId: string) => void
  onNewChat: () => void
  onSpreadsheetIngested?: (result: WorkbookIngestResult) => void
}

function getMandantDotColor(proj: ProjectSummary): string {
  if (proj.error_count > 0) return '#BA7517'
  const sevenDaysAgo = Date.now() - 7 * 24 * 60 * 60 * 1000
  const lastActivity = proj.last_ingested_at || proj.last_queried_at
  if (lastActivity && new Date(lastActivity).getTime() > sevenDaysAgo) return '#7F77DD'
  return '#639922'
}

function OllamaFooter({ status, modelName }: { status: 'online' | 'offline'; modelName: string }) {
  return (
    <div style={{
      padding: '10px 12px',
      borderTop: '0.5px solid #E2E0F0',
      display: 'flex',
      alignItems: 'center',
      gap: 6,
      flexShrink: 0,
    }}>
      <span style={{
        width: 7,
        height: 7,
        borderRadius: '50%',
        background: status === 'online' ? '#639922' : '#C0392B',
        flexShrink: 0,
      }} />
      <span style={{ fontSize: 10, color: '#6B6B8A' }}>
        {status === 'online' ? `Ollama · ${modelName}` : 'Ollama nicht erreichbar'}
      </span>
    </div>
  )
}

export function Sidebar({ projectId, sessionId, sessionListVersion, onProjectIdChange, onStatus, onClearChat, onMandantSelect, onDocumentsLoaded, onSessionSelect, onNewChat, onSpreadsheetIngested }: Props) {
  const config = useVerticalConfig()
  const [view, setView] = useState<'workspaces' | 'active' | 'settings'>('workspaces')
  const [summaries, setSummaries] = useState<ProjectSummary[]>([])
  const [docs, setDocs] = useState<Document[]>([])
  const [busy, setBusy] = useState(false)
  const [showNewProject, setShowNewProject] = useState(false)
  const [newProjectName, setNewProjectName] = useState('')
  const [pendingFile, setPendingFile] = useState<File | null>(null)
  const [pendingMeta, setPendingMeta] = useState<UploadMetadata>({})
  const [pendingFolder, setPendingFolder] = useState<string | null>(null)
  const [dsgvoModalOpen, setDsgvoModalOpen] = useState(false)
  const [pendingUpload, setPendingUpload] = useState<{ file: File; meta: UploadMetadata } | null>(null)
  const [ollamaStatus, setOllamaStatus] = useState<'online' | 'offline'>('offline')
  const [ollamaModel, setOllamaModel] = useState<string>('')
  const [showAddModal, setShowAddModal] = useState(false)
  const [sessions, setSessions] = useState<SessionEntry[]>([])
  const [contextCard, setContextCard] = useState<Record<string, string>>({})
  const [contextCardOpen, setContextCardOpen] = useState(false)
  const [addingFact, setAddingFact] = useState(false)
  const [newFactKey, setNewFactKey] = useState('')
  const [newFactValue, setNewFactValue] = useState('')
  const [structureBanner, setStructureBanner] = useState<(StructureDetectionResult & { filename: string }) | null>(null)
  const fileInputRef = useRef<HTMLInputElement>(null)

  const currentProjectName = summaries.find(s => s.project_id === projectId)?.name ?? projectId

  const loadSessionsList = async (pid = projectId) => {
    const list = await listSessions(pid)
    setSessions(list)
  }

  const loadProjects = async () => {
    try {
      let sums = await fetchProjectsSummary()
      if (sums.length === 0) {
        await createProject('default', 'Default')
        sums = await fetchProjectsSummary()
        onProjectIdChange('default')
      }
      setSummaries(sums)
    } catch {}
  }

  const refresh = async (pid = projectId) => {
    try {
      const d = await listDocuments(pid)
      setDocs(d)
      onDocumentsLoaded(d.map(doc => ({
        id: doc.document_id,
        filename: doc.filename,
        doc_category: doc.doc_category,
        fiscal_year: doc.fiscal_year,
        status: (doc as any).status ?? 'ok',
        created_at: doc.created_at,
      })))
    } catch {
      onDocumentsLoaded([])
    }
  }

  useEffect(() => { void loadProjects() }, [])
  useEffect(() => { if (view === 'active') void refresh() }, [projectId])
  useEffect(() => { if (view === 'active') void loadSessionsList() }, [projectId, sessionId, sessionListVersion, view])
  useEffect(() => {
    if (projectId && view === 'active') {
      getContextCard(projectId).then(setContextCard).catch(() => setContextCard({}))
    }
  }, [projectId, view])
  useEffect(() => {
    const check = async () => {
      try {
        const h = await getHealth()
        setOllamaStatus(h ? 'online' : 'offline')
        if (h?.models?.chat) setOllamaModel(h.models.chat)
      } catch {
        setOllamaStatus('offline')
      }
    }
    void check()
    const interval = setInterval(check, 30_000)
    return () => clearInterval(interval)
  }, [])

  const openWorkspace = (proj: ProjectSummary) => {
    onProjectIdChange(proj.project_id)
    setView('active')
    void refresh(proj.project_id)
    onClearChat()
  }

  const handleCreateProject = async () => {
    const name = newProjectName.trim()
    if (!name) return
    const pid = slugify(name) || `project-${Date.now()}`
    try {
      await createProject(pid, name)
      await loadProjects()
      onProjectIdChange(pid)
      setView('active')
      void refresh(pid)
      setNewProjectName('')
      setShowNewProject(false)
      onClearChat()
      onStatus(`✓ Workspace "${name}" erstellt`, 'success')
    } catch (e: any) {
      onStatus(`✗ ${e.message}`, 'error')
    }
  }

  const handleDeleteProject = async (proj: ProjectSummary, e: React.MouseEvent) => {
    e.stopPropagation()
    if (!confirm(`Workspace "${proj.name}" und alle Dokumente löschen?`)) return
    try {
      await deleteProject(proj.project_id)
      await loadProjects()
      if (projectId === proj.project_id) {
        setView('workspaces')
      }
      onStatus(`Workspace "${proj.name}" gelöscht`, 'success')
    } catch (e: any) {
      onStatus(`✗ ${e.message}`, 'error')
    }
  }

  const handleFileUpload = (file: File) => {
    setPendingFile(file)
    setPendingMeta({})
  }

  const executeUpload = async (file: File, meta: UploadMetadata) => {
    setBusy(true)
    onStatus(`Ingesting ${file.name}…`, 'busy')
    try {
      const res = await uploadFile(projectId, file, meta)
      if (res.kind === 'spreadsheet') {
        // Backend classified this as an Excel workbook and delegated it to
        // the Spreadsheet Evidence Engine — hand it to the Excel/Zahlen tab
        // instead of the document list (never a document, PROJECT.md 1.5).
        onSpreadsheetIngested?.(res)
        onStatus(`✓ „${res.file_name}" aufgenommen: ${res.sheets_processed} Blätter, ${res.total_rows} Zeilen`, 'success')
        return
      }
      await refresh()
      await loadProjects()
      onStatus(`✓ Ingested ${file.name}`, 'success')
    } catch (e: any) {
      onStatus(`✗ ${e.message}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const confirmUpload = async () => {
    if (!pendingFile) return
    const file = pendingFile
    const meta = pendingMeta
    setPendingFile(null)
    setPendingMeta({})
    if (SENSITIVE_CATEGORIES.has(meta.doc_category ?? '')) {
      setPendingUpload({ file, meta })
      setDsgvoModalOpen(true)
      return
    }
    await executeUpload(file, meta)
  }

  const handleDsgvoConfirm = async () => {
    setDsgvoModalOpen(false)
    if (pendingUpload) {
      const { file, meta } = pendingUpload
      setPendingUpload(null)
      await executeUpload(file, meta)
    }
  }

  const confirmFolderUpload = async () => {
    if (!pendingFolder) return
    const folderPath = pendingFolder
    const meta = pendingMeta
    setPendingFolder(null)
    setPendingMeta({})
    setBusy(true)
    onStatus(`Ingesting folder…`, 'busy')
    try {
      const result = await ingestFolder(projectId, folderPath, meta)
      await refresh()
      await loadProjects()
      onStatus(`✓ Ingested ${result.ingested} files (${result.errors} errors)`, 'success')
    } catch (e: any) {
      onStatus(`✗ ${e.message}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const handleFolderPick = async () => {
    const el = window as any
    const folderPath = el.electron?.selectFolder
      ? await el.electron.selectFolder()
      : prompt('Enter folder path to ingest:')
    if (!folderPath) return
    setPendingFolder(folderPath)
    setPendingMeta({})
  }

  const handleWatchFolder = async () => {
    const el = window as any
    const folderPath = el.electron?.selectFolder
      ? await el.electron.selectFolder()
      : prompt('Enter folder path to watch:')
    if (!folderPath) return
    setBusy(true)
    onStatus(`Setting up folder watch…`, 'busy')
    try {
      await watchFolder(projectId, folderPath)
      await refresh()
      onStatus(`✓ Watching ${folderPath}`, 'success')
    } catch (e: any) {
      onStatus(`✗ ${e.message}`, 'error')
    } finally {
      setBusy(false)
    }
  }

  const handleDelete = async (doc: Document) => {
    if (!confirm(`Delete ${doc.filename}?`)) return
    try {
      await deleteDocument(projectId, doc.document_id)
      setDocs(prev => prev.filter(d => d.document_id !== doc.document_id))
      onStatus(`Deleted ${doc.filename}`, 'success')
    } catch (e: any) {
      onStatus(`✗ ${e.message}`, 'error')
    }
  }

  const saveNewFact = async () => {
    const key = newFactKey.trim()
    const value = newFactValue.trim()
    if (!key || !value) return
    try {
      const updated = await updateContextCard(projectId, { ...contextCard, [key]: value })
      setContextCard(updated)
      setNewFactKey('')
      setNewFactValue('')
      setAddingFact(false)
    } catch {
      onStatus('✗ Fakt konnte nicht gespeichert werden', 'error')
    }
  }

  const onFileDrop = (e: React.DragEvent) => {
    e.preventDefault()
    const file = e.dataTransfer.files[0]
    if (file) void handleFileUpload(file)
  }

  // ── State A: Workspace list ──────────────────────────────────────────────
  if (view === 'workspaces') {
    return (
      <aside className="sidebar">
        <div className="workspace-list">
          <div className="workspace-header">
            <span className="workspace-title">Meine {config.entityPlural}</span>
            <button className="btn-new" onClick={() => setShowNewProject(v => !v)}>+ Neu</button>
          </div>

          {showNewProject && (
            <div className="new-project-form" style={{ marginBottom: 8 }}>
              <input
                className="project-input"
                placeholder={`${config.entitySingular} Name`}
                value={newProjectName}
                onChange={e => setNewProjectName(e.target.value)}
                onKeyDown={e => e.key === 'Enter' && void handleCreateProject()}
                autoFocus
              />
              <button className="btn primary small" onClick={() => void handleCreateProject()}>
                Erstellen
              </button>
            </div>
          )}

          <div style={{
            fontSize: 10,
            color: '#6B6B8A',
            textTransform: 'uppercase',
            letterSpacing: '0.5px',
            padding: '8px 12px 4px',
          }}>
            {config.entityPlural}
          </div>

          {summaries.map(proj => {
            const isActive = proj.project_id === projectId
            const dotColor = getMandantDotColor(proj)
            const lastActivity = proj.last_queried_at
              ? formatDate(proj.last_queried_at)
              : proj.last_ingested_at
                ? formatDate(proj.last_ingested_at)
                : '—'
            return (
              <div
                key={proj.project_id}
                onClick={() => {
                  openWorkspace(proj)
                  onMandantSelect({
                    name: proj.name,
                    steuernummer: proj.steuernummer || '—',
                    lastActivity,
                    docCount: proj.doc_count,
                    fiscalYears: '—',
                  })
                }}
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  padding: '8px 12px',
                  cursor: 'pointer',
                  borderRadius: 6,
                  background: isActive ? '#FFFFFF' : 'transparent',
                  fontWeight: isActive ? 500 : 400,
                  borderRight: isActive ? '2px solid #7F77DD' : '2px solid transparent',
                }}
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 7, minWidth: 0 }}>
                  <span style={{
                    width: 7,
                    height: 7,
                    borderRadius: '50%',
                    background: dotColor,
                    flexShrink: 0,
                  }} />
                  <span style={{
                    fontSize: 12,
                    color: '#1A1A2E',
                    overflow: 'hidden',
                    textOverflow: 'ellipsis',
                    whiteSpace: 'nowrap',
                  }}>
                    {proj.name}
                  </span>
                </div>
                <span style={{ fontSize: 10, color: '#6B6B8A', flexShrink: 0, marginLeft: 6 }}>
                  {proj.doc_count}
                </span>
              </div>
            )
          })}
        </div>

        <div style={{ padding: '8px 12px', display: 'flex', flexDirection: 'column', gap: 4, borderTop: '0.5px solid #E2E0F0' }}>
          <div
            onClick={() => setShowAddModal(true)}
            style={{ fontSize: 12, display: 'flex', alignItems: 'center', gap: 6, padding: '6px 8px', borderRadius: 6, cursor: 'pointer', color: '#4A3F9F' }}
          >
            <span>＋</span>
            <span>{config.addEntityLabel}</span>
          </div>
          <div
            onClick={() => setView('settings')}
            style={{ fontSize: 12, display: 'flex', alignItems: 'center', gap: 6, padding: '6px 8px', borderRadius: 6, cursor: 'pointer', color: '#6B6B8A' }}
          >
            <span>⚙</span>
            <span>Einstellungen</span>
          </div>
        </div>

        <OllamaFooter status={ollamaStatus} modelName={ollamaModel} />

        {showAddModal && (
          <AddMandantModal
            onClose={() => setShowAddModal(false)}
            onCreated={(id) => {
              setShowAddModal(false)
              onProjectIdChange(id)
              void loadProjects()
            }}
          />
        )}
      </aside>
    )
  }

  // ── State: Settings ──────────────────────────────────────────────────────
  if (view === 'settings') {
    return <SettingsView summaries={summaries} onBack={() => setView('workspaces')} />
  }

  // ── State B: Active workspace ────────────────────────────────────────────
  return (
    <aside className="sidebar">
      <div className="workspace-active-header">
        <button className="btn-back" onClick={() => { setView('workspaces'); void loadProjects() }}>
          ← Alle {config.entityPlural}
        </button>
        <div className="workspace-active-name">{currentProjectName}</div>
      </div>

      {/* Ingest controls */}
      <div className="ingest-controls">
        <input
          ref={fileInputRef}
          type="file"
          accept=".pdf,.txt,.xlsx,.xls,.pptx,.ppt,.md,.docx,.png,.jpg,.jpeg,.tiff,.bmp,.webp"
          style={{ display: 'none' }}
          onChange={e => {
            const f = e.target.files?.[0]
            if (f) { void handleFileUpload(f); e.target.value = '' }
          }}
        />
        <button className="btn primary" onClick={() => fileInputRef.current?.click()} disabled={busy}>
          ＋ Add File
        </button>
        <button className="btn" onClick={handleFolderPick} disabled={busy}>
          📁 Ingest Folder
        </button>
        <button className="btn" onClick={handleWatchFolder} disabled={busy}>
          👁 Watch Folder
        </button>
      </div>

      {/* Metadata form */}
      {(pendingFile || pendingFolder) && (
        <div className="metadata-form">
          <div className="metadata-form-title">
            {pendingFile ? `📄 ${pendingFile.name}` : `📁 ${pendingFolder}`}
          </div>
          <input
            className="project-input"
            placeholder="Client / Mandant"
            value={pendingMeta.client_id ?? ''}
            onChange={e => setPendingMeta(m => ({ ...m, client_id: e.target.value }))}
          />
          <input
            className="project-input"
            placeholder={config.fiscalYearLabel === 'Quartal' ? `${config.fiscalYearLabel} (z.B. Q1/2026)` : `${config.fiscalYearLabel} (z.B. 2024)`}
            value={pendingMeta.fiscal_year ?? ''}
            onChange={e => setPendingMeta(m => ({ ...m, fiscal_year: e.target.value }))}
          />
          <select
            className="project-input"
            value={pendingMeta.doc_category ?? ''}
            onChange={e => setPendingMeta(m => ({ ...m, doc_category: e.target.value }))}
          >
            {DOC_CATEGORIES.map(c => (
              <option key={c} value={c}>{c || '— Category —'}</option>
            ))}
          </select>
          <input
            className="project-input"
            placeholder="Notes (optional)"
            value={pendingMeta.notes ?? ''}
            onChange={e => setPendingMeta(m => ({ ...m, notes: e.target.value }))}
          />
          <div className="metadata-form-actions">
            <button className="btn primary small" onClick={() => pendingFile ? void confirmUpload() : void confirmFolderUpload()}>
              Upload
            </button>
            <button className="btn small" onClick={() => { setPendingFile(null); setPendingFolder(null) }}>
              Cancel
            </button>
          </div>
        </div>
      )}

      {/* Structure detection banner */}
      {structureBanner && (
        <div className={`structure-banner structure-banner--${structureBanner.action}`}>
          <div className="structure-banner-title">
            {structureBanner.action === 'auto_applied' && '✅ Struktur automatisch erkannt'}
            {structureBanner.action === 'needs_confirmation' && '🔍 Struktur erkannt – Bestätigung?'}
            {structureBanner.action === 'new_template' && '📊 Neue Tabellenstruktur erkannt'}
          </div>
          <div className="structure-banner-sub">
            {structureBanner.filename} · {structureBanner.sheet_count} Blatt
            {structureBanner.action === 'auto_applied' && ` · Score ${structureBanner.match_score.toFixed(2)}`}
            {structureBanner.needs_review_count > 0 && ` · ${structureBanner.needs_review_count} Spalten unbekannt`}
          </div>
          <div className="structure-banner-actions">
            {structureBanner.action !== 'auto_applied' && (
              <button
                className="btn primary small"
                onClick={async () => {
                  try {
                    await confirmStructure({
                      action: 'confirmed',
                      file_hash: structureBanner.file_hash,
                      file_path: structureBanner.filename,
                      template_id: structureBanner.template_id,
                      proposal: structureBanner.proposal,
                      match_score: structureBanner.match_score,
                      was_auto_matched: false,
                    })
                    onStatus('✓ Struktur gespeichert', 'success')
                  } catch {
                    onStatus('✗ Struktur konnte nicht gespeichert werden', 'error')
                  }
                  setStructureBanner(null)
                }}
              >
                Speichern
              </button>
            )}
            <button className="btn small" onClick={() => setStructureBanner(null)}>
              {structureBanner.action === 'auto_applied' ? 'OK' : 'Verwerfen'}
            </button>
          </div>
        </div>
      )}

      {/* Doc list */}
      <div
        className="doc-list"
        onDragOver={e => e.preventDefault()}
        onDrop={onFileDrop}
      >
        {docs.length === 0 ? (
          <div className="empty-state">
            <div>📂</div>
            <div>No documents yet</div>
            <div>Add files or ingest a folder</div>
          </div>
        ) : (
          docs.map(doc => (
            <div key={doc.document_id} className="doc-row">
              <span className="doc-icon">{FILE_ICONS[doc.file_type] ?? '📄'}</span>
              <span className="doc-name" title={doc.filename}>
                {doc.filename.length > 28 ? doc.filename.slice(0, 25) + '...' : doc.filename}
              </span>
              {doc.fiscal_year && (
                <span className="badge badge-year">{doc.fiscal_year}</span>
              )}
              {doc.doc_category && (
                <span className={`badge badge-cat badge-${getCategoryGroup(doc.doc_category)}`}>
                  {doc.doc_category}
                </span>
              )}
              <span
                className={`status-dot status-${(doc as any).status || 'ok'}`}
                title={(doc as any).error || (doc as any).status || 'ok'}
              />
              <span className="doc-date">
                {formatDate((doc as any).file_modified_at || doc.created_at)}
              </span>
              <button
                className="doc-delete"
                title="Dokument entfernen"
                onClick={() => void handleDelete(doc)}
              >✕</button>
            </div>
          ))
        )}
      </div>

      {/* Mandant-Kontext (P3-5) */}
      <div style={{ borderTop: '0.5px solid #E2E0F0', flexShrink: 0 }}>
        <div
          onClick={() => setContextCardOpen(o => !o)}
          style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '6px 12px 4px', cursor: 'pointer' }}
        >
          <span style={{ fontSize: 10, fontWeight: 600, color: '#6B6B8A', textTransform: 'uppercase', letterSpacing: '0.5px' }}>
            Mandant-Kontext
          </span>
          <span style={{ fontSize: 10, color: '#6B6B8A' }}>{contextCardOpen ? '▾' : '▸'}</span>
        </div>
        {contextCardOpen && (
          <div style={{ padding: '0 12px 8px' }}>
            {Object.keys(contextCard).length === 0 ? (
              <div style={{ fontSize: 11, color: '#9898AA', marginBottom: 6 }}>Keine Fakten hinterlegt.</div>
            ) : (
              Object.entries(contextCard).map(([k, v]) => (
                <div key={k} style={{ fontSize: 11, marginBottom: 5, lineHeight: 1.4 }}>
                  <span style={{ fontWeight: 600, color: '#4A3F9F' }}>{k}:</span>{' '}
                  <span style={{ color: '#1A1A2E' }}>{v}</span>
                </div>
              ))
            )}
            {addingFact ? (
              <div style={{ marginTop: 6 }}>
                <input
                  className="project-input"
                  placeholder="Schlüssel (z.B. hebesatz)"
                  value={newFactKey}
                  onChange={e => setNewFactKey(e.target.value)}
                  style={{ marginBottom: 4 }}
                  autoFocus
                />
                <input
                  className="project-input"
                  placeholder="Wert"
                  value={newFactValue}
                  onChange={e => setNewFactValue(e.target.value)}
                  onKeyDown={e => e.key === 'Enter' && void saveNewFact()}
                />
                <div style={{ display: 'flex', gap: 6, marginTop: 4 }}>
                  <button className="btn primary small" onClick={() => void saveNewFact()}>Speichern</button>
                  <button className="btn small" onClick={() => { setAddingFact(false); setNewFactKey(''); setNewFactValue('') }}>Abbrechen</button>
                </div>
              </div>
            ) : (
              <button
                onClick={() => setAddingFact(true)}
                style={{ fontSize: 11, color: '#4A3F9F', background: 'none', border: 'none', cursor: 'pointer', padding: '2px 0', fontFamily: 'var(--font)' }}
              >
                ＋ Fakt hinzufügen
              </button>
            )}
          </div>
        )}
      </div>

      {/* Chats section */}
      <div style={{ borderTop: '0.5px solid #E2E0F0', flexShrink: 0 }}>
        <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', padding: '6px 12px 4px' }}>
          <span style={{ fontSize: 10, fontWeight: 600, color: '#6B6B8A', textTransform: 'uppercase', letterSpacing: '0.5px' }}>
            Chats
          </span>
          <button
            onClick={onNewChat}
            style={{ fontSize: 11, color: '#4A3F9F', background: 'none', border: 'none', cursor: 'pointer', padding: '2px 4px', fontFamily: 'var(--font)', fontWeight: 500 }}
          >
            ＋ Neuer Chat
          </button>
        </div>
        <div style={{ maxHeight: 160, overflowY: 'auto' }}>
          {sessions.length === 0 ? (
            <div style={{ fontSize: 11, color: '#9898AA', padding: '2px 12px 8px' }}>Noch keine Chats</div>
          ) : (
            sessions.map(s => {
              const isActive = s.id === sessionId
              const title = s.title || '(Leerer Chat)'
              const date = formatDate(s.updated_at)
              return (
                <div
                  key={s.id}
                  onClick={() => onSessionSelect(s.id)}
                  style={{
                    padding: '5px 12px',
                    cursor: 'pointer',
                    background: isActive ? '#EEEDF8' : 'transparent',
                    borderLeft: isActive ? '2px solid #4A3F9F' : '2px solid transparent',
                  }}
                >
                  <div style={{ fontSize: 11, color: '#1A1A2E', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                    {title.length > 38 ? title.slice(0, 38) + '…' : title}
                  </div>
                  <div style={{ fontSize: 10, color: '#9898AA', marginTop: 1 }}>{date}</div>
                </div>
              )
            })
          )}
        </div>
      </div>

      <OllamaFooter status={ollamaStatus} modelName={ollamaModel} />

      {dsgvoModalOpen && pendingUpload && (
        <div className="modal-overlay">
          <div className="modal-box">
            <div className="modal-icon">🔒</div>
            <div className="modal-title">Personenbezogene Daten</div>
            <div className="modal-body">
              Dieses Dokument wurde als <strong>{pendingUpload.meta.doc_category}</strong> kategorisiert
              und kann personenbezogene Daten gemäß DSGVO Artikel 9 enthalten.
              <br /><br />
              Das Dokument wird <strong>ausschließlich lokal</strong> auf diesem Gerät gespeichert
              und nicht an externe Dienste übertragen.
              <br /><br />
              Bitte stelle sicher, dass du zur Verarbeitung dieser Daten berechtigt bist.
            </div>
            <div className="modal-actions">
              <button
                className="modal-btn-cancel"
                onClick={() => { setDsgvoModalOpen(false); setPendingUpload(null) }}
              >
                Abbrechen
              </button>
              <button className="modal-btn-confirm" onClick={() => void handleDsgvoConfirm()}>
                Verstanden — Lokal speichern
              </button>
            </div>
          </div>
        </div>
      )}
    </aside>
  )
}

// ── Settings view ─────────────────────────────────────────────────────────────

function SettingsView({ summaries, onBack }: { summaries: ProjectSummary[], onBack: () => void }) {
  const [watchlist, setWatchlist] = useState<WatchlistEntry[]>([])
  const [watcherPid, setWatcherPid] = useState<number | null>(null)
  const [busy, setBusy] = useState(false)
  const [auditLog, setAuditLog] = useState<AuditEntry[]>([])

  const reload = async () => {
    const list = await getWatchlist()
    setWatchlist(list)
  }

  useEffect(() => { void reload() }, [])
  useEffect(() => {
    getAuditLog('', 50).then(setAuditLog)
  }, [])

  const handleAddFolder = async () => {
    const el = window as any
    const folderPath = el.electron?.selectFolder
      ? await el.electron.selectFolder()
      : prompt('Enter folder path to watch:')
    if (!folderPath) return

    const projectId = prompt('Enter project ID to map this folder to:') ?? ''
    if (!projectId.trim()) return

    setBusy(true)
    try {
      await addToWatchlist({ folder_path: folderPath, project_id: projectId.trim(), label: '' })
      await reload()
    } catch (e: any) {
      alert(`Fehler: ${e.message}`)
    } finally {
      setBusy(false)
    }
  }

  const handleRemove = async (entry: WatchlistEntry) => {
    await removeFromWatchlist(entry.folder_path, entry.project_id)
    await reload()
  }

  const handleStartWatcher = async () => {
    const el = window as any
    if (!el.electron?.startWatcher) { alert('Electron IPC nicht verfügbar.'); return }
    const result = await el.electron.startWatcher()
    if (result?.pid) setWatcherPid(result.pid)
  }

  const handleStopWatcher = async () => {
    if (watcherPid === null) return
    const el = window as any
    await el.electron?.stopWatcher(watcherPid)
    setWatcherPid(null)
  }

  return (
    <aside className="sidebar">
      <div className="workspace-active-header">
        <button className="btn-back" onClick={onBack}>← Zurück</button>
        <div className="workspace-active-name">Einstellungen</div>
      </div>

      <div style={{ padding: '12px 14px', flex: 1, overflowY: 'auto' }}>
        <div style={{ fontSize: 11, fontWeight: 600, color: '#6B6B8A', textTransform: 'uppercase', letterSpacing: '0.5px', marginBottom: 8 }}>
          Ordner-Watcher
        </div>

        <div style={{ display: 'flex', gap: 8, marginBottom: 12 }}>
          {watcherPid === null ? (
            <button className="btn primary small" onClick={() => void handleStartWatcher()}>
              ▶ Watcher starten
            </button>
          ) : (
            <button className="btn small" onClick={() => void handleStopWatcher()}>
              ■ Watcher stoppen (PID {watcherPid})
            </button>
          )}
          <span style={{ fontSize: 10, color: watcherPid ? '#639922' : '#6B6B8A', alignSelf: 'center' }}>
            {watcherPid ? 'Läuft' : 'Gestoppt'}
          </span>
        </div>

        <div style={{ fontSize: 11, fontWeight: 600, color: '#6B6B8A', textTransform: 'uppercase', letterSpacing: '0.5px', marginBottom: 6 }}>
          Überwachte Ordner
        </div>

        {watchlist.length === 0 ? (
          <div style={{ fontSize: 12, color: '#6B6B8A', marginBottom: 10 }}>
            Keine Ordner konfiguriert.
          </div>
        ) : (
          watchlist.map((entry, i) => (
            <div key={i} style={{ background: '#F4F3FB', borderRadius: 6, padding: '8px 10px', marginBottom: 6, fontSize: 11 }}>
              <div style={{ color: '#1A1A2E', wordBreak: 'break-all' }}>{entry.label || entry.folder_path}</div>
              <div style={{ color: '#6B6B8A', marginTop: 2 }}>→ {entry.project_id}</div>
              <button
                onClick={() => void handleRemove(entry)}
                style={{ marginTop: 4, fontSize: 10, color: '#C0392B', background: 'none', border: 'none', cursor: 'pointer', padding: 0 }}
              >
                Entfernen
              </button>
            </div>
          ))
        )}

        <button className="btn small" disabled={busy} onClick={() => void handleAddFolder()} style={{ marginTop: 4 }}>
          + Ordner hinzufügen
        </button>

        <div style={{ marginTop: 20, fontSize: 11, fontWeight: 600, color: '#6B6B8A', textTransform: 'uppercase', letterSpacing: '0.5px', marginBottom: 8 }}>
          Audit-Log (letzte 50)
        </div>

        {auditLog.length === 0 ? (
          <div style={{ fontSize: 12, color: '#6B6B8A' }}>Keine Einträge.</div>
        ) : (
          [...auditLog].reverse().map((entry, i) => (
            <div key={i} style={{ background: '#F4F3FB', borderRadius: 6, padding: '7px 10px', marginBottom: 5, fontSize: 11 }}>
              <div style={{ color: '#1A1A2E', fontStyle: 'italic', wordBreak: 'break-word' }}>„{entry.query}"</div>
              <div style={{ color: '#6B6B8A', marginTop: 2 }}>
                {entry.project_id} · {entry.source_count} Quellen · {new Date(entry.ts).toLocaleString('de-DE')}
              </div>
            </div>
          ))
        )}

        <button className="btn small" onClick={() => getAuditLog('', 50).then(setAuditLog)} style={{ marginTop: 6 }}>
          ↻ Aktualisieren
        </button>
      </div>
    </aside>
  )
}
