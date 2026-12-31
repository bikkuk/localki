import React from 'react'
import ReactDOM from 'react-dom/client'
import './index.css'
import { App } from './App'
import { VerticalConfigContext } from './config/VerticalConfigContext'
import { steuerberaterConfig } from './config/verticals/steuerberater'

const activeConfig = steuerberaterConfig

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <VerticalConfigContext.Provider value={activeConfig}>
      <App />
    </VerticalConfigContext.Provider>
  </React.StrictMode>
)
