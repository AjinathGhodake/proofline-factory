import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';
import { viteSingleFile } from 'vite-plugin-singlefile';

// The Python server (proofline/ui.py) serves exactly one file, web/index.html, and nothing else from disk.
// So the whole app is built into that one file. `npm run dev` proxies /api to a running `proofline ui`.
export default defineConfig({
  plugins: [react(), viteSingleFile()],
  build: { outDir: '../web', emptyOutDir: false, target: 'es2020', assetsInlineLimit: 100_000_000 },
  server: { port: 5173, proxy: { '/api': { target: process.env.PROOFLINE_UI || 'http://127.0.0.1:8792', changeOrigin: false, headers: { Host: '127.0.0.1:8792' } } } },
});
