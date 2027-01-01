import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { BrowserRouter } from 'react-router'

import { createQueryClient } from './api/queries'
import App from './App'
import './index.css'

const container = document.getElementById('root')
if (!container) {
  throw new Error('index.html must contain an element with id="root"')
}

const client = createQueryClient()

// StrictMode runs extra development-only checks (for example it renders
// components twice) to surface bugs early. It does nothing in production.
createRoot(container).render(
  <StrictMode>
    <BrowserRouter>
      <App client={client} />
    </BrowserRouter>
  </StrictMode>,
)
