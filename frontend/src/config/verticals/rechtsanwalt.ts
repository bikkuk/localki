import { VerticalConfig } from '../verticalConfig'

export const rechtsanwaltConfig: VerticalConfig = {
  appName: 'LocalKI',
  kanzleiLabel: 'Kanzlei',
  entitySingular: 'Akte',
  entityPlural: 'Akten',
  entityIdLabel: 'Aktenzeichen',
  addEntityLabel: 'Neue Akte anlegen',

  chatPlaceholder: 'Frage zu {entity} stellen…',
  noResultsMessage:
    'Zu dieser Frage wurden keine relevanten Dokumente in der Akte gefunden. Bitte prüfe ob alle Unterlagen importiert wurden.',

  quickActions: [
    'Kündigungsfristen',
    'Vertragslaufzeit',
    'Haftungsklauseln',
    'Widersprüche suchen',
  ],

  metricCards: [
    { label: 'Dokumente' },
    { label: 'Letztes Dokument' },
    { label: 'Zeitraum der Akte' },
    { label: 'Offene Punkte' },
  ],

  statusBadges: {
    new: 'neu',
    indexed: 'indexiert',
    review: 'prüfen',
    error: 'Fehler',
  },

  fiscalYearLabel: 'Jahr',

  exportTypes: [
    {
      label: 'Aktennotiz PDF',
      filenameTemplate: '{entity}_Aktennotiz_{date}.pdf',
      description: 'Zusammenfassung aller Aktendokumente + Beratungsnotizen',
    },
    {
      label: 'Schriftsatz-Entwurf',
      filenameTemplate: '{entity}_Schriftsatz_{date}.docx',
      description: 'Strukturierter Entwurf auf Basis der Aktendokumente',
    },
    {
      label: 'Widerspruchsreport',
      filenameTemplate: '{entity}_Widersprueche_{date}.pdf',
      description: 'Erkannte Widersprüche und Abweichungen zwischen Dokumenten',
    },
  ],
}
