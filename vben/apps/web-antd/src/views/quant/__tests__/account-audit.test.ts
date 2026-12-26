import { readFileSync } from 'node:fs';

import { createApp, nextTick } from 'vue';

import { afterEach, expect, it, vi } from 'vitest';

import { quantRequest } from '#/api/quant';

import { evidenceExpired } from '../account-audit';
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

it.each(['account', 'reconciliation', 'risk', 'overview'])(
  'expires stop coverage at the exact deadline on %s without a refresh',
  async (resource) => {
    vi.useFakeTimers();
    route.meta.resource = resource;
    const audit = {
      as_of_ms: Date.now(),
      expires_at_ms: Date.now() + 751,
      fresh: true,
      protection: { status: 'covered' },
    };
    const get = vi.spyOn(quantRequest, 'get').mockImplementation(async (url) => {
      if (url === '/account') return { reconciliation: audit };
      if (url === '/risk' || url === '/reconciliation') return audit;
      return {};
    });
    const app = createApp(resource === 'overview' ? Overview : Resource);
    const el = document.createElement('div');
    try {
      app.mount(el);
      await vi.advanceTimersByTimeAsync(0);
      const requests = get.mock.calls.length;
      await vi.advanceTimersByTimeAsync(750);
      expect(el.textContent).toContain('止损单已覆盖');
      await vi.advanceTimersByTimeAsync(1);
      expect(el.textContent).not.toContain('止损单已覆盖');
      expect(el.textContent).toContain(
        resource === 'overview' ? '未知（快照已过期）' : '保护单状态未知',
      );
      expect(get).toHaveBeenCalledTimes(requests);
    } finally {
      app.unmount();
      vi.useRealTimers();
    }
  },
);

it('rejects unverified coverage and caps every deadline at the snapshot lifetime', () => {
  const now = Date.now();
  const audit = { as_of_ms: now, protection: { status: 'covered' } };
  expect(evidenceExpired(audit, now)).toBe(true);
  expect(evidenceExpired({ ...audit, expires_at_ms: null }, now)).toBe(true);
  const later = { ...audit, expires_at_ms: now + 90_000 };
  expect(evidenceExpired(later, now + 60_000)).toBe(false);
  expect(evidenceExpired(later, now + 60_001)).toBe(true);
});

it.each(['risk', 'overview'])(
  'expires partial risk reasons independently of the account on %s',
  async (resource) => {
    vi.useFakeTimers();
    route.meta.resource = resource;
    const risk = {
      as_of_ms: Date.now(),
      expires_at_ms: Date.now() + 751,
      protection: { status: 'partial' },
      reasons: ['account_equity_unknown', 'protection_partial'],
    };
    vi.spyOn(quantRequest, 'get').mockImplementation(async (url) => {
      if (url === '/risk') return risk;
      return {};
    });
    const app = createApp(resource === 'overview' ? Overview : Resource);
    const el = document.createElement('div');
    try {
      app.mount(el);
      await vi.advanceTimersByTimeAsync(750);
      const reasons = el.querySelector('.risk-reasons, .reason-card');
      expect(reasons?.textContent).toMatch(/止损单部分覆盖|protection_partial/);
      await vi.advanceTimersByTimeAsync(1);
      expect(el.textContent).not.toMatch(/止损单部分覆盖|protection_partial/);
      expect(reasons?.textContent).toContain('account_equity_unknown');
      expect(reasons?.textContent).toContain('止损单状态未知');
    } finally {
      app.unmount();
      vi.useRealTimers();
    }
  },
);
