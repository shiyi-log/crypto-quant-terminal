import { expect, test } from '@playwright/test';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import { request } from 'node:http';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { fileURLToPath } from 'node:url';

import { installDemoFixture } from './demo-fixture';

const statsPath = '/api/quant/v1/market/orderflow/surge-stats';
const legacyPaths = [
  '/api/locals/orderflow/surge-stats',
  '/api/locals/database/orderflow-surges/stats',
];
const username = 'synthetic-orderflow-user';
const root = fileURLToPath(new URL('../../../../', import.meta.url));

function send(
  socketPath: string,
  path: string,
  method = 'GET',
  authorization?: string,
  body?: Buffer,
) {
  return new Promise<{ body: Buffer; status: number }>((resolve, reject) => {
    const headers = {
      ...(authorization && { Authorization: authorization }),
      ...(body && {
        'Content-Length': body.length,
        'Content-Type': 'application/json',
      }),
    };
    const req = request({ headers, method, path, socketPath }, (res) => {
      const chunks: Buffer[] = [];
      res.on('data', (chunk: Buffer) => chunks.push(chunk));
      res.on('error', reject);
      res.on('end', () =>
        resolve({ body: Buffer.concat(chunks), status: res.statusCode ?? 0 }),
      );
    });
    req.once('error', reject);
    req.setTimeout(5_000, () => req.destroy(new Error('Handler timed out')));
    req.end(body);
  });
}

test('订单流统计在隔离 PostgreSQL 查询失败后可刷新恢复', async ({ page }) => {
  const dsn = process.env.QUANT_ORDERFLOW_E2E_TEST_DSN;
  test.skip(
    !dsn,
    '需要 QUANT_ORDERFLOW_E2E_TEST_DSN 指定隔离 Unix socket 测试库',
  );

  const directory = await mkdtemp('/tmp/quant-orderflow-e2e-');
  const socket = join(directory, 'http.sock');
  const backend = spawn(
    process.env.QUANT_ORDERFLOW_E2E_PYTHON || 'python3',
    ['tests/orderflow_browser_fixture.py', directory],
    {
      cwd: root,
      env: {
        PATH: process.env.PATH,
        PYTHONPATH: root,
        PYTHONDONTWRITEBYTECODE: '1',
        PYTHON_DOTENV_DISABLED: '1',
        QUANT_ORDERFLOW_E2E_TEST_DSN: dsn,
      },
      stdio: ['pipe', 'pipe', 'inherit'],
    },
  );
  const closed = new Promise<number | null>((resolve) =>
    backend.once('close', resolve),
  );
  const failure = once(backend, 'error').then(([error]) => {
    throw error;
  });
  const signals = createInterface({ input: backend.stdout });
  const lines = signals[Symbol.asyncIterator]();
  async function expectSignal(signal: string) {
    const actual = await Promise.race([
      lines.next().then(({ value }) => value),
      failure,
    ]);
    expect(actual).toBe(signal);
  }
  backend.stdin.on('error', () => {});
  try {
    await expectSignal('ready');
    expect((await send(socket, statsPath)).status).toBe(401);

    const fixture = await installDemoFixture(page);
    const verified: Array<{ path: string; status: number }> = [];
    const origin = new URL(
      process.env.QUANT_E2E_BASE_URL || 'http://quant-e2e.invalid',
    ).origin;
    let token: string | undefined;
    let identity: unknown;
    await page.route('**/*', async (route) => {
      const browserRequest = route.request();
      const url = new URL(browserRequest.url());
      const method = browserRequest.method();
      if (url.origin !== origin) {
        if (method !== 'GET')
          fixture.unexpected.push('foreign write: ' + method);
        return route.fallback();
      }
      const path = url.pathname;
      if (!path.startsWith('/api/') && !path.startsWith('/auth/'))
        return route.fallback();
      if (
        !(
          (path === '/auth/login' && method === 'POST') ||
          (method === 'GET' && (path === '/auth/me' || path === statsPath))
        )
      ) {
        fixture.unexpected.push(method + ' ' + path);
        return route.abort('blockedbyclient');
      }
      const upstream = await send(
        socket,
        path + url.search,
        method,
        browserRequest.headers().authorization,
        browserRequest.postDataBuffer() ?? undefined,
      );
      if (path === '/auth/login' && upstream.status === 200) {
        token = JSON.parse(upstream.body.toString()).access_token;
      }
      if (path === '/auth/me' && upstream.status === 200) {
        identity = JSON.parse(upstream.body.toString());
      }
      verified.push({ path: path + url.search, status: upstream.status });
      return route.fulfill({
        body: upstream.body,
        contentType: 'application/json; charset=utf-8',
        status: upstream.status,
      });
    });

    await page.addInitScript(() =>
      sessionStorage.setItem('ft_manual_logout', '1'),
    );
    await page.goto('/#/market/orderflow-stats');
    await expect(page).toHaveURL(/#\/auth\/login\?/);
    expect(verified).toEqual([]);
    const form = page.getByRole('form', { name: '用户名密码登录' });
    await form.locator('[autocomplete=username]').fill(username);
    await form
      .locator('[autocomplete=current-password]')
      .fill('synthetic-orderflow-password');
    await form.getByRole('button', { exact: true, name: '登录' }).click();
    await expect(page).toHaveURL(/#\/market\/orderflow-stats$/);
    await expect(
      page.getByRole('heading', { name: '订单流统计' }),
    ).toBeVisible();
    expect(verified).toEqual(
      expect.arrayContaining([
        { path: '/auth/login', status: 200 },
        { path: '/auth/me', status: 200 },
      ]),
    );
    expect(identity).toEqual({ username });

    const cells = page.getByRole('row', { name: /^5m / }).getByRole('cell');
    const btcQuery = '?pair=BTC%2FUSDT%3AUSDT';
    await page.getByLabel('交易对').selectOption('BTC/USDT:USDT');
    await expect
      .poll(() => verified)
      .toContainEqual({ path: statsPath + btcQuery, status: 200 });
    await expect(cells).toHaveText(['1', '0.00%', '0.00%', '未知']);
    expect(token).toBeTruthy();
    const current = await send(
      socket,
      statsPath + btcQuery,
      'GET',
      'Bearer ' + token,
    );
    expect(current.status).toBe(200);
    for (const path of legacyPaths) {
      const legacy = await send(
        socket,
        path + btcQuery,
        'GET',
        'Bearer ' + token,
      );
      expect(legacy.status).toBe(200);
      expect(JSON.parse(legacy.body.toString())).toEqual(
        JSON.parse(current.body.toString()),
      );
    }

    const refresh = page.getByRole('button', { name: '刷新统计' });
    const alert = page.getByRole('alert');
    const statsUrl = origin + statsPath + btcQuery;
    // 等隔离数据库确认故障已生效，再从浏览器发起真实查询。
    backend.stdin.write('interrupt-orderflow\n');
    await expectSignal('orderflow-unavailable');
    const [unavailable] = await Promise.all([
      page.waitForResponse(statsUrl),
      refresh.click(),
    ]);
    expect(unavailable.status()).toBe(503);
    expect(await unavailable.json()).toEqual({
      detail: '数据库暂时不可用，请检查 PostgreSQL 服务',
    });
    await expect(alert).toHaveText(
      '刷新失败。下方为上次读取的结果，请刷新重试。',
    );
    await expect(cells).toHaveText(['1', '0.00%', '0.00%', '未知']);

    backend.stdin.write('restore-orderflow\n');
    await expectSignal('orderflow-available');
    const [recovered] = await Promise.all([
      page.waitForResponse(statsUrl),
      refresh.click(),
    ]);
    expect(recovered.status()).toBe(200);
    expect(await recovered.request().headerValue('authorization')).toBe(
      'Bearer ' + token,
    );
    expect(await recovered.json()).toEqual(JSON.parse(current.body.toString()));
    await expect(alert).toHaveCount(0);
    await expect(cells).toHaveText(['1', '0.00%', '0.00%', '未知']);

    await page.getByLabel('交易对').selectOption('ETH/USDT:USDT');
    await expect
      .poll(() => verified)
      .toContainEqual({
        path: statsPath + '?pair=ETH%2FUSDT%3AUSDT',
        status: 200,
      });
    await expect(cells).toHaveText(['0', '未知', '未知', '未知']);
    expect(fixture.mutations).toEqual([]);
    expect(fixture.pageErrors).toEqual([]);
    expect(fixture.unexpected).toEqual([]);
  } finally {
    backend.stdin.end();
    const cleanup = setTimeout(() => backend.kill('SIGKILL'), 8_000);
    try {
      await closed;
    } finally {
      signals.close();
      clearTimeout(cleanup);
      await rm(directory, { force: true, recursive: true });
    }
  }
  expect(await closed).toBe(0);
});
