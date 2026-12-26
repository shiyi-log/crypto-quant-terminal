import { createApp } from 'vue';

import { afterEach, expect, it, vi } from 'vitest';

import {
  getQuantHealth,
  getQuantSignals,
  getQuantUniverse,
  quantRequest,
} from '#/api/quant';

import Overview from '../overview.vue';
import Resource from '../resource.vue';
import SignalField from '../signal-field.vue';

vi.mock('@vben/icons', () => ({ IconifyIcon: () => null }));
vi.mock('vue-router', () => ({
  useRoute: () => ({ meta: { resource: 'health' } }),
  useRouter: () => ({ push: vi.fn() }),
}));

afterEach(() => vi.restoreAllMocks());

const denied = {
  code: 'region_unavailable',
  http_status: 451,
  message: 'do not render upstream details',
};
const unavailable = {
  error: denied,
  items: [],
  source: 'binance_usdm_public',
  status: 'unavailable',
};

it('allows a full 45 second refresh only on the two market requests', async () => {
  const get = vi.spyOn(quantRequest, 'get').mockResolvedValue({});
  await Promise.all([getQuantUniverse(), getQuantSignals(), getQuantHealth()]);
  const timeouts = new Map(
    get.mock.calls.map(([url, config]) => [
      url,
      config?.timeout ?? quantRequest.instance.defaults.timeout,
    ]),
  );
  expect(timeouts.get('/universe')).toBeGreaterThan(45_000);
  expect(timeouts.get('/signals')).toBeGreaterThan(45_000);
  expect(timeouts.get('/health')).toBe(10_000);
});

it('reads health after both market requests and clears the 451 notice on recovery', async ({
  onTestFinished,
}) => {
  let release!: () => void;
  const pending = new Promise<void>((resolve) => {
    release = resolve;
  });
  let blocked = true;
  const health = vi.fn();
  vi.spyOn(quantRequest, 'get').mockImplementation(async (url) => {
    if (url === '/signals' || url === '/universe') {
      if (url === '/universe') await pending;
      return blocked ? unavailable : { items: [], status: 'ok' };
    }
    if (url === '/health') {
      health();
      return blocked
        ? { connected: false, market_data: denied, status: 'unavailable' }
        : { connected: true, status: 'ok' };
    }
    return {};
  });
  const app = createApp(Overview);
  const el = document.createElement('div');
  app.mount(el);
  onTestFinished(() => app.unmount());
  await Promise.resolve();
  expect(health).not.toHaveBeenCalled();
  release();
  await vi.waitFor(() => {
    expect(health).toHaveBeenCalledOnce();
    expect(el.textContent).toContain('HTTP 451');
    expect(el.textContent).toContain('地区');
    expect(el.textContent).toContain('量化 API已连接');
    expect(el.textContent).toContain('公共行情不可用');
    expect(el.textContent).not.toContain(denied.message);
  });
  blocked = false;
  el.querySelector<HTMLButtonElement>('.refresh-button')?.click();
  await vi.waitFor(() => {
    expect(health).toHaveBeenCalledTimes(2);
    expect(el.textContent).not.toContain('HTTP 451');
    expect(el.textContent).toContain('公共行情已连接');
  });
});

it('keeps fresh public signals visible when the private portfolio cannot be read', async ({
  onTestFinished,
}) => {
  vi.spyOn(quantRequest, 'get').mockImplementation(async (url) => {
    if (url === '/portfolio') throw new Error('HTTP 403');
    if (url === '/health') return { connected: true, status: 'degraded' };
    if (url === '/signals') {
      return {
        items: [{ rank: 1, score: '0.5', side: 'long', symbol: 'BTCUSDT' }],
        status: 'ok',
      };
    }
    return { items: [] };
  });
  const el = document.createElement('div');
  const app = createApp(Overview);
  app.mount(el);
  onTestFinished(() => app.unmount());
  await vi.waitFor(() => expect(el.textContent).toContain('HTTP 403'));
  expect(el.textContent).not.toContain('市场数据暂不可用');
  expect(el.textContent).toContain('公共行情已连接');
  expect(el.querySelector('.signal-field__symbol')?.textContent).toBe(
    'BTCUSDT',
  );
  expect(el.querySelector('.signal-field__targets')?.textContent).toContain(
    '目标组合未知',
  );
});

it('distinguishes an upstream 451 from a disconnected local API', async ({
  onTestFinished,
}) => {
  vi.spyOn(quantRequest, 'get').mockResolvedValue({
    connected: false,
    market_data: denied,
    source: 'binance_usdm_public',
    status: 'unavailable',
  });
  const el = document.createElement('div');
  const app = createApp(Resource);
  app.mount(el);
  onTestFinished(() => app.unmount());
  await vi.waitFor(() => expect(el.textContent).toContain('HTTP 451'));
  expect(el.textContent).not.toContain('未连接到量化服务');
  expect(el.textContent).not.toContain(denied.message);
});

it('distinguishes a healthy standby from trading readiness on both pages', async ({
  onTestFinished,
}) => {
  vi.spyOn(quantRequest, 'get').mockImplementation(async (url) =>
    url === '/health'
      ? {
          connected: true,
          runtime: {
            can_trade: false,
            services: {
              demo: {
                execution_composed: true,
                execution_ready: false,
                reason: 'demo_execution_standby',
                state: 'standby',
              },
            },
          },
          status: 'ok',
        }
      : { items: [] },
  );
  for (const page of [Resource, Overview]) {
    const el = document.createElement('div');
    const app = createApp(page);
    app.mount(el);
    onTestFinished(() => app.unmount());
    await vi.waitFor(() =>
      expect(el.textContent).toContain('Demo 执行已接入，自动交易关闭'),
    );
    expect(el.textContent).not.toContain('部分功能受限');
  }
});

it('keeps a visible signal color when its direction is missing', ({
  onTestFinished,
}) => {
  const el = document.createElement('div');
  const app = createApp(SignalField, {
    signals: [
      {
        rank: 1,
        score: '0',
        side: undefined,
        symbol: 'UNKNOWNUSDT',
      },
    ],
    targets: null,
    focused: '',
    paused: false,
  });
  app.mount(el);
  onTestFinished(() => app.unmount());
  expect(
    el.querySelector('.signal-field__signal')?.getAttribute('style'),
  ).toContain('var(--qt-neutral)');
});
