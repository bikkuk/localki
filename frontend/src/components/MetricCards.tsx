import { useVerticalConfig } from '../config/VerticalConfigContext'

interface Props {
  docCount: number
  lastImport: string
  fiscalYears: string
  openHints: number
}

const labelStyle: React.CSSProperties = {
  fontSize: 10,
  fontWeight: 500,
  color: '#6B6B8A',
  textTransform: 'uppercase',
  letterSpacing: '0.5px',
  marginBottom: 4,
}

const valueStyle: React.CSSProperties = {
  fontSize: 22,
  fontWeight: 600,
  color: '#1A1A2E',
  lineHeight: 1.2,
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
}

const subValueStyle: React.CSSProperties = {
  fontSize: 10,
  color: '#6B6B8A',
  marginTop: 2,
  overflow: 'hidden',
  textOverflow: 'ellipsis',
  whiteSpace: 'nowrap',
}

const cardStyle: React.CSSProperties = {
  background: '#FFFFFF',
  border: '0.5px solid #E2E0F0',
  borderRadius: 8,
  padding: '12px 16px',
  minWidth: 0,
}

export function MetricCards({ docCount, lastImport, fiscalYears, openHints }: Props) {
  const config = useVerticalConfig()
  const cards = config.metricCards
  const [importFile, importTime] = lastImport.includes(' · ')
    ? lastImport.split(' · ')
    : [lastImport, '']

  return (
    <div style={{
      display: 'grid',
      gridTemplateColumns: 'repeat(4, 1fr)',
      gap: 12,
      padding: '16px 20px',
      flexShrink: 0,
    }}>
      <div style={cardStyle}>
        <div style={labelStyle}>{cards[0]?.label ?? 'Dokumente'}</div>
        <div style={valueStyle}>{docCount}</div>
      </div>

      <div style={cardStyle}>
        <div style={labelStyle}>{cards[1]?.label ?? 'Letzter Import'}</div>
        <div style={valueStyle}>{importFile}</div>
        {importTime && <div style={subValueStyle}>{importTime}</div>}
      </div>

      <div style={cardStyle}>
        <div style={labelStyle}>{cards[2]?.label ?? 'Abgedeckte Jahre'}</div>
        <div style={{ ...valueStyle, fontSize: fiscalYears.length > 12 ? 14 : 22 }}>{fiscalYears}</div>
      </div>

      <div style={cardStyle}>
        <div style={labelStyle}>{cards[3]?.label ?? 'Offene Hinweise'}</div>
        <div style={{ ...valueStyle, color: openHints > 0 ? '#BA7517' : '#1A1A2E' }}>{openHints}</div>
      </div>
    </div>
  )
}
