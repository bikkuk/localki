import { createContext, useContext, type ReactNode } from 'react'
import { VerticalConfig } from './verticalConfig'
import { steuerberaterConfig } from './verticals/steuerberater'
import { pflegeConfig } from './verticals/pflege'
import { rechtsanwaltConfig } from './verticals/rechtsanwalt'

export const VERTICALS: Record<string, VerticalConfig> = {
  steuerberater: steuerberaterConfig,
  pflege: pflegeConfig,
  rechtsanwalt: rechtsanwaltConfig,
}

export const DEFAULT_VERTICAL = 'steuerberater'

export const VerticalConfigContext = createContext<VerticalConfig>(steuerberaterConfig)

export const useVerticalConfig = () => useContext(VerticalConfigContext)

export function VerticalConfigProvider({
  vertical,
  children,
}: {
  vertical: string
  children: ReactNode
}) {
  const config = VERTICALS[vertical] ?? steuerberaterConfig
  return (
    <VerticalConfigContext.Provider value={config}>
      {children}
    </VerticalConfigContext.Provider>
  )
}
