import { describe, expect, it, vi } from 'vitest';

import { getMarketSnapshot, isSnapshotStale } from './market-feed';

const scope = { pair: 'BTC/USDT:USDT', source: 'snapshot', timeframe: '1h' } as const;
const archive = { ...scope, source: 'archive' } as const;
const candleAt = '2026-12-08T02:00:00Z';
const snapshot = {
  columns: ['date', 'open', 'high', 'low', 'close', 'volume'],
  data: [[candleAt, 91_250, 91_700, 90_950, 91_540, 0]],
  last_candle: candleAt,
  length: 1,
  pair: scope.pair,
  source: 'binance-futures',
  timeframe: scope.timeframe,
};

function response(body: unknown, status = 200) {
  return vi.fn(async () => Response.json(body, { status }));
}

function load(fetcher: typeof fetch, request = scope as typeof archive | typeof scope) {
  return getMarketSnapshot(request, 'test-token', new AbortController().signal, fetcher);
}

describe('行情接口合同', () => {
  it('用同源 Bearer 请求真实快照，并保留实际零成交量', async () => {
    const fetcher = response(snapshot);
    const result = await load(fetcher);
    expect(fetcher).toHaveBeenCalledWith(
      '/api/locals/klines?pair=BTC%2FUSDT%3AUSDT&timeframe=1h&limit=80',
      expect.objectContaining({
        headers: expect.objectContaining({ Authorization: 'Bearer test-token' }),
        method: 'GET',
        redirect: 'error',
      }),
    );
    expect(result.lastCandleAt).toBe(candleAt);
    expect(result.candles[0]?.volume).toBe(0);
    expect(result.source).toBe('binance-futures');
  });

  it('拒绝交易对、数据来源、列或时间顺序出错的响应', async () => {
    await expect(load(response({ ...snapshot, pair: 'ETH/USDT:USDT' }))).rejects.toMatchObject({
      code: 'invalid',
    });
    await expect(
      load(response({ ...snapshot, source: 'postgresql:binance-futures' })),
    ).rejects.toMatchObject({ code: 'invalid' });
    await expect(load(response({ ...snapshot, columns: ['open', 'date'] }))).rejects.toMatchObject({
      code: 'invalid',
    });
    await expect(
      load(response({ ...snapshot, data: [snapshot.data[0], snapshot.data[0]], length: 2 })),
    ).rejects.toMatchObject({ code: 'invalid' });
  });

  it('区分暂时无归档、404 路由错误和服务不可用', async () => {
    await expect(
      load(response({ detail: '数据库尚无 binance futures BTC/USDT:USDT 1h 行情' }, 404), archive),
    ).resolves.toMatchObject({
      candles: [],
      lastCandleAt: null,
      source: 'postgresql:binance-futures',
    });
    await expect(load(response({ detail: 'Not Found' }, 404), archive)).rejects.toMatchObject({
      code: 'unavailable',
    });
    await expect(load(response({}, 503), archive)).rejects.toMatchObject({ code: 'unavailable' });
  });

  it('区分登录过期和访问受限', async () => {
    await expect(load(response({}, 401))).rejects.toMatchObject({ code: 'expired' });
    await expect(load(response({}, 403))).rejects.toMatchObject({ code: 'forbidden' });
  });

  it('用 K 线时间判断过期，不把此刻读到的旧行情当成新行情', async () => {
    const result = await load(response(snapshot));
    expect(isSnapshotStale(result, '1h', Date.parse('2026-12-08T03:20:00Z'))).toBe(false);
    expect(isSnapshotStale(result, '1h', Date.parse('2026-12-08T04:00:00Z'))).toBe(true);
    expect(isSnapshotStale(result, '1h', Date.parse('2026-12-08T02:15:00Z'), true)).toBe(true);
  });
});
