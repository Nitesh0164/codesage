// defineConfig comes from vitest/config (not vite) so the `test` block below
// is type-checked. Vitest reuses this same file, so tests and the dev server
// transform code identically.
import tailwindcss from '@tailwindcss/vite'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

// CodeSage owns port 5174. DocuMind's frontend owns 5173.
const FRONTEND_PORT = 5174

// The API (uv run poe dev). The browser never talks to it directly: it asks
// the dev server, which passes these paths on. To the browser, pages, API
// and sign-in all live at one address, exactly as behind Caddy in
// production, so cookies are first-party and no CORS setup is needed.
const API_ORIGIN = 'http://127.0.0.1:8100'
const API_PATHS = ['/api', '/auth']
const apiProxy = Object.fromEntries(
  // changeOrigin stays off: the API sees the Host the browser used.
  API_PATHS.map((path) => [path, { target: API_ORIGIN, changeOrigin: false }]),
)

export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: {
    // Loopback only: the dev server is not reachable from the network.
    host: '127.0.0.1',
    port: FRONTEND_PORT,
    // Fail loudly if 5174 is taken instead of silently moving to another
    // port, which could collide with a service that is not ours.
    strictPort: true,
    proxy: apiProxy,
  },
  preview: {
    host: '127.0.0.1',
    port: FRONTEND_PORT,
    strictPort: true,
    proxy: apiProxy,
  },
  test: {
    // jsdom gives tests a browser-like `document` inside Node.
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
    // Otherwise every stylesheet is empty in a test. This one is read as text, to
    // compute the contrast of its colours.
    css: { include: [/index\.css/] },
  },
})
