import { VerticalConfig } from '../verticalConfig'

export const pflegeConfig: VerticalConfig = {
  appName: 'LocalKI',
  kanzleiLabel: 'Einrichtung',
  entitySingular: 'Patient',
  entityPlural: 'Patienten',
  entityIdLabel: 'Patientennr.',
  addEntityLabel: 'Patient aufnehmen',

  chatPlaceholder: 'Frage zu {entity} stellen…',
  noResultsMessage:
    'Dieser Arztbrief wurde nicht gefunden. Bitte prüfe die Papierlakte.',

  quickActions: [
    'Medikamente & Dosierung',
    'Allergien & Unverträglichkeiten',
    'Letzter Arztbrief',
    'Pflegestufe & Pflegeplan',
  ],

  metricCards: [
    { label: 'Dokumente' },
    { label: 'Letztes Update' },
    { label: 'Ältestes Dokument' },
    { label: 'Offene Warnungen' },
  ],

  statusBadges: {
    new: 'aktuell',
    indexed: 'archiviert',
    review: 'prüfen',
    error: 'Fehler',
  },

  fiscalYearLabel: 'Quartal',

  exportTypes: [
    {
      label: 'Pflegebericht PDF',
      filenameTemplate: '{entity}_Pflegebericht_{date}.pdf',
      description: 'Zusammenfassung aller Pflegedokumente + Verlaufsnotizen',
    },
    {
      label: 'Sitzungsnotiz',
      filenameTemplate: '{entity}_Notiz_{date}.docx',
      description: 'Fragen und Antworten der aktuellen Pflegebesprechung',
    },
    {
      label: 'Medikamentenliste',
      filenameTemplate: '{entity}_Medikamente_{date}.pdf',
      description: 'Aktuelle Medikation, Dosierungen und Unverträglichkeiten',
    },
  ],
}
