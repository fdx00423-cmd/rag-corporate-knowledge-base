import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'

const proxy = { '/api': 'http://127.0.0.1:8000' }
export default defineConfig({
  plugins: [vue()],
  resolve: { preserveSymlinks: process.platform === 'win32' },
  server: { proxy, port: 5174, strictPort: true },
  preview: { proxy },
})
