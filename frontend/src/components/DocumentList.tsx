import { useVerticalConfig } from '../config/VerticalConfigContext'
import type { StatusBadgeConfig } from '../config/verticalConfig'
import { categoryBadgeStyle } from '../lib/utils'

interface Doc {
  id: string
  filename: string
  doc_category: string
  fiscal_year: string
  status: string
  created_at: string
  file_modified_at?: string
}

interface Props {
  projectId: string | null
  documents: Doc[]
  onDelete: (docId: string) => void
}

function fmtDate(iso: string): string {
  if (!iso) return '—'
  const d = new Date(iso)
  const dd = String(d.getDate()).padStart(2, '0')
  const mm = String(d.getMonth() + 1).padStart(2, '0')
  const yyyy = d.getFullYear()
  return `${dd}.${mm}.${yyyy}`
}

function statusBadge(status: string, badges: StatusBadgeConfig): { bg: string; color: string; label: string } {
  if (status === 'indexed' || status === 'ok')
    return { bg: '#E8F5D6', color: '#3D6B0F', label: badges.indexed }
  if (status === 'pending' || status === 'processing')
    return { bg: '#EAE8FF', color: '#4A3F9F', label: badges.new }
  if (status === 'warning' || status === 'review')
    return { bg: '#FFF3DC', color: '#8A5C00', label: badges.review }
  return { bg: '#FFE8E8', color: '#8A0000', label: badges.error }
}

const badgeBase: React.CSSProperties = {
  fontSize: 9,
  padding: '2px 6px',
  borderRadius: 10,
}

export function DocumentList({ projectId, documents, onDelete }: Props) {
  const config = useVerticalConfig()
  const centered: React.CSSProperties = {
    flex: 1,
    display: 'flex',
    alignItems: 'center',
    justifyContent: 'center',
    fontSize: 12,
    color: '#9B9BAA',
  }

  return (
    <div style={{
      background: '#FFFFFF',
      borderLeft: '0.5px solid #E2E0F0',
      width: 300,
      flexShrink: 0,
      display: 'flex',
      flexDirection: 'column',
      height: '100%',
      overflow: 'hidden',
    }}>
      <div style={{ padding: '12px 16px', borderBottom: '0.5px solid #E2E0F0', flexShrink: 0 }}>
        <span style={{ fontSize: 13, fontWeight: 500, color: '#1A1A2E' }}>
          Dokumente
        </span>
        <span style={{ fontSize: 13, color: '#6B6B8A' }}> ({documents.length})</span>
      </div>

      {!projectId ? (
        <div style={centered}>Kein {config.entitySingular} ausgewählt</div>
      ) : documents.length === 0 ? (
        <div style={centered}>Keine Dokumente</div>
      ) : (
        <div style={{ flex: 1, overflowY: 'auto' }}>
          {documents.map(doc => (
            <div
              key={doc.id}
              style={{
                padding: '10px 16px',
                borderBottom: '0.5px solid #F0EFF8',
                display: 'flex',
                flexDirection: 'column',
                gap: 4,
              }}
            >
              <div style={{
                fontSize: 11,
                fontWeight: 500,
                color: '#1A1A2E',
                overflow: 'hidden',
                textOverflow: 'ellipsis',
                whiteSpace: 'nowrap',
              }}>
                {doc.filename}
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                {doc.doc_category && (
                  <span style={{ ...badgeBase, ...categoryBadgeStyle(doc.doc_category) }}>
                    {doc.doc_category}
                  </span>
                )}
                <span style={{ ...badgeBase, background: '#E8F5D6', color: '#3D6B0F' }}>
                  {doc.fiscal_year || '—'}
                </span>
                {(() => {
                  const { bg, color, label } = statusBadge(doc.status, config.statusBadges)
                  return (
                    <span style={{
                      fontSize: 9,
                      fontWeight: 500,
                      padding: '2px 6px',
                      borderRadius: 10,
                      whiteSpace: 'nowrap',
                      background: bg,
                      color,
                    }}>
                      {label}
                    </span>
                  )
                })()}
              </div>
              <div style={{ fontSize: 9, color: '#9B9BAA' }}>{fmtDate(doc.file_modified_at || doc.created_at)}</div>
              <button
                onClick={() => onDelete(doc.id)}
                style={{ alignSelf: 'flex-start', fontSize: 10, color: '#C0392B', background: 'none', border: 'none', cursor: 'pointer', padding: 0, marginTop: 2 }}
              >
                Löschen
              </button>
            </div>
          ))}
        </div>
      )}
      {documents.length > 5 && (
        <div
          onClick={() => alert(`Alle anzeigen — coming soon`)}
          style={{
            fontSize: 10,
            color: '#4A3F9F',
            cursor: 'pointer',
            padding: '10px 16px',
            borderTop: '0.5px solid #F0EFF8',
            flexShrink: 0,
          }}
        >
          Alle anzeigen ({documents.length})
        </div>
      )}
    </div>
  )
}
