import { useState } from 'react'
import { exportProject } from '../lib/api'
import { useVerticalConfig } from '../config/VerticalConfigContext'

interface Props {
  projectId: string | null
  mandantName: string | null
  onClose: () => void
}

export function ExportPanel({ projectId, mandantName, onClose }: Props) {
  const config = useVerticalConfig()
  const [loading, setLoading] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  const exportCards = config.exportTypes.map((et, i) => ({
    type: (i === 2 ? 'session' : i === 1 ? 'docx' : 'pdf') as 'pdf' | 'docx' | 'session',
    label: et.label,
    desc: et.description.replace('{entity}', mandantName ?? config.entitySingular),
  }))

  const handleExport = async (exportType: 'pdf' | 'docx' | 'session') => {
    if (!projectId) {
      setError(`Kein${config.entitySingular === 'Mandant' ? 'en' : ''} ${config.entitySingular} ausgewählt`)
      return
    }
    setLoading(exportType)
    setError(null)
    const result = await exportProject(projectId, exportType)
    setLoading(null)
    if (!result.success) {
      setError(result.error ?? 'Export fehlgeschlagen')
    }
  }

  return (
    <div style={{
      position: 'fixed',
      top: 0,
      right: 0,
      height: '100vh',
      width: 360,
      background: '#FFFFFF',
      borderLeft: '0.5px solid #E2E0F0',
      boxShadow: '-4px 0 24px rgba(0,0,0,0.08)',
      display: 'flex',
      flexDirection: 'column',
      zIndex: 100,
    }}>
      {/* header */}
      <div style={{
        padding: 20,
        borderBottom: '0.5px solid #E2E0F0',
        display: 'flex',
        justifyContent: 'space-between',
        alignItems: 'center',
        flexShrink: 0,
      }}>
        <span style={{ fontSize: 15, fontWeight: 500, color: '#1A1A2E' }}>Exportieren</span>
        <span
          onClick={onClose}
          style={{ cursor: 'pointer', color: '#6B6B8A', fontSize: 16, lineHeight: 1 }}
        >
          ✕
        </span>
      </div>

      {/* body */}
      <div style={{ padding: 20, flex: 1, display: 'flex', flexDirection: 'column', gap: 16 }}>
        {exportCards.map(card => (
          <div
            key={card.type}
            onClick={() => void handleExport(card.type)}
            style={{
              border: '0.5px solid #E2E0F0',
              borderRadius: 8,
              padding: '14px 16px',
              cursor: loading ? 'default' : 'pointer',
              opacity: loading && loading !== card.type ? 0.5 : 1,
            }}
          >
            <div style={{ fontSize: 12, fontWeight: 500, color: '#1A1A2E' }}>
              {loading === card.type ? '...' : card.label}
            </div>
            <div style={{ fontSize: 10, color: '#6B6B8A', marginTop: 4 }}>{card.desc}</div>
          </div>
        ))}

        {error && (
          <div style={{ fontSize: 10, color: '#8A0000' }}>{error}</div>
        )}
      </div>

      {/* footer */}
      <div style={{
        padding: '16px 20px',
        borderTop: '0.5px solid #E2E0F0',
        fontSize: 10,
        color: '#9B9BAA',
        flexShrink: 0,
      }}>
        Exportdateien werden lokal gespeichert. Keine Daten verlassen dieses Gerät.
      </div>
    </div>
  )
}
