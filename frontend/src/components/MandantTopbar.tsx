import { useVerticalConfig } from '../config/VerticalConfigContext'

interface Props {
  mandantName: string
  steuernummer: string
  lastActivity: string
  docCount: number
  fiscalYears: string
  onExportClick: () => void
}

const badgeBase: React.CSSProperties = {
  fontSize: 10,
  fontWeight: 500,
  padding: '3px 8px',
  borderRadius: 20,
}

export function MandantTopbar({ mandantName, steuernummer, lastActivity, docCount, fiscalYears, onExportClick }: Props) {
  const config = useVerticalConfig()
  if (!mandantName) return null

  return (
    <div style={{
      height: 52,
      background: '#FFFFFF',
      borderBottom: '0.5px solid #E2E0F0',
      padding: '0 20px',
      display: 'flex',
      alignItems: 'center',
      justifyContent: 'space-between',
      flexShrink: 0,
    }}>
      <div>
        <div style={{ fontSize: 15, fontWeight: 500, color: '#1A1A2E' }}>{mandantName}</div>
        <div style={{ fontSize: 11, color: '#6B6B8A' }}>{config.entityIdLabel} {steuernummer} · {lastActivity}</div>
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <span style={{ ...badgeBase, background: '#E8F5D6', color: '#3D6B0F' }}>
          {docCount} {config.metricCards[0]?.label ?? 'Dokumente'}
        </span>
        <span style={{ ...badgeBase, background: '#EAE8FF', color: '#4A3F9F' }}>
          {config.fiscalYearLabel} {fiscalYears}
        </span>
        <span
          onClick={onExportClick}
          style={{ ...badgeBase, background: '#FFF3DC', color: '#8A5C00', cursor: 'pointer' }}
        >
          Exportieren
        </span>
      </div>
    </div>
  )
}
