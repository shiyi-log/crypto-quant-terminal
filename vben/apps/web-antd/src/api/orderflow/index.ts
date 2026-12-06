import { useAppConfig } from '@vben/hooks';

import { FT_TOKEN_KEY, handleSessionExpired } from '../session';

const { apiURL } = useAppConfig(import.meta.env, import.meta.env.PROD);
const statsURL =
  (apiURL || '/api').replace(/\/+$/, '') +
  '/quant/v1/market/orderflow/surge-stats';
const horizons = ['5m', '30m', '1h', '4h'] as const;

export type OrderflowPair = '' | 'BTC/USDT:USDT' | 'ETH/USDT:USDT';

export class OrderflowRequestError extends Error {
  constructor(readonly status: number) {
    super('Orderflow statistics request failed');
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function numberOrUnknown(value: unknown): null | number {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function count(value: unknown): null | number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0
    ? value
    : null;
}

function decodeStats(body: unknown) {
  if (
    !isRecord(body) ||
    body.market !== 'futures' ||
    body.timeframe !== '5m' ||
    !isRecord(body.summary) ||
    typeof body.method_version !== 'string'
  ) {
    throw new Error('Invalid orderflow statistics response');
  }
  const { summary, warmup } = body;
  const total = count(summary.total);
  if (total === null) {
    throw new Error('Invalid orderflow observation total');
  }
  const windows = isRecord(summary.horizons) ? summary.horizons : {};
  return {
    counts: {
      invalid: count(summary.invalid),
      matured: count(summary.matured),
      total,
      unknown: count(summary.unknown),
    },
    method: body.method_version,
    warmup: Object.entries(isRecord(warmup) ? warmup : {}).flatMap(
      ([pair, value]) => {
        if (!isRecord(value)) return [];
        return [
          {
            pair,
            ready: typeof value.ready === 'boolean' ? value.ready : null,
            required: count(value.required_bars),
            valid: count(value.valid_bars),
          },
        ];
      },
    ),
    windows: horizons.map((horizon) => {
      const data = windows[horizon];
      const metrics = isRecord(data) ? data : {};
      return {
        actualFee: numberOrUnknown(metrics.actual_fee_rate),
        grossReturn: numberOrUnknown(metrics.gross_return_mean),
        horizon,
        sampleCount: count(metrics.sample_count),
        winRate: numberOrUnknown(metrics.win_rate),
      };
    }),
  };
}

export type OrderflowStats = ReturnType<typeof decodeStats>;

export async function getOrderflowStats(
  pair: OrderflowPair,
  signal: AbortSignal,
) {
  const token = localStorage.getItem(FT_TOKEN_KEY) ?? '';
  if (!token) {
    await handleSessionExpired(token);
    throw new OrderflowRequestError(401);
  }
  const query = pair ? '?' + new URLSearchParams({ pair }).toString() : '';
  const response = await fetch(statsURL + query, {
    cache: 'no-store',
    headers: { Accept: 'application/json', Authorization: 'Bearer ' + token },
    method: 'GET',
    signal: AbortSignal.any([signal, AbortSignal.timeout(10_000)]),
  });
  if (!response.ok) {
    if (response.status === 401) await handleSessionExpired(token);
    throw new OrderflowRequestError(response.status);
  }
  const body: unknown = await response.json();
  if (localStorage.getItem(FT_TOKEN_KEY) !== token) {
    throw new OrderflowRequestError(401);
  }
  return decodeStats(body);
}
