import type { App } from 'vue';

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createApp, h } from 'vue';

import OrderflowStats from './OrderflowStats.vue';

const mocks = vi.hoisted(() => ({
  expireSession: vi.fn(async () => {}),
  fetch: vi.fn<typeof fetch>(),
}));
vi.mock('@vben/hooks', () => ({
  useAppConfig: () => ({ apiURL: '/ftapi/api' }),
}));
vi.mock('#/store', () => ({
  useAuthStore: () => ({ expireSession: mocks.expireSession }),
}));

const path = '/ftapi/api/quant/v1/market/orderflow/surge-stats';
const BTC = 'BTC/USDT:USDT';
const ETH = 'ETH/USDT:USDT';
let app: App | undefined;
let target: HTMLElement;

function mountPage() {
  target = document.createElement('div');
  document.body.append(target);
  app = createApp({ render: () => h(OrderflowStats) });
  app.mount(target);
}

function bucket(total: number, result: null | number) {
  const sampleCount = result === null ? 0 : 1;
  const metrics = {
    actual_fee_rate: null,
    gross_return_mean: result,
    mae_mean: null,
    mfe_mean: null,
    required_fee_rate: null,
    sample_count: sampleCount,
    win_rate: result === null ? null : Number(result > 0),
  };
  return {
    ...metrics,
    horizons: { '5m': metrics, '30m': metrics, '1h': metrics, '4h': metrics },
    invalid: 0,
    known: sampleCount,
    matured: sampleCount,
    statistics_horizon: '1h',
    total,
    unknown: total - sampleCount,
  };
}

function stats(total: number, result: null | number, pair = BTC) {
  const summary = bucket(total, result);
  const byPair = { ...summary, pair };
  return Response.json({
    ...summary,
    by_pair: [byPair],
    limitations: [],
    market: 'futures',
    method_version: 'orderflow-volume-surge-v1',
    pairs: { [pair]: byPair },
    summary,
    timeframe: '5m',
    warmup: { [pair]: { ready: false, required_bars: 288, valid_bars: 93 } },
  });
}

function selectPair(pair: string) {
  const select = target.querySelector<HTMLSelectElement>('#orderflow-pair')!;
  select.value = pair;
  select.dispatchEvent(new Event('change', { bubbles: true }));
}

beforeEach(() => {
  localStorage.setItem('ft_access_token', 'test-session');
  sessionStorage.clear();
  mocks.fetch.mockReset();
  mocks.expireSession.mockClear();
  vi.stubGlobal('fetch', mocks.fetch);
});

afterEach(() => {
  app?.unmount();
  app = undefined;
  target?.remove();
  localStorage.clear();
  vi.unstubAllGlobals();
});

describe('订单流统计工作区', () => {
  it('通过已登录会话读取统计并分别显示真实零值和未知费用', async () => {
    mocks.fetch.mockResolvedValueOnce(stats(3, 0));
    mountPage();

    await vi.waitFor(() => {
      expect(target.textContent).toContain('0.00%');
      expect(target.textContent).toContain('未知');
      expect(target.textContent).toContain('93 / 288');
    });
    expect(mocks.fetch).toHaveBeenCalledWith(
      path,
      expect.objectContaining({
        headers: expect.objectContaining({
          Authorization: 'Bearer test-session',
        }),
        method: 'GET',
      }),
    );
  });

  it('保留当前交易对的样本，忽略上一个请求的迟到响应', async () => {
    let finishFirst!: (response: Response) => void;
    mocks.fetch
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            finishFirst = resolve;
          }),
      )
      .mockResolvedValueOnce(stats(1, 0.0275, ETH));
    mountPage();
    selectPair(ETH);

    await vi.waitFor(() => expect(target.textContent).toContain('2.75%'));
    expect(mocks.fetch.mock.calls[1]?.[0]).toBe(
      path + '?pair=ETH%2FUSDT%3AUSDT',
    );
    expect(mocks.fetch.mock.calls[0]?.[1]?.signal?.aborted).toBe(true);
    finishFirst(stats(3, 0.1));
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(target.textContent).toContain('2.75%');
    expect(target.textContent).not.toContain('10.00%');
  });

  it('读取失败时提供重试入口，空结果显示无观测状态', async () => {
    mocks.fetch
      .mockResolvedValueOnce(
        Response.json({ detail: 'offline' }, { status: 503 }),
      )
      .mockResolvedValueOnce(stats(0, null));
    mountPage();

    await vi.waitFor(() =>
      expect(target.querySelector('[role="alert"]')).not.toBeNull(),
    );
    target.querySelector<HTMLButtonElement>('#orderflow-refresh')!.click();
    await vi.waitFor(() =>
      expect(target.textContent).toContain('暂无突增观测'),
    );
    expect(target.querySelector('[role="alert"]')).toBeNull();
    expect(target.textContent).not.toContain('0.00%');
  });

  it('会话过期时调用现有处理流程并清除已加载的统计', async () => {
    mocks.fetch
      .mockResolvedValueOnce(stats(3, 0.7))
      .mockResolvedValueOnce(Response.json({}, { status: 401 }));
    mountPage();

    await vi.waitFor(() => expect(target.textContent).toContain('70.00%'));
    target.querySelector<HTMLButtonElement>('#orderflow-refresh')!.click();
    await vi.waitFor(() => expect(mocks.expireSession).toHaveBeenCalledOnce());
    expect(localStorage.getItem('ft_access_token')).toBeNull();
    expect(target.textContent).not.toContain('70.00%');
  });
});
