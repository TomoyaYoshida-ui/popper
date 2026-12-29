import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import { ConfirmProvider } from './components/ConfirmProvider'
import { applyTheme, resolveInitialTheme } from './components/SettingsMenu'
import './index.css'
import './workbench.css'
import './studio.css'
import './studio_v2.css'

applyTheme(resolveInitialTheme())

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <ConfirmProvider><App /></ConfirmProvider>
  </React.StrictMode>,
)
