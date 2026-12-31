export function getCategoryGroup(cat: string): 'tax' | 'legal' | 'hr' | 'other' {
  const tax = ['Bilanz', 'Steuerbescheid', 'Betriebsprüfung', 'Jahresabschluss', 'Umsatzsteuer']
  const legal = ['Vertrag', 'Gutachten', 'Vollmacht', 'Urteil', 'Beschluss']
  const hr = ['Arbeitsvertrag', 'Lohnabrechnung', 'Personalakte', 'Zeugnis', 'Krankmeldung']
  if (tax.includes(cat)) return 'tax'
  if (legal.includes(cat)) return 'legal'
  if (hr.includes(cat)) return 'hr'
  return 'other'
}

export function categoryBadgeStyle(cat: string): React.CSSProperties {
  const group = getCategoryGroup(cat)
  const map: Record<string, { background: string; color: string }> = {
    tax:   { background: '#DBEAFE', color: '#1E40AF' },
    legal: { background: '#EAE8FF', color: '#4A3F9F' },
    hr:    { background: '#D1FAE5', color: '#065F46' },
    other: { background: '#E5E7EB', color: '#374151' },
  }
  return map[group]
}
