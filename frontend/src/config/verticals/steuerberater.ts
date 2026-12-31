import { VerticalConfig } from '../verticalConfig'

export const steuerberaterConfig: VerticalConfig = {
  appName: 'LocalKI',
  kanzleiLabel: 'Kanzlei',
  entitySingular: 'Mandant',
  entityPlural: 'Mandanten',
  entityIdLabel: 'Steuernr.',
  addEntityLabel: 'Mandant hinzufügen',

  chatPlaceholder: 'Frage zu {entity} stellen…',
  noResultsMessage:
    'Zu dieser Frage wurden keine relevanten Dokumente gefunden. Bitte prüfe, ob die Unterlagen für {entity} vollständig importiert wurden.',

  quickActions: [
    'Umsatz GJ {year}?',
    'Vergleich {year-1} vs {year}',
    'Offene Verbindlichkeiten',
    'Abschreibungen',
  ],

  metricCards: [
    { label: 'Dokumente' },
    { label: 'Letzter Import' },
    { label: 'Abgedeckte Jahre' },
    { label: 'Offene Hinweise' },
  ],

  statusBadges: {
    new: 'neu',
    indexed: 'indexiert',
    review: 'prüfen',
    error: 'Fehler',
  },

  fiscalYearLabel: 'GJ',

  exportTypes: [
    {
      label: 'Mandanten-Akte PDF',
      filenameTemplate: '{entity}_Akte_{date}.pdf',
      description: 'Alle Dokumentzusammenfassungen + Sitzungsprotokoll',
    },
    {
      label: 'Jahresvergleich DOCX',
      filenameTemplate: '{entity}_Vergleich_{fy1}_{fy2}.docx',
      description: 'Gegenüberstellung zweier Geschäftsjahre',
    },
    {
      label: 'Sitzungsprotokoll',
      filenameTemplate: '{entity}_Protokoll_{date}.docx',
      description: 'Fragen und Antworten der aktuellen Sitzung',
    },
  ],
}
