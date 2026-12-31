import React, { useEffect, useRef, useState } from 'react'
import { chatStream, type ChatSource, API } from '../lib/api'
import { useVerticalConfig } from '../config/VerticalConfigContext'
import { FigureStrip } from './FigureStrip'

export interface Message {
  id: string
  role: 'user' | 'assistant'
  content: string
  sources?: ChatSource[]
  figures?: string[]
  streaming?: boolean
  feedback?: 'up' | 'down'
}

interface Props {
  projectId: string
  docCount: number
  topK: number
  onTopKChange: (v: number) => void
  onStatus: (msg: string, kind?: 'idle' | 'busy' | 'success' | 'error') => void
  mandantName: string | null
  messages: Message[]
  onMessagesChange: React.Dispatch<React.SetStateAction<Message[]>>
}

function getFileIcon(filename: string): string {
  const ext = filename.split('.').pop()?.toLowerCase() ?? ''
  const icons: Record<string, string> = { pdf: '📄', txt: '📝', md: '📋', docx: '📘', png: '🖼️', jpg: '🖼️', jpeg: '🖼️' }
  return icons[ext] ?? '📄'
}

function isSepRow(line: string): boolean {
  return line.trim().replace(/^\||\|$/g, '').split('|').every(c => /^[\s\-:]+$/.test(c))
}

function renderMessageContent(text: string) {
  const lines = text.split('\n')
  const nodes: JSX.Element[] = []
  let i = 0
  let key = 0

  while (i < lines.length) {
    if (lines[i].trimStart().startsWith('|')) {
      const tableLines: string[] = []
      while (i < lines.length && lines[i].trimStart().startsWith('|')) {
        tableLines.push(lines[i])
        i++
      }
      const dataRows = tableLines
        .filter(l => !isSepRow(l))
        .map(l => l.trim().replace(/^\||\|$/g, '').split('|').map(c => c.trim()))
      if (dataRows.length > 0) {
        const [header, ...body] = dataRows
        nodes.push(
          <table key={key++} style={{ borderCollapse: 'collapse', width: '100%', marginBottom: 8, fontSize: 12, overflowX: 'auto', display: 'block' }}>
            <thead>
              <tr>
                {header.map((c, j) => (
                  <th key={j} style={{ border: '1px solid #C5C0F0', padding: '4px 8px', background: '#EAE8FF', textAlign: 'left', fontWeight: 600, whiteSpace: 'nowrap' }}>{c}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {body.map((row, ri) => (
                <tr key={ri}>
                  {row.map((c, ci) => (
                    <td key={ci} style={{ border: '1px solid #E2E0F0', padding: '4px 8px', verticalAlign: 'top' }}>{c}</td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        )
      }
    } else {
      const textLines: string[] = []
      while (i < lines.length && !lines[i].trimStart().startsWith('|')) {
        textLines.push(lines[i])
        i++
      }
      const chunk = textLines.join('\n').trimEnd()
      if (chunk.trim()) {
        nodes.push(<span key={key++} style={{ whiteSpace: 'pre-wrap', wordBreak: 'break-word', display: 'block' }}>{chunk}</span>)
      }
    }
  }

  return <>{nodes}</>
}

export function ChatPanel({ projectId, docCount, topK, onTopKChange, onStatus, mandantName, messages, onMessagesChange }: Props) {
  const config = useVerticalConfig()
  const [input, setInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [activeSource, setActiveSource] = useState<ChatSource | null>(null)
  const bottomRef = useRef<HTMLDivElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const abortRef = useRef<AbortController | null>(null)

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [messages])

  const sendQuery = async (query: string) => {
    if (!query || busy) return

    const userMsg: Message = { id: crypto.randomUUID(), role: 'user', content: query }
    const assistantId = crypto.randomUUID()
    const assistantMsg: Message = { id: assistantId, role: 'assistant', content: '', streaming: true }

    abortRef.current = new AbortController()
    onMessagesChange(prev => [...prev, userMsg, assistantMsg])
    setInput('')
    setBusy(true)
    onStatus('Thinking…', 'busy')

    let sources: ChatSource[] = []
    let fullText = ''

    try {
      for await (const chunk of chatStream(projectId, query, topK, abortRef.current.signal)) {
        if (chunk.type === 'sources') {
          sources = chunk.sources
          onMessagesChange(prev => prev.map(m =>
            m.id === assistantId ? { ...m, sources } : m
          ))
        } else if (chunk.type === 'figures') {
          onMessagesChange(prev => prev.map(m =>
            m.id === assistantId ? { ...m, figures: chunk.figures } : m
          ))
        } else {
          fullText += chunk.token
          onMessagesChange(prev => prev.map(m =>
            m.id === assistantId ? { ...m, content: fullText } : m
          ))
        }
      }
      onMessagesChange(prev => prev.map(m =>
        m.id === assistantId ? { ...m, streaming: false } : m
      ))
      onStatus(sources.length > 0
        ? `✓ Answer from ${sources.length} source${sources.length > 1 ? 's' : ''}`
        : '✓ Done (no sources matched)',
        'success')
    } catch (e: any) {
      if (e.name === 'AbortError') {
        onMessagesChange(prev => prev.map(m =>
          m.id === assistantId ? { ...m, streaming: false } : m
        ))
        onStatus('■ Gestoppt', 'idle')
      } else {
        onMessagesChange(prev => prev.map(m =>
          m.id === assistantId
            ? { ...m, content: `Error: ${e.message}`, streaming: false }
            : m
        ))
        onStatus(`✗ ${e.message}`, 'error')
      }
    } finally {
      setBusy(false)
      abortRef.current = null
    }
  }

  const send = () => sendQuery(input.trim())

  const exportAnswer = async (msg: Message, fmt: 'pdf' | 'docx') => {
    const msgIndex = messages.findIndex(m => m.id === msg.id)
    const preceding = msgIndex > 0 && messages[msgIndex - 1].role === 'user'
      ? [{ role: 'user', text: messages[msgIndex - 1].content, sources: [] }]
      : []
    const payload = {
      export_type: 'answer',
      format: fmt,
      title: `RAG Export — ${new Date().toLocaleDateString('de-DE')}`,
      project_id: projectId,
      content: [...preceding, { role: 'assistant', text: msg.content, sources: msg.sources ?? [] }],
      metadata: {},
    }
    try {
      onStatus('Exporting…', 'busy')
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
        const result = await el.electron.saveFile(Array.from(new Uint8Array(bytes)), fmt === 'pdf' ? 'export.pdf' : 'export.docx')
        if (result?.saved) onStatus(`✓ Gespeichert: ${result.path}`, 'success')
        else onStatus('Export abgebrochen', 'idle')
      } else {
        const url = URL.createObjectURL(blob)
        const a = document.createElement('a')
        a.href = url
        a.download = fmt === 'pdf' ? 'export.pdf' : 'export.docx'
        a.click()
        onStatus('✓ Export heruntergeladen', 'success')
      }
    } catch (e: any) {
      onStatus(`✗ Export fehlgeschlagen: ${e.message}`, 'error')
    }
  }

  const submitFeedback = async (msg: Message, vote: 'up' | 'down') => {
    const msgIndex = messages.findIndex(m => m.id === msg.id)
    const question = msgIndex > 0 && messages[msgIndex - 1].role === 'user'
      ? messages[msgIndex - 1].content
      : ''
    onMessagesChange(prev => prev.map(m => m.id === msg.id ? { ...m, feedback: vote } : m))
    try {
      await fetch(`${API}/feedback`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ mandant_id: projectId, question, answer: msg.content, feedback: vote }),
      })
    } catch (_) {
      // best-effort
    }
  }

  const onKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' && (e.ctrlKey || e.metaKey)) {
      e.preventDefault()
      void send()
    }
  }

  return (
    <>
      {/* panel header */}
      <div style={{ padding: '10px 20px', borderBottom: '0.5px solid #E2E0F0', background: '#FFFFFF', flexShrink: 0 }}>
        <span style={{ fontSize: 13, fontWeight: 500, color: '#1A1A2E' }}>
          Frage stellen{mandantName ? ` — ${mandantName}` : ''}
        </span>
      </div>

      {/* quick-action pills */}
      <div style={{ display: 'flex', gap: 8, padding: '10px 20px', flexWrap: 'wrap', background: '#F4F3FB', flexShrink: 0 }}>
        {config.quickActions.map(action => {
          const year = new Date().getFullYear()
          const resolved = action
            .replace(/\{year-1\}/g, String(year - 1))
            .replace(/\{year\}/g, String(year))
            .replace(/\{mandant\}/g, mandantName ?? config.entitySingular)
          return (
          <button
            key={action}
            onClick={() => void sendQuery(resolved)}
            style={{
              background: '#FFFFFF',
              border: '0.5px solid #E2E0F0',
              borderRadius: 20,
              fontSize: 11,
              color: '#6B6B8A',
              padding: '4px 12px',
              cursor: 'pointer',
            }}
          >
            {resolved}
          </button>
          )
        })}
      </div>

      {/* top-k slider */}
      <div className="topk-row">
        <label>Sources</label>
        <input
          type="range" min={1} max={15} value={topK}
          onChange={e => onTopKChange(Number(e.target.value))}
        />
        <span>{topK}</span>
        <span style={{ marginLeft: 'auto', fontSize: 11, color: 'var(--text3)' }}>
          {docCount} doc{docCount !== 1 ? 's' : ''} indexed
        </span>
      </div>

      {/* messages */}
      <div className="chat-area">
        {messages.length === 0 ? (
          <div className="no-messages">
            <div className="big-icon">🔍</div>
            <p>{config.chatPlaceholder.replace('{entity}', mandantName ?? config.entitySingular)}</p>
            <p style={{ fontSize: 12, color: 'var(--text3)' }}>
              {docCount === 0
                ? config.noResultsMessage.replace('{entity}', mandantName ?? config.entitySingular)
                : `${docCount} ${config.entitySingular === 'Mandant' ? 'Dokumente' : 'Dokumente'} bereit`}
            </p>
          </div>
        ) : null}

        {messages.map(msg => (
          <div key={msg.id} className={`message ${msg.role}`}>
            <div className="message-label">
              {msg.role === 'user' ? 'You' : 'RAG Assistant'}
            </div>
            <div className="message-bubble">
              {renderMessageContent(msg.content)}
              {msg.streaming && msg.content === '' && (
                <span className="thinking-dots">
                  <span /><span /><span />
                </span>
              )}
            </div>
            {msg.figures && msg.figures.length > 0 && (
              <FigureStrip figures={msg.figures} />
            )}
            {msg.sources && msg.sources.length > 0 && (
              <div style={{ display: 'flex', flexWrap: 'wrap', marginTop: 6 }}>
                {msg.sources.map((src, i) => {
                  const page = src.page_number != null && src.page_number >= 0 ? src.page_number : null
                  return (
                    <span
                      key={i}
                      onClick={() => setActiveSource(src)}
                      style={{
                        display: 'inline-flex',
                        alignItems: 'center',
                        gap: 4,
                        background: '#EAE8FF',
                        border: '0.5px solid #C5C0F0',
                        borderRadius: 20,
                        padding: '3px 10px',
                        fontSize: 10,
                        color: '#4A3F9F',
                        cursor: 'pointer',
                        marginRight: 6,
                        marginTop: 4,
                      }}
                    >
                      📄 {src.filename}{page !== null ? ` · S.${page}` : ''}
                    </span>
                  )
                })}
              </div>
            )}
            {msg.role === 'assistant' && !msg.streaming && (
              <>
                <div className="export-row">
                  <button className="export-btn" onClick={() => void exportAnswer(msg, 'pdf')}>↓ PDF</button>
                  <button className="export-btn" onClick={() => void exportAnswer(msg, 'docx')}>↓ Word</button>
                </div>
                <div className="feedback-row">
                  <button
                    className={`feedback-btn${msg.feedback === 'up' ? ' feedback-active' : ''}`}
                    disabled={!!msg.feedback}
                    onClick={() => void submitFeedback(msg, 'up')}
                  >👍</button>
                  <button
                    className={`feedback-btn${msg.feedback === 'down' ? ' feedback-active' : ''}`}
                    disabled={!!msg.feedback}
                    onClick={() => void submitFeedback(msg, 'down')}
                  >👎</button>
                </div>
              </>
            )}
          </div>
        ))}

        {busy && messages[messages.length - 1]?.role === 'assistant' && messages[messages.length - 1]?.content === '' && (
          <div className="thinking">
            <div className="thinking-dots"><span /><span /><span /></div>
            Retrieving context and generating answer…
          </div>
        )}

        <div ref={bottomRef} />
      </div>

      {/* source detail panel */}
      {activeSource && (
        <div className="source-panel" onClick={() => setActiveSource(null)}>
          <div className="source-panel-inner" onClick={e => e.stopPropagation()}>
            <button className="source-panel-close" onClick={() => setActiveSource(null)}>✕</button>
            <div className="source-panel-title">{getFileIcon(activeSource.filename)} {activeSource.filename}</div>
            {activeSource.source_path && (
              <button
                className="open-original-btn"
                onClick={async () => {
                  const result = await (window as any).electron?.openSourceFile(
                    activeSource.source_path,
                    activeSource.page_number
                  )
                  if (result && !result.success) alert(result.error || 'Datei konnte nicht geöffnet werden.')
                }}
              >
                📂 Original öffnen
                {activeSource.page_number >= 0 && (
                  <span className="open-original-page"> (Seite {activeSource.page_number})</span>
                )}
              </button>
            )}
            {activeSource.doc_category && (
              <div className="source-panel-meta">{activeSource.doc_category}</div>
            )}
            {activeSource.fiscal_year && (
              <div className="source-panel-meta">Geschäftsjahr: {activeSource.fiscal_year}</div>
            )}
            {activeSource.client_id && (
              <div className="source-panel-meta">Mandant: {activeSource.client_id}</div>
            )}
            {activeSource.page_number >= 0 && (
              <div className="source-panel-meta">Seite {activeSource.page_number}</div>
            )}
            <div className="source-panel-score">
              Relevanz: {(activeSource.score * 100).toFixed(0)}%
            </div>
            <div className="source-panel-text">{activeSource.text}</div>
          </div>
        </div>
      )}

      {/* input */}
      <div className="chat-input-row">
        <textarea
          ref={textareaRef}
          className="chat-input"
          placeholder={docCount === 0
            ? `${config.entitySingular} Dokumente zuerst hinzufügen…`
            : config.chatPlaceholder.replace('{entity}', mandantName ?? config.entitySingular)}
          value={input}
          onChange={e => setInput(e.target.value)}
          onKeyDown={onKeyDown}
          rows={1}
          disabled={busy}
        />
        {busy && (
          <button className="stop-btn" onClick={() => abortRef.current?.abort()}>
            ■ Stop
          </button>
        )}
        <button className="send-btn" onClick={() => void send()} disabled={busy || !input.trim()}>
          ➤
        </button>
      </div>
    </>
  )
}
