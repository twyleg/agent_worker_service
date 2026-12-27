import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
const target = 'http://127.0.0.1:' + (process.env.AWS_DEV_PORT || '8765')
export default defineConfig(({ command }) => ({
  plugins: [react()],
  base: command === 'build' ? '/static/' : '/',
  build: {
    license: { fileName: 'assets/licenses.md' },
    outDir: '../agent_worker_service/resources/frontend',
    emptyOutDir: true,
  },
  server: {
    host: '127.0.0.1',
    proxy: {
      '/api': { target, ws: true, changeOrigin: false },
      '/docs': target,
      '/openapi.json': target,
      '/redoc': target,
    },
  },
}))
