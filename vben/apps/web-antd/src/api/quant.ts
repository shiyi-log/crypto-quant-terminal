import { RequestClient } from '@vben/request';

const apiBaseUrl = import.meta.env.VITE_API_BASE_URL || '/api/v1';
// 首次行情采集最多等待 45 秒，额外留出 5 秒传输响应。
const marketTimeout = 50_000;
// 后端对一批账户、持仓、订单和收支查询设置 30 秒总时限。
const accountTimeout = 35_000;

/**
 * 量化终端读取客户端。
 *
 * 量化服务返回直接 JSON，没有 Vben mock 使用的 code/data envelope，
 * 因此这里使用独立客户端，避免把业务响应交给登录和刷新 token 拦截器。
 */
export const quantRequest = new RequestClient({
  baseURL: apiBaseUrl,
  responseReturn: 'body',
  timeout: 10_000,
});

quantRequest.addResponseInterceptor({
  fulfilled: (response) => response.data,
});

export type QuantSource = 'live' | 'synthetic' | 'unknown' | string;

export interface QuantEnvelope {
  as_of_ms?: number;
  expires_at_ms?: null | number;
  read_only?: boolean;
  source?: QuantSource;
}

export interface QuantProtection {
  algo_count?: null | number;
  items?: Array<{
    covered_quantity?: string;
    required_quantity?: string;
    side: string;
    status: string;
    symbol: string;
  }>;
  regular_count?: number;
  status?: string;
}

export interface QuantAudit extends QuantEnvelope {
  fresh?: boolean;
  issues?: string[];
  items?: Array<{
    id: string;
    issues?: string[];
    left_count?: null | number;
    right_count?: null | number;
    status: string;
  }>;
  protection?: QuantProtection;
  status?: string;
}

export interface QuantAccount extends QuantEnvelope {
  reconciliation?: QuantAudit;
  account_id?: string;
  currency?: string;
  day_start_equity?: string;
  equity?: string;
  margin_mode?: string;
  peak_equity?: string;
  positions?: QuantPosition[] | null;
}

export interface QuantPosition {
  entry_price?: string;
  quantity?: string;
  side?: 'long' | 'short' | string;
  symbol?: string;
}

export interface QuantUniverseItem {
  as_of_ms?: number;
  listed_at_ms?: number;
  min_notional?: string;
  min_quantity?: string;
  price?: string;
  quantity_step?: string;
  returns_by_timeframe?: Record<string, string>;
  symbol?: string;
  tick_size?: string;
  vol_by_timeframe?: Record<string, string>;
  volume_24h_usdt?: string;
}

export interface QuantUniverse extends QuantEnvelope {
  error?: QuantRecord;
  items?: QuantUniverseItem[];
  status?: string;
}

export interface QuantSignal {
  as_of_ms?: number;
  rank?: number;
  score?: string;
  side?: 'long' | 'short' | 'flat' | string;
  symbol?: string;
}

export interface QuantSignals extends QuantEnvelope {
  items?: QuantSignal[];
  status?: string;
  error?: QuantRecord;
}

export interface QuantTarget {
  notional?: string;
  price?: string;
  quantity?: string;
  side?: 'long' | 'short' | string;
  symbol?: string;
}

export interface QuantPortfolio extends QuantEnvelope {
  equity?: string;
  gross_notional?: string;
  long_notional?: string;
  short_notional?: string;
  status?: string;
  reason?: string;
  targets?: QuantTarget[];
}

export interface QuantRisk extends QuantEnvelope {
  allow_increase?: boolean;
  cancel_opening_orders?: boolean;
  daily_loss?: string;
  drawdown?: string;
  maintain_protection?: boolean;
  protection?: QuantProtection;
  mode?: 'normal' | 'reduce_only' | string;
  reasons?: string[];
}

export interface QuantHealth extends QuantEnvelope {
  connected?: boolean;
  market_data?: QuantRecord;
  runtime?: {
    can_trade?: boolean;
    services?: { demo?: QuantDemoExecution };
  };
  status?: string;
}

export interface QuantDemoExecution {
  enabled?: boolean;
  execution_blocker?: string | null;
  execution_composed?: boolean;
  execution_ready?: boolean;
  reason?: string | null;
}

export interface QuantDemoSettings extends QuantEnvelope, QuantDemoExecution {
  account_read_enabled?: boolean;
  api_key_masked?: string | null;
  configured?: boolean;
  order_submission_enabled?: boolean;
  settings_revision?: string;
  status?: string;
}

export interface QuantDemoSettingsInput {
  account_read_enabled: boolean;
  api_key: string;
  api_secret: string;
  enabled: boolean;
  order_submission_enabled: boolean;
  settings_revision?: string;
}

export interface QuantDemoConnectionResult extends QuantEnvelope {
  account_readable?: boolean;
  connected?: boolean;
  reason?: string;
  status?: string;
}

export type QuantRecord = Record<string, unknown>;

export interface QuantCollection extends QuantEnvelope {
  items?: QuantRecord[];
  status?: string;
  reason?: string;
  [key: string]: unknown;
}

export async function getQuantAccount() {
  return quantRequest.get<QuantAccount>('/account', { timeout: accountTimeout });
}

export async function getQuantUniverse() {
  return quantRequest.get<QuantUniverse>('/universe', { timeout: marketTimeout });
}

export async function getQuantSignals() {
  return quantRequest.get<QuantSignals>('/signals', { timeout: marketTimeout });
}

export async function getQuantPortfolio() {
  return quantRequest.get<QuantPortfolio>('/portfolio');
}

export async function getQuantRisk() {
  return quantRequest.get<QuantRisk>('/risk', { timeout: accountTimeout });
}

export async function getQuantHealth() {
  return quantRequest.get<QuantHealth>('/health');
}

export async function getQuantDemoSettings() {
  return quantRequest.get<QuantDemoSettings>('/settings/demo');
}

export async function saveQuantDemoSettings(data: QuantDemoSettingsInput) {
  return quantRequest.post<QuantDemoSettings>('/settings/demo', data);
}

export async function testQuantDemoConnection(data: QuantDemoSettingsInput) {
  return quantRequest.post<QuantDemoConnectionResult>(
    '/settings/demo/test',
    data,
  );
}

export async function getQuantCollection(resource: string) {
  if (['orders', 'fills', 'fees', 'reconciliation'].includes(resource)) {
    return quantRequest.get<QuantCollection>(`/${resource}`, { timeout: accountTimeout });
  }
  return quantRequest.get<QuantCollection>(`/${resource}`);
}

export type QuantResourceKey =
  | 'account'
  | 'fills'
  | 'fees'
  | 'health'
  | 'modes'
  | 'orders'
  | 'portfolio'
  | 'reconciliation'
  | 'risk'
  | 'runs'
  | 'signals'
  | 'strategies'
  | 'universe';

export async function getQuantResource(key: QuantResourceKey) {
  switch (key) {
    case 'account': {
      return getQuantAccount();
    }
    case 'health': {
      return getQuantHealth();
    }
    case 'portfolio': {
      return getQuantPortfolio();
    }
    case 'risk': {
      return getQuantRisk();
    }
    case 'signals': {
      return getQuantSignals();
    }
    case 'universe': {
      return getQuantUniverse();
    }
    default: {
      return getQuantCollection(key);
    }
  }
}
