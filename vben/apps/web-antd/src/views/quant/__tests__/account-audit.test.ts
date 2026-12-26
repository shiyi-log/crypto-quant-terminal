import { readFileSync } from 'node:fs';

import { createApp, nextTick } from 'vue';

import { afterEach, expect, it, vi } from 'vitest';

import { quantRequest } from '#/api/quant';

import Overview from '../overview.vue';
import Resource from '../resource.vue';

const route = vi.hoisted(() => ({ meta: { resource: 'reconciliation' } }));
vi.mock('@vben/icons', () => ({ IconifyIcon: () => null }));
vi.mock('vue-router', () => ({
  useRoute: () => route,
  useRouter: () => ({ push: vi.fn() }),
}));
afterEach(() => vi.restoreAllMocks());

it.each([
  ['orders', 'disabled', [], false],
  ['fills', 'blocked', [], false],
  ['fees', 'unavailable', [], false],
  ['orders', 'ok', null, false],
  ['fees', 'partial', [], true],
  ['fills', 'ok', [], true],
] as const)('distinguishes %s status %s from a verified empty result', async (
  resource, status, items, known,
) => {
  route.meta.resource = resource;
  vi.spyOn(quantRequest, 'get').mockResolvedValue({ status, items });
  const app = createApp(Resource);
  const el = document.createElement('div');
  app.mount(el);
  try {
    await vi.waitFor(() => expect(el.querySelector('.empty-card')).toBeTruthy());
    expect(el.textContent?.includes('接口确认暂无记录')).toBe(known);
    expect(el.textContent?.includes('接口尚未提供记录')).toBe(!known);
  } finally {
    app.unmount();
  }
});

it('keeps third-party scripts out of the account dashboard', () => {
  const html = readFileSync('apps/web-antd/index.html', 'utf8');
  expect(html).not.toContain('hm.baidu.com');
});

it('renders each check, missing baseline and non-applicable protection without raw records', async ({
  onTestFinished,
}) => {
  route.meta.resource = 'reconciliation';
  vi.spyOn(quantRequest, 'get').mockResolvedValue({
    status: 'partial',
    source: 'binance_usdm_demo',
    as_of_ms: Date.now(),
    fresh: true,
    items: [{ id: 'balance', status: 'matched', private: 'do-not-display' }],
    issues: ['ledger_baseline_missing', 'fill_history_scope_limited'],
    protection: { status: 'not_applicable', regular_count: 0, algo_count: 0 },
  });
  const app = createApp(Resource);
  const el = document.createElement('div');
  app.mount(el);
  onTestFinished(() => app.unmount());
  await vi.waitFor(() => {
    expect(el.textContent).toContain('部分核对');
    expect(el.textContent).toContain('USDT 余额');
    expect(el.textContent).toContain('缺少独立账本基线');
    expect(el.textContent).toContain('无持仓，无需保护');
    expect(el.textContent).not.toContain('do-not-display');
  });
});

it('does not present a risk policy as observed protection', async ({ onTestFinished }) => {
  vi.spyOn(quantRequest, 'get').mockImplementation(async (url) =>
    url === '/risk' ? { maintain_protection: true } : {},
  );
  const app = createApp(Overview);
  const el = document.createElement('div');
  app.mount(el);
  onTestFinished(() => app.unmount());
  await new Promise((resolve) => setTimeout(resolve, 0));
  await nextTick();
  await vi.waitFor(() => {
    expect(el.textContent).toContain('保护单状态未知');
    expect(el.textContent).not.toContain('维持中');
  });
});

it('shows missing protection per position and expires old results', async ({ onTestFinished }) => {
  route.meta.resource = 'account';
  let stale = false;
  vi.spyOn(quantRequest, 'get').mockImplementation(async () => ({
    source: 'binance_usdm_demo',
    positions: [{ symbol: 'BTCUSDT', side: 'short' }],
    reconciliation: {
      as_of_ms: Date.now() - (stale ? 65_000 : 0),
      fresh: true,
      status: 'mismatch',
      protection: {
        status: 'missing',
        items: [{ symbol: 'BTCUSDT', side: 'short', status: 'missing' }],
      },
    },
  }));
  const app = createApp(Resource);
  const el = document.createElement('div');
  app.mount(el);
  onTestFinished(() => app.unmount());
  await vi.waitFor(() => expect(el.textContent).toContain('缺少止损单'));
  stale = true;
  el.querySelector<HTMLButtonElement>('.refresh-button')?.click();
  await vi.waitFor(() => {
    expect(el.textContent).toContain('快照已过期');
    expect(el.textContent).not.toContain('缺少止损单');
  });
});
