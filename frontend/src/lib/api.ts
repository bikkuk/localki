const BASE = (() => {
  if (typeof window !== 'undefined' && (window as any).electron) {
    // will be replaced at runtime after electron resolves backend url
    return 'http://127.0.0.1:8000'
  }
  return 'http://127.0.0.1:8000'
})()

export const API = BASE + '/api'

export interface Project {
  project_id: string
  name: string
  description: string
  created_at: string
}

export interface Document {
  document_id: string
  project_id: string
  filename: string
  source_path: string
  file_type: string
  tags: string[]
  chunk_count: number
  created_at: string
  client_id: string
  fiscal_year: string
  doc_category: string
  notes: string
}

export interface UploadMetadata {
  client_id?: string
  fiscal_year?: string
  doc_category?: string
  notes?: string
}

export interface ProjectSummary {
  project_id: string
  name: string
  description: string
  steuernummer: string
  created_at: string
  last_ingested_at?: string
  last_queried_at?: string
  doc_count: number
  error_count: number
}

export async function fetchProjectsSummary(): Promise<ProjectSummary[]> {
  const res = await fetch(`${API}/knowledge/projects/summary`)
  if (!res.ok) throw new Error('failed to load workspaces')
  return res.json()
}

export interface ChatSource {
  filename: string
  source_path: string
  score: number
  text: string
  page_number: number
  doc_category: string
  fiscal_year: string
  client_id: string
}

export interface ChatResponse {
  answer: string
  sources: ChatSource[]
}

// ── projects ──────────────────────────────────────────────────────────────────

export async function listProjects(): Promise<Project[]> {
  const res = await fetch(`${API}/knowledge/projects`)
  if (!res.ok) throw new Error('failed to list projects')
  return res.json()
}

export async function createProject(project_id: string, name: string, steuernummer?: string): Promise<Project> {
  const res = await fetch(`${API}/knowledge/projects`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ project_id, name, steuernummer: steuernummer ?? '' }),
  })
  if (!res.ok) throw new Error('failed to create project')
  return res.json()
}

export async function deleteProject(project_id: string): Promise<void> {
  const res = await fetch(`${API}/knowledge/projects/${project_id}`, { method: 'DELETE' })
  if (!res.ok) throw new Error('failed to delete project')
}

// ── knowledge ─────────────────────────────────────────────────────────────────

// Single upload channel: the backend classifies by file extension and
// delegates .xlsx/.xls to the Spreadsheet Evidence Engine instead of
// ingesting it as a document (PROJECT.md Task 1.5). `kind` tells the caller
// which happened so it can route the UI (document list vs. Excel/Zahlen tab)
// without re-deriving the classification client-side.
export type UploadResult =
  | ({ kind: 'document' } & Document)
  | ({ kind: 'spreadsheet' } & WorkbookIngestResult)

export async function uploadFile(projectId: string, file: File, meta?: UploadMetadata): Promise<UploadResult> {
  const form = new FormData()
  form.append('file', file)
  if (meta?.client_id)    form.append('client_id', meta.client_id)
  if (meta?.fiscal_year)  form.append('fiscal_year', meta.fiscal_year)
  if (meta?.doc_category) form.append('doc_category', meta.doc_category)
  if (meta?.notes)        form.append('notes', meta.notes)
  const res = await fetch(`${API}/knowledge/projects/${projectId}/upload`, {
    method: 'POST',
    body: form,
  })
  if (!res.ok) throw new Error(await res.text())
  return res.json()
}

export async function ingestFolder(projectId: string, folderPath: string, meta?: UploadMetadata) {
  const res = await fetch(`${API}/knowledge/ingest-folder`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      project_id: projectId,
      folder_path: folderPath,
      client_id: meta?.client_id ?? '',
      fiscal_year: meta?.fiscal_year ?? '',
      doc_category: meta?.doc_category ?? '',
      notes: meta?.notes ?? '',
    }),
  })
  if (!res.ok) throw new Error(await res.text())
  return res.json()
}

export async function watchFolder(projectId: string, folderPath: string) {
  const res = await fetch(`${API}/knowledge/watch-folder`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ project_id: projectId, folder_path: folderPath }),
  })
  if (!res.ok) throw new Error(await res.text())
  return res.json()
}

export async function listDocuments(projectId: string): Promise<Document[]> {
  const res = await fetch(`${API}/knowledge/projects/${projectId}/documents`)
  if (!res.ok) throw new Error(await res.text())
  return res.json()
}

export async function deleteDocument(projectId: string, documentId: string) {
  const res = await fetch(`${API}/knowledge/projects/${projectId}/documents/${documentId}`, {
    method: 'DELETE',
  })
  if (!res.ok) throw new Error(await res.text())
  return res.json()
}

export async function chatQuery(
  projectId: string,
  query: string,
  topK = 5,
): Promise<ChatResponse> {
  const res = await fetch(`${API}/knowledge/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ project_id: projectId, query, top_k: topK, stream: false }),
  })
  if (!res.ok) throw new Error(await res.text())
  return res.json()
}

export async function* chatStream(
  projectId: string,
  query: string,
  topK = 5,
  signal?: AbortSignal,
): AsyncGenerator<
  | { type: 'sources'; sources: ChatSource[] }
  | { type: 'token'; token: string }
  | { type: 'figures'; figures: string[] }
> {
  const res = await fetch(`${API}/knowledge/chat`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ project_id: projectId, query, top_k: topK, stream: true }),
    signal,
  })
  if (!res.ok) throw new Error(await res.text())

  const reader = res.body!.getReader()
  const decoder = new TextDecoder()
  let buffer = ''

  const PROTO_PREFIXES = ['__REWRITE__', '__MODE__', '__SOURCES__', '__FIGURES__'] as const

  // Split buffer on the first occurrence of a protocol prefix, yield pre-content as token
  function* flushTokenBefore(prefix: string): Generator<{ type: 'token'; token: string }> {
    const idx = buffer.indexOf(prefix)
    if (idx > 0) {
      yield { type: 'token', token: buffer.slice(0, idx) }
      buffer = buffer.slice(idx)
    }
  }

  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })

    // __FIGURES__ can appear mid-buffer (arrives after last token chunk)
    if (buffer.includes('__FIGURES__')) {
      yield* flushTokenBefore('__FIGURES__')
    }

    // Consume all complete protocol lines at the front of the buffer
    let stripped = true
    while (stripped) {
      stripped = false
      for (const prefix of PROTO_PREFIXES) {
        if (!buffer.startsWith(prefix)) continue
        const nl = buffer.indexOf('\n')
        if (nl === -1) break // incomplete line — wait for next read
        const line = buffer.slice(0, nl)
        buffer = buffer.slice(nl + 1)
        if (prefix === '__SOURCES__') {
          try { yield { type: 'sources', sources: JSON.parse(line.slice(prefix.length)) } } catch (_) {}
        } else if (prefix === '__FIGURES__') {
          try { yield { type: 'figures', figures: JSON.parse(line.slice(prefix.length)) } } catch (_) {}
        }
        stripped = true
        break
      }
    }

    // If buffer is mid-protocol-line, wait for more data before yielding
    if (PROTO_PREFIXES.some(p => buffer.startsWith(p))) continue

    if (buffer) {
      yield { type: 'token', token: buffer }
      buffer = ''
    }
  }
  if (buffer && !PROTO_PREFIXES.some(p => buffer.startsWith(p))) {
    yield { type: 'token', token: buffer }
  }
}

export async function getHealth() {
  const res = await fetch(`${API}/knowledge/health`)
  return res.ok ? res.json() : null
}

export async function exportProject(
  projectId: string,
  exportType: 'pdf' | 'docx' | 'session',
): Promise<{ success: boolean; filename?: string; error?: string }> {
  const format = exportType === 'pdf' ? 'pdf' : 'docx'
  const export_type = exportType === 'session' ? 'session' : 'answer'
  const res = await fetch(`${API}/knowledge/export`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      project_id: projectId,
      export_type,
      format,
      content: [],
      title: 'LocalKI Workstation Export',
      metadata: {},
    }),
  })
  if (!res.ok) {
    const err = await res.json().catch(() => ({}))
    return { success: false, error: err.detail ?? 'Export fehlgeschlagen' }
  }
  const blob = await res.blob()
  const disposition = res.headers.get('Content-Disposition') ?? ''
  const match = disposition.match(/filename="?([^"]+)"?/)
  const filename = match?.[1] ?? `export.${exportType}`
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.click()
  URL.revokeObjectURL(url)
  return { success: true, filename }
}

export async function* deviationStream(
  projectId: string,
  documentIdA: string,
  documentIdB: string,
  labelA: string,
  labelB: string,
): AsyncGenerator<{ type: 'header' | 'token'; value: string }> {
  const res = await fetch(`${API}/knowledge/detect-deviations`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      project_id: projectId,
      document_id_a: documentIdA,
      document_id_b: documentIdB,
      label_a: labelA,
      label_b: labelB,
      stream: true,
    }),
  })
  if (!res.ok) throw new Error('Abweichungsanalyse fehlgeschlagen')
  const reader = res.body!.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    buffer += decoder.decode(value, { stream: true })
    const lines = buffer.split('\n')
    buffer = lines.pop() ?? ''
    for (const line of lines) {
      if (line.startsWith('__DEVIATION_HEADER__')) {
        yield { type: 'header', value: line.slice(20) }
      } else if (line) {
        yield { type: 'token', value: line + '\n' }
      }
    }
  }
}

export interface WatchlistEntry {
  folder_path: string
  project_id: string
  label: string
  added_at?: string
}

export async function getWatchlist(): Promise<WatchlistEntry[]> {
  const res = await fetch(`${API}/knowledge/watchlist`)
  if (!res.ok) return []
  return res.json()
}

export async function addToWatchlist(entry: Omit<WatchlistEntry, 'added_at'>): Promise<{ status: string }> {
  const res = await fetch(`${API}/knowledge/watchlist`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(entry),
  })
  if (!res.ok) throw new Error(await res.text())
  return res.json()
}

export interface SessionEntry {
  id: string
  title: string
  created_at: string
  updated_at: string
  message_count: number
}

export async function createNewSession(mandantId: string): Promise<string> {
  const res = await fetch(`${API}/sessions/new`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mandant_id: mandantId }),
  })
  if (!res.ok) throw new Error('Neue Sitzung konnte nicht erstellt werden')
  const data = await res.json()
  return data.session_id
}

export async function listSessions(mandantId: string): Promise<SessionEntry[]> {
  try {
    const res = await fetch(`${API}/sessions/list/${mandantId}`)
    if (!res.ok) return []
    const data = await res.json()
    return data.sessions ?? []
  } catch (_) {
    return []
  }
}

export async function loadLastSession(mandantId: string): Promise<{ sessionId: string | null; messages: unknown[] }> {
  try {
    const res = await fetch(`${API}/sessions/load_last/${mandantId}`)
    if (!res.ok) return { sessionId: null, messages: [] }
    const data = await res.json()
    return { sessionId: data.session_id ?? null, messages: data.messages ?? [] }
  } catch (_) {
    return { sessionId: null, messages: [] }
  }
}

export async function loadSessionById(sessionId: string): Promise<unknown[]> {
  try {
    const res = await fetch(`${API}/sessions/load/${sessionId}`)
    if (!res.ok) return []
    const data = await res.json()
    return data.messages ?? []
  } catch (_) {
    return []
  }
}

export async function saveSession(sessionId: string, mandantId: string, messages: unknown[]): Promise<void> {
  try {
    await fetch(`${API}/sessions/save`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, mandant_id: mandantId, messages }),
    })
  } catch (_) {
    // best-effort
  }
}

export async function removeFromWatchlist(folder_path: string, project_id: string): Promise<void> {
  await fetch(`${API}/knowledge/watchlist?folder_path=${encodeURIComponent(folder_path)}&project_id=${encodeURIComponent(project_id)}`, {
    method: 'DELETE',
  })
}

export interface AuditEntry {
  ts: string
  project_id: string
  query: string
  source_count: number
}

export async function getAuditLog(projectId = '', limit = 50): Promise<AuditEntry[]> {
  const params = new URLSearchParams({ limit: String(limit) })
  if (projectId) params.set('project_id', projectId)
  const res = await fetch(`${API}/knowledge/audit-log?${params}`)
  if (!res.ok) return []
  return res.json()
}

export async function getContextCard(projectId: string): Promise<Record<string, string>> {
  const res = await fetch(`${API}/knowledge/projects/${projectId}/context-card`)
  if (!res.ok) return {}
  return res.json()
}

export async function updateContextCard(projectId: string, card: Record<string, string>): Promise<Record<string, string>> {
  const res = await fetch(`${API}/knowledge/projects/${projectId}/context-card`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ card }),
  })
  if (!res.ok) throw new Error('Failed to update context card')
  return res.json()
}

// ── Spreadsheet Evidence Engine (Excel/Zahlen) ────────────────────────────────

export interface SheetHealth {
  sheet_name: string
  ingest_status?: 'COMPLETE' | 'INCOMPLETE'
  ingest_status_reason?: string
  // 2.4 formula completeness: per-sheet formula capture state.
  formula_status?: 'COMPLETE' | 'PARTIAL' | 'NOT_LOADED'
  formula_status_reason?: string
  row_count_ingested: number
  structural_block_count: number
  confidence_min?: number | null
  confidence_max?: number | null
  flagged_fact_count: number
  skipped: boolean
}

export interface WorkbookIngestResult {
  workbook_id: string
  file_name: string
  sheets_processed: number
  total_rows: number
  total_chunks: number
  errors: string[]
  health_report: SheetHealth[]
  completeness: 'OK' | 'WITH_ERRORS' | 'EMPTY'
}

export interface WorkbookHealth {
  workbook_id: string
  sheets: SheetHealth[]
  warnings: string[]
}

export interface SpreadsheetEvidence {
  sheet: string
  cell_ref: string
  raw_value?: string | null
}

export interface SpreadsheetAnswer {
  status: 'VERIFIED' | 'AMBIGUOUS' | 'UNVERIFIED' | 'REFUSED'
  answer_de: string
  value?: number | null
  evidence: SpreadsheetEvidence[]
  warnings: string[]
  route_used?: string | null
  selected_sheet?: string | null
  sql?: string | null
}

export async function uploadWorkbook(projectId: string, file: File): Promise<WorkbookIngestResult> {
  const form = new FormData()
  form.append('file', file)
  const res = await fetch(`${API}/spreadsheet/projects/${encodeURIComponent(projectId)}/workbooks`, { method: 'POST', body: form })
  if (!res.ok) throw new Error(await res.text())
  return res.json()
}

export async function getWorkbookHealth(projectId: string, workbookId: string): Promise<WorkbookHealth> {
  const res = await fetch(`${API}/spreadsheet/projects/${encodeURIComponent(projectId)}/workbooks/${encodeURIComponent(workbookId)}/health`)
  if (!res.ok) throw new Error(await res.text())
  return res.json()
}

export async function querySpreadsheet(projectId: string, workbookId: string, questionDe: string): Promise<SpreadsheetAnswer> {
  const res = await fetch(`${API}/spreadsheet/projects/${encodeURIComponent(projectId)}/query`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ workbook_id: workbookId, question_de: questionDe }),
  })
  if (!res.ok) throw new Error(await res.text())
  return res.json()
}

// ── Structure Registry ────────────────────────────────────────────────────────

export interface StructureDetectionResult {
  action: 'auto_applied' | 'needs_confirmation' | 'new_template'
  match_score: number
  was_auto_matched: boolean
  template_id: string | null
  file_hash: string
  sheet_count: number
  needs_review_count: number
  proposal: unknown | null
}

export async function detectStructure(file: File, projectId: string): Promise<StructureDetectionResult> {
  const form = new FormData()
  form.append('file', file)
  form.append('project_id', projectId)
  const res = await fetch(`${API}/structure-registry/detect`, { method: 'POST', body: form })
  if (!res.ok) throw new Error(`Structure detection failed: ${res.status}`)
  return res.json()
}

export async function confirmStructure(payload: {
  action: 'confirmed' | 'rejected'
  file_hash: string
  file_path: string
  template_id?: string | null
  proposal?: unknown
  match_score?: number
  was_auto_matched?: boolean
  source_hint?: string
}): Promise<void> {
  const res = await fetch(`${API}/structure-registry/confirm`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  if (!res.ok) throw new Error(`Confirm failed: ${res.status}`)
}

// ── DATEV export (5.7a) ───────────────────────────────────────────────────────

export interface DatevProfile {
  beraternummer: string
  mandantennummer: string
  wirtschaftsjahr_beginn: string
  sachkontenlaenge: number
  kontenrahmen: string
  waehrung: string
}

export interface DatevProfileState extends Partial<DatevProfile> {
  vollstaendig: boolean
  hinweis_de?: string
}

export interface BelegFeld {
  name: string
  value_text: string
  value_num: number | null
  page_no: number
  bbox: number[]
  confidence: number
  rule: string
}

export interface Vorschlag {
  outcome: string
  value: string
  n: number
  text_de: string
  competing: Array<{ value: string; n: number }>
}

export interface DatevBeleg {
  document_id: string
  lieferant: string
  brutto_text: string
  belegdatum: string
  rechnungsnummer: string
  felder: BelegFeld[]
  vorschlaege: Record<string, Vorschlag>
  exportierbar: boolean
  grund_de: string
}

export interface DatevExportResult {
  datei: string | null
  zeilen: number
  ausgeschlossen: number
  bericht_de: string
}

export async function getDatevProfile(projectId: string): Promise<DatevProfileState> {
  const res = await fetch(`${API}/knowledge/projects/${projectId}/datev/profile`)
  if (!res.ok) throw new Error(`Profil konnte nicht geladen werden (${res.status})`)
  return res.json()
}

export async function saveDatevProfile(projectId: string, profile: DatevProfile): Promise<void> {
  const res = await fetch(`${API}/knowledge/projects/${projectId}/datev/profile`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(profile),
  })
  if (!res.ok) throw new Error(await detail(res))
}

export async function listDatevBelege(
  projectId: string, von: string, bis: string,
): Promise<{ belege: DatevBeleg[] }> {
  const res = await fetch(
    `${API}/knowledge/projects/${projectId}/datev/belege?von=${von}&bis=${bis}`)
  if (!res.ok) throw new Error(await detail(res))
  return res.json()
}

export async function exportDatevStapel(
  projectId: string, belegart: string, von: string, bis: string,
  documentIds?: string[],
): Promise<DatevExportResult> {
  const res = await fetch(`${API}/knowledge/projects/${projectId}/datev/export`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      belegart, von, bis,
      ...(documentIds ? { document_ids: documentIds } : {}),
    }),
  })
  if (!res.ok) throw new Error(await detail(res))
  return res.json()
}

export async function confirmLearnedValue(
  projectId: string, scope: string, keyRaw: string, value: string, sourceRef: string,
): Promise<void> {
  const res = await fetch(`${API}/knowledge/projects/${projectId}/learn/confirm`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ scope, key_raw: keyRaw, value, source_ref: sourceRef }),
  })
  if (!res.ok) throw new Error(await detail(res))
}

/** The pixels a figure was read from (5.3). Falls back to a 404 the panel handles. */
export function belegCropUrl(
  projectId: string, documentId: string, page: number, bbox: number[],
): string {
  return `${API}/harness/projects/${projectId}/documents/${encodeURIComponent(documentId)}`
    + `/crop?page=${page}&bbox=${bbox.join(',')}`
}

/** The backend speaks German in `detail`; showing the raw status instead would hide it. */
async function detail(res: Response): Promise<string> {
  try {
    const body = await res.json()
    if (typeof body?.detail === 'string') return body.detail
  } catch { /* fall through to the status */ }
  return `Die Anfrage ist fehlgeschlagen (${res.status}).`
}
