// defineConfig comes from vitest/config (not vite) so the `test` block below
// is type-checked. Vitest reuses this same file, so tests and the dev server
// transform code identically.
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

// CodeSage owns port 5174. DocuMind's frontend owns 5173.
const FRONTEND_PORT = 5174

export default defineConfig({
  plugins: [react()],
  server: {
    // Loopback only: the dev server is not reachable from the network.
    host: '127.0.0.1',
    port: FRONTEND_PORT,
    // Fail loudly if 5174 is taken instead of silently moving to another
    // port, which could collide with a service that is not ours.
    strictPort: true,
  },
  preview: {
    host: '127.0.0.1',
    port: FRONTEND_PORT,
    strictPort: true,
  },
  test: {
    // jsdom gives tests a browser-like `document` inside Node.
    environment: 'jsdom',
    setupFiles: ['./src/test/setup.ts'],
  },
})
