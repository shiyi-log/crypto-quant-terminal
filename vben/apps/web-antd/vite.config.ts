import { defineConfig } from '@vben/vite-config';

export default defineConfig(async () => {
  return {
    application: {},
    vite: {
      server: {
        proxy: {
          '/api': {
            changeOrigin: true,
            target: process.env.QUANT_API_PORT
              ? `http://localhost:${process.env.QUANT_API_PORT}`
              : process.env.QUANT_DEV_AUTH_PORT
                ? `http://localhost:${process.env.QUANT_DEV_AUTH_PORT}`
                : 'http://127.0.0.1:8892',
            ws: true,
          },
        },
      },
    },
  };
});
