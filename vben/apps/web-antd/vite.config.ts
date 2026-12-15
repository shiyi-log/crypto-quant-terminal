import type { IncomingMessage } from 'node:http';
import type { ConfigEnv } from 'vite';

import process from 'node:process';

import { defineConfig } from '@vben/vite-config';

const privateReadPath =
  /^\/api\/v1\/(?:account|portfolio|risk|orders|fills|fees|reconciliation)$/;

function isLocalRead({ headers, method, socket, url }: IncomingMessage) {
  const { host, origin, referer } = headers;
  const site = headers['sec-fetch-site'];
  const localOrigin = `http://${host}`;
  return (
    method === 'GET' &&
    privateReadPath.test(url ?? '') &&
    headers.authorization === undefined &&
    ['127.0.0.1', '::1', '::ffff:127.0.0.1'].includes(
      socket.remoteAddress ?? '',
    ) &&
    ['127.0.0.1', 'localhost', '[::1]'].some(
      (name) => host === `${name}:${socket.localPort}`,
    ) &&
    (site === undefined || site === 'same-origin') &&
    (origin === undefined || origin === localOrigin) &&
    (referer === undefined || referer.startsWith(`${localOrigin}/`))
  );
}

export default defineConfig(async (env?: ConfigEnv) => {
  const port = process.env.QUANT_API_PORT ?? '';
  const explicitPort = /^[1-9]\d{0,4}$/.test(port) && Number(port) <= 65_535;
  const fallback = process.env.QUANT_DEV_AUTH_PORT
    ? `http://localhost:${process.env.QUANT_DEV_AUTH_PORT}`
    : 'http://127.0.0.1:8892';
  return {
    application: {},
    vite: {
      server: {
        proxy: {
          '/api': {
            changeOrigin: true,
            configure(proxy) {
              // 只在开发服务器向指定本地 API 发出私有读请求时添加认证头。
              if (env?.command !== 'serve' || env.isPreview || !explicitPort)
                return;
              const token = process.env.QUANT_API_READ_TOKEN;
              if (!token) return;
              proxy.on('proxyReq', (outgoing, request) => {
                if (
                  isLocalRead(request) &&
                  !outgoing.hasHeader('authorization')
                ) {
                  outgoing.setHeader('Authorization', `Bearer ${token}`);
                }
              });
            },
            target: explicitPort ? `http://127.0.0.1:${port}` : fallback,
            ws: true,
          },
        },
      },
    },
  };
});
