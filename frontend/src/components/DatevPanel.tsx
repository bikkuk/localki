import { useCallback, useEffect, useState } from 'react'
import {
  belegCropUrl, confirmLearnedValue, exportDatevStapel, getDatevProfile,
  listDatevBelege, saveDatevProfile,
  type DatevBeleg, type DatevExportResult, type DatevProfile, type DatevProfileState,
} from '../lib/api'

/** DATEV-Export (5.7a). The screen the user does the whole month on.
 *
 * Three rules from the brief hold everywhere in here and are not cosmetic:
 * a proposal is shown with its COUNT and never a percentage, because a score
 * reads as certainty the system does not have; nothing is ever pre-filled from
 * a guess; and the confirmation is hers — it is the only thing that teaches
 * the system anything.
 */

const SCOPES = [
  { key: 'buchung.konto', label: 'Konto' },
  { key: 'buchung.gegenkonto', label: 'Gegenkonto' },
  { key: 'buchung.bu_schluessel', label: 'BU-Schlüssel' },
] as const

const LEER: DatevProfile = {
  beraternummer: '', mandantennummer: '', wirtschaftsjahr_beginn: '',
  sachkontenlaenge: 4, kontenrahmen: 'SKR03', waehrung: 'EUR',
}

const FARBE = {
  rand: '#E3E3EE', text: '#2B2B3F', leise: '#6B6B8A', marke: '#4A3F9F',
  gut: '#1F7A4D', gutBg: '#EDF7F1', warn: '#8A5A00', warnBg: '#FDF6E7',
}

function heute(): string {
  return new Date().toISOString().slice(0, 10)
}

function monatsAnfang(): string {
  const d = new Date()
  return new Date(d.getFullYear(), d.getMonth(), 1).toISOString().slice(0, 10)
}

/** <input type="date"> speaks JJJJ-MM-TT, DATEV speaks JJJJMMTT. */
const zuDatev = (iso: string) => iso.split('-').join('')

interface Props {
  projectId: string | null
  mandantName: string | null
  onStatus: (text: string, kind?: 'idle' | 'busy' | 'error') => void
}

export function DatevPanel({ projectId, mandantName, onStatus }: Props) {
  const [profil, setProfil] = useState<DatevProfileState | null>(null)
  const [form, setForm] = useState<DatevProfile>(LEER)
  const [formOffen, setFormOffen] = useState(false)
  const [belegart, setBelegart] = useState<'EINGANG' | 'AUSGANG'>('EINGANG')
  const [von, setVon] = useState(monatsAnfang())
  const [bis, setBis] = useState(heute())
  const [belege, setBelege] = useState<DatevBeleg[]>([])
  // Held as the belege she took OUT, so a Beleg that appears after the next
  // ingest arrives selected rather than silently missing from the stapel.
  const [abgewaehlt, setAbgewaehlt] = useState<Set<string>>(new Set())
  const [laedt, setLaedt] = useState(false)
  const [ergebnis, setErgebnis] = useState<DatevExportResult | null>(null)
  const [fehler, setFehler] = useState<string | null>(null)

  const ladeProfil = useCallback(async () => {
    if (!projectId) return
    try {
      const geladen = await getDatevProfile(projectId)
      setProfil(geladen)
      if (geladen.vollstaendig) {
        setForm({ ...LEER, ...geladen } as DatevProfile)
      } else {
        setFormOffen(true)
      }
    } catch (e) {
      setFehler(e instanceof Error ? e.message : String(e))
    }
  }, [projectId])

  const ladeBelege = useCallback(async () => {
    if (!projectId) return
    setLaedt(true)
    setFehler(null)
    try {
      const { belege: gefunden } = await listDatevBelege(
        projectId, zuDatev(von), zuDatev(bis))
      setBelege(gefunden)
    } catch (e) {
      setFehler(e instanceof Error ? e.message : String(e))
    } finally {
      setLaedt(false)
    }
  }, [projectId, von, bis])

  useEffect(() => { void ladeProfil() }, [ladeProfil])
  useEffect(() => { void ladeBelege() }, [ladeBelege])

  const speichereProfil = async () => {
    if (!projectId) return
    setFehler(null)
    try {
      await saveDatevProfile(projectId, { ...form, sachkontenlaenge: Number(form.sachkontenlaenge) })
      onStatus('DATEV-Stammdaten gespeichert')
      setFormOffen(false)
      await ladeProfil()
      await ladeBelege()
    } catch (e) {
      setFehler(e instanceof Error ? e.message : String(e))
    }
  }

  const exportiere = async () => {
    if (!projectId) return
    setFehler(null)
    setErgebnis(null)
    onStatus('Buchungsstapel wird erstellt …', 'busy')
    try {
      const gewaehlt = belege
        .filter(b => b.exportierbar && !abgewaehlt.has(b.document_id))
        .map(b => b.document_id)
      const result = await exportDatevStapel(
        projectId, belegart, zuDatev(von), zuDatev(bis), gewaehlt)
      setErgebnis(result)
      onStatus(result.datei
        ? `${result.zeilen} Buchung(en) exportiert`
        : 'Nichts exportiert')
      await ladeBelege()
    } catch (e) {
      const text = e instanceof Error ? e.message : String(e)
      setFehler(text)
      onStatus('Export abgebrochen', 'error')
    }
  }

  const bestaetige = async (beleg: DatevBeleg, scope: string, wert: string) => {
    if (!projectId || !wert.trim()) return
    setFehler(null)
    try {
      await confirmLearnedValue(projectId, scope, beleg.lieferant, wert.trim(),
        `ui:${beleg.document_id}`)
      onStatus(`${wert.trim()} für „${beleg.lieferant}" bestätigt`)
      await ladeBelege()
    } catch (e) {
      setFehler(e instanceof Error ? e.message : String(e))
    }
  }

  if (!projectId) {
    return <Hinweis text="Bitte zuerst einen Mandanten auswählen." />
  }

  const offen = belege.filter(b => !b.exportierbar)
  const bereit = belege.filter(b => b.exportierbar)
  const gewaehlteBelege = bereit.filter(b => !abgewaehlt.has(b.document_id))

  const schalteBeleg = (documentId: string) => {
    setAbgewaehlt(vorher => {
      const naechste = new Set(vorher)
      if (naechste.has(documentId)) naechste.delete(documentId)
      else naechste.add(documentId)
      return naechste
    })
  }

  const alleSchalten = () => {
    setAbgewaehlt(gewaehlteBelege.length === bereit.length
      ? new Set(bereit.map(b => b.document_id))
      : new Set())
  }

  return (
    <div style={{ flex: 1, overflowY: 'auto', padding: '20px 24px', color: FARBE.text }}>
      <h1 style={{ fontSize: 19, fontWeight: 600, margin: '0 0 2px' }}>
        DATEV-Export — Buchungsstapel
      </h1>
      <div style={{ fontSize: 12, color: FARBE.leise, marginBottom: 18 }}>
        {mandantName ?? projectId} · alles bleibt auf diesem Rechner
      </div>

      {fehler && <Fehler text={fehler} onClose={() => setFehler(null)} />}

      <Abschnitt ziffer={1} titel="DATEV-Stammdaten dieses Mandanten">
        {profil && !profil.vollstaendig && (
          <p style={{ margin: '0 0 12px', fontSize: 13, color: FARBE.warn }}>
            {profil.hinweis_de ?? 'Noch nicht ausgefüllt.'}
          </p>
        )}
        {profil?.vollstaendig && !formOffen ? (
          <div style={{ display: 'flex', alignItems: 'center', gap: 14, fontSize: 13 }}>
            <span style={badge(FARBE.gut, FARBE.gutBg)}>vollständig</span>
            <span style={{ color: FARBE.leise }}>
              Berater {profil.beraternummer} · Mandant {profil.mandantennummer} ·{' '}
              {profil.kontenrahmen} · Sachkonten {profil.sachkontenlaenge}-stellig
            </span>
            <button style={knopfLeise} onClick={() => setFormOffen(true)}>ändern</button>
          </div>
        ) : (
          <>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: 12 }}>
              <Feld label="Beraternummer" value={form.beraternummer}
                    onChange={v => setForm({ ...form, beraternummer: v })} />
              <Feld label="Mandantennummer" value={form.mandantennummer}
                    onChange={v => setForm({ ...form, mandantennummer: v })} />
              <Feld label="Beginn Wirtschaftsjahr" placeholder="JJJJMMTT"
                    value={form.wirtschaftsjahr_beginn}
                    onChange={v => setForm({ ...form, wirtschaftsjahr_beginn: v })} />
              <Feld label="Sachkontenlänge" type="number"
                    value={String(form.sachkontenlaenge)}
                    onChange={v => setForm({ ...form, sachkontenlaenge: Number(v) })} />
              <Auswahl label="Kontenrahmen" value={form.kontenrahmen}
                       options={['SKR03', 'SKR04']}
                       onChange={v => setForm({ ...form, kontenrahmen: v })} />
              <Feld label="Währung" value={form.waehrung}
                    onChange={v => setForm({ ...form, waehrung: v })} />
            </div>
            <button style={{ ...knopf, marginTop: 14 }} onClick={() => void speichereProfil()}>
              Stammdaten speichern
            </button>
          </>
        )}
      </Abschnitt>

      <Abschnitt ziffer={2} titel="Belegart und Zeitraum">
        <div style={{ display: 'flex', gap: 24, alignItems: 'flex-end', flexWrap: 'wrap' }}>
          <div>
            <Etikett text="Belegart" />
            <div style={{ display: 'flex', border: `1px solid ${FARBE.rand}`, borderRadius: 6, overflow: 'hidden' }}>
              {(['EINGANG', 'AUSGANG'] as const).map(art => (
                <button key={art} onClick={() => setBelegart(art)}
                  style={{
                    padding: '7px 16px', fontSize: 13, border: 'none', cursor: 'pointer',
                    background: belegart === art ? FARBE.marke : '#fff',
                    color: belegart === art ? '#fff' : FARBE.text,
                  }}>
                  {art === 'EINGANG' ? 'Eingangsrechnungen' : 'Ausgangsrechnungen'}
                </button>
              ))}
            </div>
          </div>
          <div>
            <Etikett text="von" />
            <input type="date" value={von} onChange={e => setVon(e.target.value)} style={eingabe} />
          </div>
          <div>
            <Etikett text="bis" />
            <input type="date" value={bis} onChange={e => setBis(e.target.value)} style={eingabe} />
          </div>
          <button style={knopf} disabled={laedt || gewaehlteBelege.length === 0}
                  onClick={() => void exportiere()}>
            {gewaehlteBelege.length === bereit.length
              ? `Buchungsstapel erstellen — ${bereit.length} Beleg(e)`
              : `Buchungsstapel erstellen — ${gewaehlteBelege.length} von ${bereit.length}`}
          </button>
        </div>
        <p style={{ fontSize: 12, color: FARBE.warn, background: FARBE.warnBg,
                    border: `1px solid ${FARBE.rand}`, borderRadius: 6,
                    padding: '8px 10px', margin: '14px 0 0' }}>
          Die gewählte Belegart gilt für <strong>alle</strong> {gewaehlteBelege.length} unten
          ausgewählten Belege — Eingangs- und Ausgangsrechnungen dürfen nicht in denselben
          Stapel. Nehmen Sie in der Liste unten heraus, was nicht hineingehört.
        </p>
      </Abschnitt>

      {ergebnis && (
        <Abschnitt ziffer={3} titel="Ergebnis">
          {ergebnis.datei ? (
            <>
              <div style={{ fontSize: 14, fontWeight: 600, marginBottom: 6 }}>
                {ergebnis.datei}
              </div>
              <div style={{ display: 'flex', gap: 24, fontSize: 13, marginBottom: 10 }}>
                <span><strong>{ergebnis.zeilen}</strong> Buchungen</span>
                <span><strong>{ergebnis.ausgeschlossen}</strong> nicht exportiert</span>
              </div>
            </>
          ) : (
            <div style={{ fontSize: 13, marginBottom: 10 }}>Es wurde keine Datei erstellt.</div>
          )}
          <pre style={{
            whiteSpace: 'pre-wrap', fontSize: 12.5, lineHeight: 1.5, margin: 0,
            fontFamily: 'inherit', color: FARBE.leise,
          }}>{ergebnis.bericht_de}</pre>
        </Abschnitt>
      )}

      <Abschnitt ziffer={ergebnis ? 4 : 3}
                 titel={laedt ? 'Belege werden gelesen …'
                              : `Noch nicht exportierbar — ${offen.length} Beleg(e)`}>
        {offen.length === 0 && !laedt && (
          <p style={{ fontSize: 13, color: FARBE.leise, margin: 0 }}>
            Nichts offen. {bereit.length} Beleg(e) sind bereit.
          </p>
        )}
        {offen.map(beleg => (
          <BelegKarte key={beleg.document_id} beleg={beleg} projectId={projectId}
                      onConfirm={bestaetige} />
        ))}
      </Abschnitt>

      {bereit.length > 0 && (
        <Abschnitt ziffer={ergebnis ? 5 : 4}
                   titel={`Bereit — ${gewaehlteBelege.length} von ${bereit.length} Beleg(e) ausgewählt`}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12,
                          color: FARBE.leise, padding: '0 0 8px', cursor: 'pointer' }}>
            <input type="checkbox" checked={gewaehlteBelege.length === bereit.length}
                   onChange={alleSchalten} />
            Alle auswählen
          </label>
          {bereit.map(beleg => (
            <label key={beleg.document_id} style={{
              display: 'flex', gap: 16, fontSize: 13, padding: '7px 0',
              borderBottom: `1px solid ${FARBE.rand}`, cursor: 'pointer',
              alignItems: 'center',
              opacity: abgewaehlt.has(beleg.document_id) ? 0.45 : 1,
            }}>
              <input type="checkbox"
                     checked={!abgewaehlt.has(beleg.document_id)}
                     onChange={() => schalteBeleg(beleg.document_id)} />
              <span style={{ flex: 1 }}>{beleg.lieferant}</span>
              <span style={{ color: FARBE.leise }}>{beleg.belegdatum}</span>
              <span style={{ fontWeight: 600, minWidth: 90, textAlign: 'right' }}>
                {beleg.brutto_text}
              </span>
              <span style={{ color: FARBE.leise, minWidth: 150 }}>
                Konto {beleg.vorschlaege['buchung.konto']?.value}
                {' · '}
                {beleg.vorschlaege['buchung.konto']?.n}× so gebucht
              </span>
            </label>
          ))}
        </Abschnitt>
      )}
    </div>
  )
}

/** One excluded Beleg, with the reason and the action that clears it. */
function BelegKarte({ beleg, projectId, onConfirm }: {
  beleg: DatevBeleg
  projectId: string
  onConfirm: (b: DatevBeleg, scope: string, wert: string) => Promise<void>
}) {
  const [entwurf, setEntwurf] = useState<Record<string, string>>({})
  const [bildFehlt, setBildFehlt] = useState(false)
  const betrag = beleg.felder.find(f => f.name === 'brutto')

  return (
    <div style={{
      border: `1px solid ${FARBE.rand}`, borderRadius: 8, padding: 14, marginBottom: 12,
    }}>
      <div style={{ display: 'flex', gap: 16, alignItems: 'baseline', marginBottom: 4 }}>
        <strong style={{ fontSize: 14 }}>{beleg.lieferant || '(kein Lieferant erkannt)'}</strong>
        <span style={{ fontSize: 12.5, color: FARBE.leise }}>
          {beleg.belegdatum} · {beleg.brutto_text} · {beleg.rechnungsnummer}
        </span>
      </div>
      <div style={{ fontSize: 13, color: FARBE.warn, marginBottom: 10 }}>
        {beleg.grund_de}
      </div>

      {/* 5.3: the pixels the amount was read from. A figure she cannot check
          is not evidence — so when the original is gone we say so, rather than
          showing the number alone as though it were still verifiable. */}
      {betrag && !bildFehlt && (
        <img
          src={belegCropUrl(projectId, beleg.document_id, betrag.page_no, betrag.bbox)}
          alt={`Ausschnitt: ${betrag.value_text}`}
          onError={() => setBildFehlt(true)}
          style={{
            display: 'block', maxWidth: '100%', border: `1px solid ${FARBE.rand}`,
            borderRadius: 4, marginBottom: 10,
          }}
        />
      )}
      {betrag && bildFehlt && (
        <div style={{ fontSize: 12, color: FARBE.leise, marginBottom: 10 }}>
          Originalbeleg nicht mehr verfügbar — gelesen auf Seite {betrag.page_no}.
        </div>
      )}

      {SCOPES.map(({ key, label }) => {
        const v = beleg.vorschlaege[key]
        if (!v || v.outcome === 'EINDEUTIG') return null
        return (
          <div key={key} style={{
            display: 'flex', gap: 10, alignItems: 'center', marginTop: 8, flexWrap: 'wrap',
          }}>
            <span style={{ fontSize: 13, minWidth: 100 }}>{label}</span>
            <span style={{ fontSize: 12.5, color: FARBE.leise, flex: 1 }}>{v.text_de}</span>
            <input
              value={entwurf[key] ?? ''}
              placeholder={label}
              onChange={e => setEntwurf({ ...entwurf, [key]: e.target.value })}
              style={{ ...eingabe, width: 110 }}
            />
            <button style={knopf}
                    onClick={() => void onConfirm(beleg, key, entwurf[key] ?? '')}>
              bestätigen
            </button>
          </div>
        )
      })}
    </div>
  )
}

// ── kleine Bausteine ──────────────────────────────────────────────────────────

function Abschnitt({ ziffer, titel, children }: {
  ziffer: number; titel: string; children: React.ReactNode
}) {
  return (
    <section style={{ marginBottom: 26 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 9, marginBottom: 10 }}>
        <span style={{
          width: 20, height: 20, borderRadius: '50%', background: FARBE.marke,
          color: '#fff', fontSize: 11.5, display: 'flex', alignItems: 'center',
          justifyContent: 'center', flexShrink: 0,
        }}>{ziffer}</span>
        <h2 style={{ fontSize: 14.5, fontWeight: 600, margin: 0 }}>{titel}</h2>
      </div>
      <div style={{ border: `1px solid ${FARBE.rand}`, borderRadius: 8, padding: 16 }}>
        {children}
      </div>
    </section>
  )
}

const Etikett = ({ text }: { text: string }) => (
  <div style={{ fontSize: 11.5, color: FARBE.leise, marginBottom: 4 }}>{text}</div>
)

function Feld({ label, value, onChange, type = 'text', placeholder }: {
  label: string; value: string; onChange: (v: string) => void
  type?: string; placeholder?: string
}) {
  return (
    <div>
      <Etikett text={label} />
      <input type={type} value={value} placeholder={placeholder}
             onChange={e => onChange(e.target.value)}
             style={{ ...eingabe, width: '100%' }} />
    </div>
  )
}

function Auswahl({ label, value, options, onChange }: {
  label: string; value: string; options: string[]; onChange: (v: string) => void
}) {
  return (
    <div>
      <Etikett text={label} />
      <select value={value} onChange={e => onChange(e.target.value)}
              style={{ ...eingabe, width: '100%' }}>
        {options.map(o => <option key={o} value={o}>{o}</option>)}
      </select>
    </div>
  )
}

const Hinweis = ({ text }: { text: string }) => (
  <div style={{ padding: 24, fontSize: 13, color: FARBE.leise }}>{text}</div>
)

function Fehler({ text, onClose }: { text: string; onClose: () => void }) {
  return (
    <div style={{
      border: `1px solid ${FARBE.rand}`, background: FARBE.warnBg, borderRadius: 8,
      padding: '10px 12px', marginBottom: 16, fontSize: 13, color: FARBE.warn,
      display: 'flex', gap: 12, alignItems: 'flex-start',
    }}>
      <span style={{ flex: 1, whiteSpace: 'pre-wrap' }}>{text}</span>
      <button style={knopfLeise} onClick={onClose}>schließen</button>
    </div>
  )
}

const badge = (farbe: string, hintergrund: string): React.CSSProperties => ({
  fontSize: 11.5, color: farbe, background: hintergrund, padding: '2px 8px',
  borderRadius: 10, border: `1px solid ${farbe}22`,
})

const eingabe: React.CSSProperties = {
  padding: '6px 9px', fontSize: 13, border: `1px solid ${FARBE.rand}`,
  borderRadius: 6, fontFamily: 'inherit', color: FARBE.text,
}

const knopf: React.CSSProperties = {
  padding: '7px 15px', fontSize: 13, background: FARBE.marke, color: '#fff',
  border: 'none', borderRadius: 6, cursor: 'pointer', fontFamily: 'inherit',
}

const knopfLeise: React.CSSProperties = {
  padding: '4px 10px', fontSize: 12, background: 'none', color: FARBE.leise,
  border: `1px solid ${FARBE.rand}`, borderRadius: 6, cursor: 'pointer',
  fontFamily: 'inherit',
}
