import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      '/find': 'http://127.0.0.1:8787',
      '/inspect': 'http://127.0.0.1:8787',
      '/open': 'http://127.0.0.1:8787',
      '/health': 'http://127.0.0.1:8787',
      '/api': 'http://127.0.0.1:8787',
    },
  },
});
