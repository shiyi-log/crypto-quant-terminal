import { FT_API_URL, FT_TOKEN_KEY } from '#/api/freqtrade/client';
import { handleSessionExpired } from '#/api/session';

export type MarketSource = 'archive' | 'live';
export type MarketQuality = 'empty' | 'ready' | 'stale';

export interface MarketCandle {
  close: number;
  high: number;
  low: number;
  open: number;
  time: string;
  volume: number;
}
export interface MarketSnapshot {
  asOf: string | null;
  candles: MarketCandle[];
  errorCode: null | string;
  lastCandle: string | null;
  pair: string;
  quality: MarketQuality;
  source: string;
  timeframe: string;
  reason: string | null;
}

export class MarketRequestError extends Error {
  constructor(
    readonly status: number,
    readonly errorCode: string,
  ) {
    super(errorCode);
    this.name = 'MarketRequestError';
  }
}

type ApiPayload = {
  columns?: unknown;
  data?: unknown;
  last_candle?: unknown;
  pair?: unknown;
  source?: unknown;
  timeframe?: unknown;
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function finite(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function errorCodeFor(status: number) {
  if (status === 401) return 'unauthorized';
  if (status === 403) return 'forbidden';
  if (status === 404) return 'empty';
  if (status === 502 || status === 503) return 'upstream_unavailable';
  return 'request_failed';
}

function parseSnapshot(value: unknown, requestedPair: string, requestedTimeframe: string): MarketSnapshot {
  if (!isRecord(value)) throw new Error('invalid_market_payload');
  const payload = value as ApiPayload;
  const rows = Array.isArray(payload.data) ? payload.data : [];
  if (!Array.isArray(payload.columns)) throw new Error('invalid_market_payload');
  if (!Array.isArray(payload.data) || typeof payload.source !== 'string') {
    throw new Error('invalid_market_payload');
  }
  const columns = payload.columns.map(String);
  const requiredColumns = ['date', 'open', 'high', 'low', 'close', 'volume'];
  if (requiredColumns.some((column) => !columns.includes(column))) {
    throw new Error('invalid_market_payload');
  }
  if (typeof payload.pair !== 'string' || payload.pair !== requestedPair
      || typeof payload.timeframe !== 'string' || payload.timeframe !== requestedTimeframe) {
    throw new Error('invalid_market_identity');
  }
  const index = new Map(columns.map((column, position) => [column, position]));
  const candles = rows.flatMap((row): MarketCandle[] => {
    if (!Array.isArray(row)) return [];
    const time = row[index.get('date') ?? 0];
    const open = finite(row[index.get('open') ?? 1]);
    const high = finite(row[index.get('high') ?? 2]);
    const low = finite(row[index.get('low') ?? 3]);
    const close = finite(row[index.get('close') ?? 4]);
    const volume = finite(row[index.get('volume') ?? 5]);
    if (typeof time !== 'string' || open === null || high === null || low === null || close === null || volume === null) return [];
    return [{ close, high, low, open, time, volume }];
  });
  const lastCandle = typeof payload.last_candle === 'string' ? payload.last_candle : candles.at(-1)?.time ?? null;
  return {
    asOf: lastCandle,
    candles,
    errorCode: null,
    lastCandle,
    pair: payload.pair,
    quality: candles.length > 0 ? 'ready' : 'empty',
    source: typeof payload.source === 'string' ? payload.source : 'unknown',
    timeframe: payload.timeframe,
    reason: candles.length > 0 ? null : 'no_rows_returned',
  };
}

export async function getMarketSnapshot(
  pair: string,
  timeframe: string,
  signal: AbortSignal,
  options: { limit?: number; source?: MarketSource } = {},
): Promise<MarketSnapshot> {
  const token = localStorage.getItem(FT_TOKEN_KEY) ?? '';
  if (!token) {
    await handleSessionExpired(token);
    throw new MarketRequestError(401, 'unauthorized');
  }
  const source = options.source ?? 'live';
  const endpoint = source === 'live' ? '/locals/klines' : '/locals/ohlcv';
  const params = new URLSearchParams({
    limit: String(Math.max(1, Math.min(options.limit ?? 120, 1000))),
    pair,
    timeframe,
  });
  const response = await fetch(`${FT_API_URL.replace(/\/+$/, '')}${endpoint}?${params}`, {
    cache: 'no-store',
    headers: { Accept: 'application/json', Authorization: `Bearer ${token}` },
    signal: AbortSignal.any([signal, AbortSignal.timeout(10_000)]),
  });
  if (!response.ok) {
    if (response.status === 401) await handleSessionExpired(token);
    throw new MarketRequestError(response.status, errorCodeFor(response.status));
  }
  if (localStorage.getItem(FT_TOKEN_KEY) !== token) throw new MarketRequestError(401, 'unauthorized');
  try {
    return parseSnapshot(await response.json(), pair, timeframe);
  } catch (error) {
    if (error instanceof MarketRequestError) throw error;
    throw new MarketRequestError(502, 'invalid_market_payload');
  }
}
