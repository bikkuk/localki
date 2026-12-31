export interface MetricCardConfig {
  label: string
  unit?: string
}

export interface StatusBadgeConfig {
  new: string
  indexed: string
  review: string
  error: string
}

export interface ExportTypeConfig {
  label: string
  filenameTemplate: string
  description: string
}

export interface VerticalConfig {
  appName: string
  kanzleiLabel: string
  entitySingular: string
  entityPlural: string
  entityIdLabel: string
  addEntityLabel: string
  chatPlaceholder: string
  quickActions: string[]
  metricCards: MetricCardConfig[]
  statusBadges: StatusBadgeConfig
  exportTypes: ExportTypeConfig[]
  noResultsMessage: string
  fiscalYearLabel: string
}
