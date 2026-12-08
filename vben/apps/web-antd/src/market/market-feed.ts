export type Feed = 'archive' | 'snapshot';
export type Pair = 'BTC/USDT:USDT' | 'ETH/USDT:USDT' | 'TRX/USDT:USDT';
export type Timeframe = '1h' | '4h' | '5m' | '15m';

export interface MarketScope {
  pair: Pair;
  source: Feed;
  timeframe: Timeframe;
}

export interface Candle {
  close: number;
  date: string;
  high: number;
  low: number;
  open: number;
  time: number;
  volume: number;
}

type MarketSource = 'binance-futures' | 'postgresql:binance-futures';
type MarketErrorCode = 'expired' | 'forbidden' | 'invalid' | 'unavailable';

export interface MarketSnapshot {
  candles: readonly Candle[];
  lastCandleAt: null | string;
  receivedAt: number;
  source: MarketSource;
}

export class MarketError extends Error {
  readonly code: MarketErrorCode;

  constructor(code: MarketErrorCode) {
    super(code);
    this.name = 'MarketError';
    this.code = code;
  }
}

const columns = ['date', 'open', 'high', 'low', 'close', 'volume'] as const;
const rowLimit = 80;
export const timeframeMs: Record<Timeframe, number> = {
  '1h': 3_600_000,
  '4h': 14_400_000,
  '5m': 300_000,
  '15m': 900_000,
};

function asRecord(value: unknown): null | Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function asNumber(value: unknown): null | number {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function parseSnapshot(body: unknown, scope: MarketScope, source: MarketSource): MarketSnapshot {
  const payload = asRecord(body);
  if (
    !payload ||
    payload.pair !== scope.pair ||
    payload.timeframe !== scope.timeframe ||
    payload.source !== source ||
    !Array.isArray(payload.columns) ||
    !Array.isArray(payload.data) ||
    payload.length !== payload.data.length ||
    payload.data.length > rowLimit
  ) {
    throw new MarketError('invalid');
  }

  const responseColumns: unknown[] = payload.columns;
  function indexOf(column: (typeof columns)[number]) {
    const index = responseColumns.indexOf(column);
    if (index === -1 || index !== responseColumns.lastIndexOf(column)) {
      throw new MarketError('invalid');
    }
    return index;
  }
  const dateIndex = indexOf('date');
  const openIndex = indexOf('open');
  const highIndex = indexOf('high');
  const lowIndex = indexOf('low');
  const closeIndex = indexOf('close');
  const volumeIndex = indexOf('volume');
  let previousTime = Number.NEGATIVE_INFINITY;
  const candles = payload.data.map((row: unknown): Candle => {
    if (!Array.isArray(row)) throw new MarketError('invalid');
    const date: unknown = row[dateIndex];
    const time = typeof date === 'string' ? Date.parse(date) : Number.NaN;
    const open = asNumber(row[openIndex]);
    const high = asNumber(row[highIndex]);
    const low = asNumber(row[lowIndex]);
    const close = asNumber(row[closeIndex]);
    const volume = asNumber(row[volumeIndex]);
    const canonicalDate = Number.isFinite(time) ? new Date(time).toISOString() : null;
    // K 线不能缺字段、重复或倒序；拒绝有误的批次，避免画成正常空行情。
    if (
      typeof date !== 'string' ||
      !canonicalDate ||
      (date !== canonicalDate && date !== canonicalDate.replace('.000Z', 'Z')) ||
      time <= previousTime ||
      open === null ||
      high === null ||
      low === null ||
      close === null ||
      volume === null ||
      low <= 0 ||
      low > Math.min(open, close) ||
      high < Math.max(open, close) ||
      volume < 0
    ) {
      throw new MarketError('invalid');
    }
    previousTime = time;
    return { close, date, high, low, open, time, volume };
  });
  const lastCandleAt = candles.at(-1)?.date ?? null;
  if (payload.last_candle !== lastCandleAt) throw new MarketError('invalid');
  return { candles, lastCandleAt, receivedAt: Date.now(), source };
}

export async function getMarketSnapshot(
  scope: MarketScope,
  token: string,
  signal: AbortSignal,
  fetcher = fetch,
): Promise<MarketSnapshot> {
  if (!token.trim()) throw new MarketError('expired');
  const archive = scope.source === 'archive';
  const source = archive ? 'postgresql:binance-futures' : 'binance-futures';
  const query = new URLSearchParams({
    pair: scope.pair,
    timeframe: scope.timeframe,
    limit: String(rowLimit),
  });
  if (archive) query.set('exchange', 'binance');
  let response: Response;
  try {
    // 只使用同源认证代理；不接受重定向，也不直接调用交易所。
    response = await fetcher(`/api/locals/${archive ? 'ohlcv' : 'klines'}?${query}`, {
      cache: 'no-store',
      headers: { Accept: 'application/json', Authorization: `Bearer ${token}` },
      method: 'GET',
      redirect: 'error',
      signal,
    });
  } catch (error) {
    if (signal.aborted) throw error;
    throw new MarketError('unavailable');
  }
  if (response.status === 401) throw new MarketError('expired');
  if (response.status === 403) throw new MarketError('forbidden');
  if (archive && response.status === 404) {
    const body = asRecord(await response.json().catch(() => null));
    // 通用路由 404 不能当作数据库无记录。
    if (body?.detail === `数据库尚无 binance futures ${scope.pair} ${scope.timeframe} 行情`) {
      return { candles: [], lastCandleAt: null, receivedAt: Date.now(), source };
    }
  }
  if (!response.ok) throw new MarketError('unavailable');
  const body: unknown = await response.json().catch(() => null);
  return parseSnapshot(body, scope, source);
}

export function isSnapshotStale(
  snapshot: MarketSnapshot,
  timeframe: Timeframe,
  now: number,
  refreshFailed = false,
): boolean {
  const latest = snapshot.candles.at(-1);
  // 一根 K 线可以仍在形成；超过两个周期才标为过期。刷新失败则立即注明旧数据。
  return !!latest && (refreshFailed || now - latest.time >= 2 * timeframeMs[timeframe]);
}
