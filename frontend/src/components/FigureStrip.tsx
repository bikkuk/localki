import React, { useState } from 'react'
import { API } from '../lib/api'

interface Props {
  figures: string[]   // relative paths: "{project_id}/{document_id}/fig_{page}_{idx}.png"
}

export function FigureStrip({ figures }: Props) {
  const [enlarged, setEnlarged] = useState<string | null>(null)

  if (!figures.length) return null

  return (
    <>
      <div style={{
        display: 'flex',
        gap: 8,
        marginTop: 10,
        overflowX: 'auto',
        padding: '4px 0',
      }}>
        {figures.map((fp, i) => {
          const url = `${API}/figures/${fp}`
          return (
            <img
              key={i}
              src={url}
              alt={`Abbildung ${i + 1}`}
              onClick={() => setEnlarged(url)}
              style={{
                height: 96,
                width: 'auto',
                maxWidth: 160,
                objectFit: 'contain',
                border: '1px solid #E2E0F0',
                borderRadius: 6,
                background: '#FFFFFF',
                cursor: 'zoom-in',
                flexShrink: 0,
              }}
            />
          )
        })}
      </div>

      {enlarged && (
        <div
          onClick={() => setEnlarged(null)}
          style={{
            position: 'fixed',
            inset: 0,
            background: 'rgba(0,0,0,0.6)',
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            zIndex: 9999,
            cursor: 'zoom-out',
          }}
        >
          <img
            src={enlarged}
            alt="Abbildung vergrößert"
            style={{
              maxWidth: '90vw',
              maxHeight: '90vh',
              objectFit: 'contain',
              border: '2px solid #FFFFFF',
              borderRadius: 8,
              background: '#FFFFFF',
            }}
          />
        </div>
      )}
    </>
  )
}
