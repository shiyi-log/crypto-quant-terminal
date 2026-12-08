import { afterEach, describe, expect, it, vi } from 'vitest';
import { createApp, nextTick } from 'vue';

import type { MarketSnapshot } from './market-feed';

import { getMarketSnapshot, MarketError } from './market-feed';
import MarketWorkspace from './MarketWorkspace.vue';

vi.mock('./market-feed', async (importOriginal) => ({
  ...(await importOriginal<typeof import('./market-feed')>()),
  getMarketSnapshot: vi.fn(),
}));

const getSnapshot = vi.mocked(getMarketSnapshot);
let cleanup: (() => void) | undefined;

afterEach(() => {
  cleanup?.();
  vi.resetAllMocks();
});

function mount() {
  const host = document.createElement('div');
  const expired = vi.fn();
  document.body.append(host);
  const app = createApp(MarketWorkspace, { onExpired: expired, token: 'test-token' });
  app.mount(host);
  cleanup = () => {
    app.unmount();
    host.remove();
  };
  return { expired, host };
}

function result(close: number): MarketSnapshot {
  const time = Math.floor(Date.now() / 3_600_000) * 3_600_000;
  const date = new Date(time).toISOString();
  return {
    candles: [{ close, date, high: close, low: close, open: close, time, volume: 0 }],
    lastCandleAt: date,
    receivedAt: Date.now(),
    source: 'binance-futures',
  };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

async function settle() {
  await Promise.resolve();
  await nextTick();
}

describe('行情页请求状态', () => {
  it('切换交易对时取消旧请求，忽略仍然返回的旧价格', async () => {
    const previous = deferred<MarketSnapshot>();
    getSnapshot.mockReturnValueOnce(previous.promise).mockResolvedValueOnce(result(2510));
    const { host } = mount();
    const pair = host.querySelector('select')!;
    pair.value = 'ETH/USDT:USDT';
    pair.dispatchEvent(new Event('change'));
    await settle();
    await settle();
    expect(getSnapshot.mock.calls[0]?.[2].aborted).toBe(true);
    expect(host.textContent).toContain('2,510.00');
    previous.resolve(result(91540));
    await settle();
    expect(host.textContent).not.toContain('91,540.00');
  });

  it('刷新失败时保留上一次结果，接到 401 后清除并通知会话层', async () => {
    getSnapshot
      .mockResolvedValueOnce(result(91540))
      .mockRejectedValueOnce(new MarketError('unavailable'))
      .mockRejectedValueOnce(new MarketError('expired'));
    const { expired, host } = mount();
    await settle();
    const refresh = host.querySelector('button')!;
    refresh.click();
    await settle();
    expect(host.querySelector('[role=status]')?.textContent).toBe('行情已过期');
    expect(host.textContent).toContain('91,540.00');
    refresh.click();
    await settle();
    expect(host.textContent).not.toContain('91,540.00');
    expect(expired).toHaveBeenCalledOnce();
  });
});
