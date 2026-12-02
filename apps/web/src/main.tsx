import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import { Provider } from 'react-redux'

import { StatusPage } from './StatusPage'
import { store } from './statusApi'
import './styles.css'

createRoot(document.getElementById('root')!).render(
  <StrictMode>
    <Provider store={store}>
      <StatusPage />
    </Provider>
  </StrictMode>,
)
