import type { IncomingMessage } from 'node:http';
import type { ConfigEnv } from 'vite';

import { createRequire } from 'node:module';
import process from 'node:process';

import { defineConfig } from '@vben/vite-config';

// 使用工作区设计包已有的图标库，浏览器只加载终端需要的图标。
function localIcons() {
  const load = createRequire(new URL('../../packages/@core/base/design/package.json', import.meta.url));
  const names: Record<string, string> = {
    ep: 'expand fold',
    'fluent-mdl2': 'world-clock',
    lucide: [
      'activity area-chart arrow-down-left arrow-up-right book-open-text briefcase-business',
      'circle-alert circle-check circle-check-big circle-help clipboard-check clock-3 coins',
      'copyright database-zap flask-conical git-branch key-round layers-3 layout-dashboard',
      'loader-circle orbit plug-zap radar receipt-text refresh-cw save scan-line scan-search',
      'settings-2 shield-alert shield-check toggle-right triangle-alert user wallet-cards wifi wifi-off',
    ].join(' '),
  };
  return Object.entries(names).map(([prefix, symbols]) => {
    const { aliases, height, icons, width } = load(`@iconify/json/json/${prefix}.json`);
    const selected = symbols.split(' ').map((name) => {
      const icon = icons[name] ?? icons[aliases?.[name]?.parent];
      if (!icon) throw new Error(`缺少本地图标 ${prefix}:${name}`);
      return [name, icon];
    });
    return { height, icons: Object.fromEntries(selected), prefix, width };
  });
}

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
  return {
    application: {},
    vite: {
      define: { __QUANT_LOCAL_ICONS__: JSON.stringify(localIcons()) },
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
            target: explicitPort
              ? `http://127.0.0.1:${port}`
              : 'http://127.0.0.1:8892',
            ws: true,
          },
        },
      },
    },
  };
});
