import type { Page } from '@playwright/test';

import { readFile } from 'node:fs/promises';
import { extname, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const origin = 'http://quant-e2e.invalid';
const dist = fileURLToPath(new URL('../dist', import.meta.url));
const contentTypes: Record<string, string> = {
  '.css': 'text/css; charset=utf-8',
  '.html': 'text/html; charset=utf-8',
  '.ico': 'image/x-icon',
  '.js': 'text/javascript; charset=utf-8',
  '.json': 'application/json',
  '.svg': 'image/svg+xml',
  '.woff2': 'font/woff2',
};

export const account = { username: '合成测试用户', password: 'browser-fixture-only' };
const accessToken = 'isolated-browser-token';
const candleStart = Date.parse('2026-12-08T12:00:00Z');
const timeframes: Record<string, number> = { '5m': 300_000, '15m': 900_000, '1h': 3_600_000, '4h': 14_400_000 };

// 只为验证 UI 而合成 K 线，绝不从运行中的后端读取。
function snapshot(pair: string, timeframe: string) {
  const offset = pair.startsWith('ETH/') ? 3000 : 91_000;
  const changes = [16, -27, 84, 71, 126, 98, 155, 142, 244, 221, 267, 219, 254, 196, 285, 326];
  const data = changes.map((delta, index) => {
    const at = new Date(candleStart - (changes.length - 1 - index) * timeframes[timeframe]!);
    const open = offset + (changes[index - 1] ?? 0);
    const close = offset + delta;
    return [at.toISOString().replace('.000Z', 'Z'), open, Math.max(open, close) + 27, Math.min(open, close) - 21, close, 70 + 2 * index];
  });
  return {
    pair,
    timeframe,
    columns: ['date', 'open', 'high', 'low', 'close', 'volume'],
    data,
    last_candle: data.at(-1)?.[0],
    source: 'binance-futures',
    length: data.length,
  };
}

export async function serveTerminal(page: Page) {
  // 构建缺失时直接给出可处理的错误，避免页面超时掩盖原因。
  const index = await readFile(resolve(dist, 'index.html')).catch((cause: unknown) => {
    throw new Error('缺少生产前端产物，请先执行 pnpm --dir vben build:antd', { cause });
  });
  const state = {
    identity: 200,
    live: 200,
    requests: [] as string[],
    unexpected: [] as string[],
  };
  await page.clock.setFixedTime(candleStart + 240_000);
  await page.context().routeWebSocket('**/*', async (socket) => {
    state.unexpected.push('WebSocket ' + new URL(socket.url()).origin);
    await socket.close();
  });
  await page.context().route('**/*', async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const { pathname, searchParams } = url;
    const method = request.method();
    const description = method + ' ' + pathname;
    const authorized = request.headers().authorization === 'Bearer ' + accessToken;
    const reject = async () => {
      state.unexpected.push(method + ' ' + url.origin + pathname);
      await route.abort('blockedbyclient');
    };
    if (url.origin !== origin) return reject();
    const json = (status: number, body: unknown) => route.fulfill({
      status,
      contentType: 'application/json; charset=utf-8',
      json: body,
    });
    if (pathname.startsWith('/api/') || pathname.startsWith('/auth/')) {
      state.requests.push(description);
      if (description === 'POST /auth/login') {
        const received = request.postDataJSON();
        if (received?.username !== account.username || received.password !== account.password) {
          return json(401, { detail: '用户名或密码错误' });
        }
        return json(200, { access_token: accessToken, username: account.username });
      }
      if (!authorized) return reject();
      if (description === 'GET /auth/me') {
        return json(state.identity, state.identity === 200 ? { username: account.username } : { detail: '合成认证失败' });
      }
      if (description === 'POST /auth/logout') return json(200, { status: 'ok' });
      const pair = searchParams.get('pair');
      const timeframe = searchParams.get('timeframe');
      if (!pair || !['BTC/USDT:USDT', 'ETH/USDT:USDT', 'TRX/USDT:USDT'].includes(pair) || !timeframe || !Object.hasOwn(timeframes, timeframe)) return reject();
      if (description === 'GET /api/locals/klines') {
        return json(state.live, state.live === 200 ? snapshot(pair, timeframe) : { detail: '合成行情失败' });
      }
      if (description === 'GET /api/locals/ohlcv' && searchParams.get('exchange') === 'binance') {
        return json(404, { detail: '数据库尚无 binance futures ' + pair + ' ' + timeframe + ' 行情' });
      }
      return reject();
    }
    if (method !== 'GET') return reject();
    if (request.isNavigationRequest() && pathname === '/') {
      return route.fulfill({ body: index, contentType: contentTypes['.html'] });
    }
    const asset = resolve(dist, '.' + pathname);
    const contentType = contentTypes[extname(asset)];
    if (contentType && asset.startsWith(dist + sep)) {
      const body = await readFile(asset).catch(() => undefined);
      if (body) return route.fulfill({ body, contentType });
    }
    return reject();
  });
  return state;
}
