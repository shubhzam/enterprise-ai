import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { createLogger, defineConfig } from 'vite'

const apiProxyTarget = process.env.API_PROXY_TARGET ?? 'http://127.0.0.1:8000'
const logger = createLogger()
const logError = logger.error
logger.error = (message, options) => logError(
  message.replace(/(http proxy error: \/api\/auth\/[^?\s]*)\?[^\s\x1b]*/g, '$1'),
  options,
)

export default defineConfig({
  customLogger: logger,
  plugins: [react(), tailwindcss()],
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      '^/(health|ready)(?:\\?|$)': apiProxyTarget,
      '^/api/documents/': apiProxyTarget,
      '^/api/auth/': apiProxyTarget,
    },
  },
})
