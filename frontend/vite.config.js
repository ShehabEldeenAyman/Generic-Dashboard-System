import path from 'node:path'
import { fileURLToPath } from 'node:url'
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const here = path.dirname(fileURLToPath(import.meta.url))
// 127.0.0.1 rather than localhost: Node may resolve localhost to IPv6 (::1)
// while uvicorn listens on IPv4.
const apiTarget = process.env.PIPELINE_API_URL || 'http://127.0.0.1:8000'
const pluginUi = process.env.STUDIO_PLUGIN_UI
const VIRTUAL_PLUGINS = 'virtual:studio-plugins'
const RESOLVED_VIRTUAL_PLUGINS = '\0' + VIRTUAL_PLUGINS

function studioPlugins() {
  return {
    name: 'studio-plugins',
    resolveId(id) {
      if (id === VIRTUAL_PLUGINS) return RESOLVED_VIRTUAL_PLUGINS
    },
    load(id) {
      if (id !== RESOLVED_VIRTUAL_PLUGINS) return null
      if (!pluginUi) return 'export default []'
      return `export { default } from ${JSON.stringify(pluginUi)}`
    },
  }
}

const fsAllow = [path.resolve(here, '..')]
if (pluginUi) fsAllow.push(path.dirname(pluginUi))

export default defineConfig({
  plugins: [react(), studioPlugins()],
  resolve: {
    alias: {
      '@studio': path.resolve(here, 'src'),
      recharts: path.resolve(here, 'node_modules/recharts'),
    },
    dedupe: ['react', 'react-dom'],
  },
  server: {
    fs: { allow: fsAllow },
    proxy: {
      '/api': apiTarget,
    },
  },
})
