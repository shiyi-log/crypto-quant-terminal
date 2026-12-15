// @vitest-environment node
import type { ConfigEnv, ProxyOptions } from 'vite';

import { EventEmitter } from 'node:events';
import { IncomingMessage, ServerResponse } from 'node:http';
import { Socket } from 'node:net';

import { afterEach, expect, it, vi } from 'vitest';

import config from './vite.config';

// 仅跳过 Vben 插件初始化，直接执行应用的代理配置，不启动服务器。
vi.mock('@vben/vite-config', () => ({ defineConfig: (fn: unknown) => fn }));

afterEach(() => vi.unstubAllEnvs());

async function proxyRequest({
  command = 'serve',
  headers = {},
  isPreview = false,
  method = 'GET',
  port = '9001',
  remoteAddress = '127.0.0.1',
  token = 'test-only',
  url = '/api/v1/account',
}: {
  command?: ConfigEnv['command'];
  headers?: IncomingMessage['headers'];
  isPreview?: boolean;
  method?: string;
  port?: string;
  remoteAddress?: string;
  token?: string;
  url?: string;
} = {}) {
  vi.stubEnv('QUANT_API_PORT', port);
  vi.stubEnv('QUANT_DEV_AUTH_PORT', '8002');
  vi.stubEnv('QUANT_API_READ_TOKEN', token);
  const build = config as (env: ConfigEnv) => Promise<{
    vite: { server: { proxy: { '/api': ProxyOptions } } };
  }>;
  const { vite } = await build({ command, isPreview, mode: 'development' });
  const options = vite.server.proxy['/api'];
  // oxlint-disable-next-line unicorn/prefer-event-target -- Vite 的 proxyReq 事件由 Node EventEmitter 触发。
  const proxy = new EventEmitter();
  type ProxyServer = Parameters<NonNullable<ProxyOptions['configure']>>[0];
  options.configure?.(proxy as ProxyServer, options);
  const socket = new Socket();
  Object.defineProperties(socket, {
    localPort: { value: 5666 },
    remoteAddress: { value: remoteAddress },
  });
  const req = new IncomingMessage(socket);
  req.method = method;
  req.url = url;
  req.headers = { host: '127.0.0.1:5666', ...headers };
  const outgoing = new ServerResponse(req);
  if (req.headers.authorization !== undefined) {
    outgoing.setHeader('Authorization', req.headers.authorization);
  }
  proxy.emit('proxyReq', outgoing, req);
  return {
    authorization: outgoing.getHeader('Authorization'),
    target: options.target,
  };
}

it.each([
  'account',
  'portfolio',
  'risk',
  'orders',
  'fills',
  'fees',
  'reconciliation',
])(
  'authorizes local read of %s at the explicit loopback target',
  async (resource) => {
    expect(
      await proxyRequest({
        headers: {
          referer: 'http://127.0.0.1:5666/quant/overview',
          'sec-fetch-site': 'same-origin',
        },
        url: `/api/v1/${resource}`,
      }),
    ).toEqual({
      authorization: 'Bearer test-only',
      target: 'http://127.0.0.1:9001',
    });
  },
);

it.each([
  { command: 'build' as const },
  { isPreview: true },
  { port: '' },
  { port: '0' },
  { port: '65536' },
  { port: '9001@example.invalid' },
  { token: '' },
  { method: 'POST' },
  { url: '/api/v1/account?name=orders' },
  { url: '/api/v1/settings/demo' },
  { url: '/api/v1/orders/create' },
  { url: '/api/v1/health' },
  { remoteAddress: '192.0.2.1' },
  { headers: { host: 'example.invalid:5666' } },
  { headers: { origin: 'http://localhost:8000' } },
  { headers: { referer: 'https://example.invalid/' } },
  { headers: { 'sec-fetch-site': 'cross-site' } },
  { headers: { 'sec-fetch-site': 'same-site' } },
])('does not grant private access for %j', async (input) => {
  const result = await proxyRequest(input);
  expect(result.authorization).toBeUndefined();
});

it('preserves the caller authorization', async () => {
  const result = await proxyRequest({
    headers: { authorization: 'Bearer original' },
  });
  expect(result.authorization).toBe('Bearer original');
});

it('keeps the quant API separate from the legacy auth service', async () => {
  expect(await proxyRequest({ port: '' })).toEqual({
    authorization: undefined,
    target: 'http://127.0.0.1:8892',
  });
});
