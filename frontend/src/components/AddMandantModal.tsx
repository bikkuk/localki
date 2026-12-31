import { useState } from 'react'
import { createProject } from '../lib/api'
import { useVerticalConfig } from '../config/VerticalConfigContext'

interface Props {
  onClose: () => void
  onCreated: (projectId: string, name: string) => void
}

function slugify(name: string): string {
  return name.trim().toLowerCase().replace(/\s+/g, '-').replace(/[^a-z0-9-]/g, '')
}

export function AddMandantModal({ onClose, onCreated }: Props) {
  const config = useVerticalConfig()
  const [name, setName] = useState('')
  const [projectId, setProjectId] = useState('')
  const [steuernummer, setSteuernummer] = useState('')
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const handleNameChange = (value: string) => {
    setName(value)
    setProjectId(slugify(value))
  }

  const handleSubmit = async () => {
    if (!name.trim()) {
      setError(`Bitte einen ${config.entitySingular}namen eingeben.`)
      return
    }
    if (!projectId || !/^[a-z0-9-]+$/.test(projectId)) {
      setError('Projektkürzel darf nur Kleinbuchstaben, Ziffern und Bindestriche enthalten.')
      return
    }
    setError(null)
    setLoading(true)
    try {
      await createProject(projectId, name.trim(), steuernummer.trim())
      onCreated(projectId, name.trim())
      onClose()
    } catch {
      setError('Projekt konnte nicht erstellt werden')
      setLoading(false)
    }
  }

  const labelStyle: React.CSSProperties = {
    fontSize: 11,
    fontWeight: 500,
    color: '#6B6B8A',
    marginBottom: 4,
    display: 'block',
  }

  const inputStyle: React.CSSProperties = {
    width: '100%',
    padding: '8px 12px',
    border: '0.5px solid #E2E0F0',
    borderRadius: 6,
    fontSize: 12,
    color: '#1A1A2E',
    outline: 'none',
    boxSizing: 'border-box',
  }

  return (
    <div
      style={{
        position: 'fixed',
        inset: 0,
        background: 'rgba(0,0,0,0.3)',
        zIndex: 200,
        display: 'flex',
        alignItems: 'center',
        justifyContent: 'center',
      }}
      onClick={onClose}
    >
      <div
        style={{
          background: '#FFFFFF',
          borderRadius: 12,
          padding: 28,
          width: 400,
          display: 'flex',
          flexDirection: 'column',
          gap: 16,
        }}
        onClick={e => e.stopPropagation()}
      >
        <div style={{ fontSize: 15, fontWeight: 500, color: '#1A1A2E' }}>
          {config.addEntityLabel}
        </div>

        <div>
          <label style={labelStyle}>{config.entitySingular}name</label>
          <input
            style={inputStyle}
            type="text"
            placeholder="z.B. Müller GmbH"
            value={name}
            onChange={e => handleNameChange(e.target.value)}
            autoFocus
          />
        </div>

        <div>
          <label style={labelStyle}>Projektkürzel (ID)</label>
          <input
            style={inputStyle}
            type="text"
            placeholder="z.B. mueller-gmbh"
            value={projectId}
            onChange={e => setProjectId(e.target.value)}
          />
        </div>

        <div>
          <label style={labelStyle}>{config.entityIdLabel}</label>
          <input
            style={inputStyle}
            type="text"
            placeholder="z.B. 123/456/78900"
            value={steuernummer}
            onChange={e => setSteuernummer(e.target.value)}
          />
        </div>

        {error && (
          <div style={{ fontSize: 10, color: '#8A0000' }}>{error}</div>
        )}

        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
          <button
            onClick={onClose}
            style={{
              background: 'transparent',
              border: '0.5px solid #E2E0F0',
              borderRadius: 6,
              padding: '7px 16px',
              fontSize: 12,
              cursor: 'pointer',
            }}
          >
            Abbrechen
          </button>
          <button
            onClick={() => void handleSubmit()}
            disabled={loading}
            style={{
              background: '#4A3F9F',
              color: '#FFFFFF',
              border: 'none',
              borderRadius: 6,
              padding: '7px 16px',
              fontSize: 12,
              cursor: 'pointer',
              opacity: loading ? 0.5 : 1,
            }}
          >
            Erstellen
          </button>
        </div>
      </div>
    </div>
  )
}
