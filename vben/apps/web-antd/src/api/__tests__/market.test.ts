import { beforeEach, describe, expect, it, vi } from 'vitest';

import { getMarketSnapshot } from '../market';
import { FT_TOKEN_KEY } from '../session';

const mocks = vi.hoisted(() => ({
  expireSession: vi.fn(),
  fetch: vi.fn(),
}));

vi.mock('@vben/hooks', () => ({
  useAppConfig: () => ({ apiURL: 'http://127.0.0.1:8890/api' }),
}));
vi.mock('#/store', () => ({
  useAuthStore: () => ({ expireSession: mocks.expireSession }),
}));

describe('market snapshot client', () => {
  beforeEach(() => {
    localStorage.clear();
    vi.clearAllMocks();
    localStorage.setItem(FT_TOKEN_KEY, 'market-token');
    vi.stubGlobal('fetch', mocks.fetch);
  });

  it('maps service columns to a typed live snapshot', async () => {
    mocks.fetch.mockResolvedValue({
      json: async () => ({
        columns: ['date', 'open', 'high', 'low', 'close', 'volume'],
        data: [['2026-12-07T10:00:00Z', 100, 105, 99, 104, 12]],
        last_candle: '2026-12-07T10:00:00Z',
        pair: 'BTC/USDT:USDT',
        source: 'binance-futures',
        timeframe: '15m',
      }),
      ok: true,
      status: 200,
    });

    const result = await getMarketSnapshot(
      'BTC/USDT:USDT',
      '15m',
      new AbortController().signal,
    );

    expect(result.quality).toBe('ready');
    expect(result.candles[0]).toEqual({
      close: 104,
      high: 105,
      low: 99,
      open: 100,
      time: '2026-12-07T10:00:00Z',
      volume: 12,
    });
    expect(mocks.fetch).toHaveBeenCalledWith(
      'http://127.0.0.1:8890/api/locals/klines?limit=120&pair=BTC%2FUSDT%3AUSDT&timeframe=15m',
      expect.objectContaining({ headers: { Accept: 'application/json', Authorization: 'Bearer market-token' } }),
    );
  });

  it('keeps an empty archive explicit instead of fabricating candles', async () => {
    mocks.fetch.mockResolvedValue({
      json: async () => ({ columns: ['date', 'open', 'high', 'low', 'close', 'volume'], data: [], pair: 'BTC/USDT:USDT', source: 'postgresql:binance-futures', timeframe: '1h' }),
      ok: true,
      status: 200,
    });

    const result = await getMarketSnapshot(
      'BTC/USDT:USDT',
      '1h',
      new AbortController().signal,
      { source: 'archive' },
    );

    expect(result.quality).toBe('empty');
    expect(mocks.fetch.mock.calls[0]?.[0]).toContain('/locals/ohlcv?');
  });

  it('exposes authorization and upstream errors to the page', async () => {
    mocks.fetch.mockResolvedValue({ ok: false, status: 503 });

    await expect(
      getMarketSnapshot('BTC/USDT:USDT', '5m', new AbortController().signal),
    ).rejects.toMatchObject({
      errorCode: 'upstream_unavailable',
      status: 503,
    });
  });
});
