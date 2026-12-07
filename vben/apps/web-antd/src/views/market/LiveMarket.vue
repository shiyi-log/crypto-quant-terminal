<script lang="ts" setup>
import type { MarketSnapshot, MarketSource } from '#/api/market';

import { computed, onScopeDispose, ref, watch } from 'vue';

import {
  getMarketSnapshot,
  MarketRequestError,
} from '#/api/market';

const pairs = [
  { label: 'BTC / USDT 永续', value: 'BTC/USDT:USDT' },
  { label: 'ETH / USDT 永续', value: 'ETH/USDT:USDT' },
  { label: 'TRX / USDT 永续', value: 'TRX/USDT:USDT' },
] as const;
const timeframes = ['5m', '15m', '1h', '4h'] as const;

const pair = ref<(typeof pairs)[number]['value']>(pairs[0].value);
const timeframe = ref<(typeof timeframes)[number]>('15m');
const source = ref<MarketSource>('live');
const snapshot = ref<MarketSnapshot>();
const lastGoodSnapshot = ref<MarketSnapshot>();
const status = ref<
  | 'empty'
  | 'error'
  | 'forbidden'
  | 'loading'
  | 'ready'
  | 'stale'
  | 'unauthorized'
>('loading');
const errorCode = ref('');
let activeRequest: AbortController | undefined;
const lastGoodRequestKey = ref('');
const requestKey = computed(() => pair.value + '|' + timeframe.value + '|' + source.value);
const displaySnapshot = computed(() =>
  snapshot.value?.candles.length
    ? snapshot.value
    : status.value === 'error' && lastGoodRequestKey.value === requestKey.value
      ? lastGoodSnapshot.value
      : undefined,
);

const chartPoints = computed(() => {
  const candles = displaySnapshot.value?.candles ?? [];
  if (!candles.length) return '';
  const values = candles.map((item) => item.close);
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  return values
    .map((value, index) => {
      const x = (index / Math.max(values.length - 1, 1)) * 100;
      const y = 92 - ((value - min) / span) * 84;
      return `${x.toFixed(2)},${y.toFixed(2)}`;
    })
    .join(' ');
});
const latest = computed(() => displaySnapshot.value?.candles.at(-1));
const previous = computed(() => displaySnapshot.value?.candles.at(-2));
const change = computed(() => {
  if (!latest.value || !previous.value || previous.value.close === 0) return null;
  return (latest.value.close - previous.value.close) / previous.value.close;
});
const qualityLabel = computed(() => {
  if (status.value === 'loading') return '正在读取';
  if (status.value === 'ready') return source.value === 'live' ? '实时快照' : '归档数据';
  if (status.value === 'stale') return '数据过期';
  if (status.value === 'empty') return '暂无数据';
  return '读取异常';
});

function formatNumber(value: number | undefined, digits = 4) {
  if (value === undefined || !Number.isFinite(value)) return '未知';
  return new Intl.NumberFormat('zh-CN', { maximumFractionDigits: digits }).format(value);
}
function formatPercent(value: number | null) {
  return value === null ? '未知' : `${value >= 0 ? '+' : ''}${(value * 100).toFixed(2)}%`;
}
function isStale(lastCandle: string | null) {
  if (!lastCandle) return false;
  const age = Date.now() - Date.parse(lastCandle);
  const interval = timeframe.value === '5m' ? 5 : timeframe.value === '15m' ? 15 : timeframe.value === '1h' ? 60 : 240;
  return Number.isFinite(age) && age > interval * 2 * 60_000;
}

async function load() {
  activeRequest?.abort();
  const request = new AbortController();
  activeRequest = request;
  snapshot.value = undefined;
  status.value = 'loading';
  errorCode.value = '';
  try {
    const next = await getMarketSnapshot(pair.value, timeframe.value, request.signal, {
      source: source.value,
    });
    if (activeRequest !== request) return;
    snapshot.value = next;
    if (next.candles.length) {
      lastGoodSnapshot.value = next;
      lastGoodRequestKey.value = requestKey.value;
    }
    if (next.quality === 'empty') status.value = 'empty';
    else if (isStale(next.lastCandle)) status.value = 'stale';
    else status.value = 'ready';
  } catch (error) {
    if (activeRequest !== request || (error instanceof DOMException && error.name === 'AbortError')) return;
    if (error instanceof MarketRequestError) {
      errorCode.value = error.errorCode;
      status.value = error.status === 401 ? 'unauthorized' : error.status === 403 ? 'forbidden' : error.status === 404 ? 'empty' : 'error';
    } else {
      status.value = 'error';
      errorCode.value = 'request_failed';
    }
  }
}

watch([pair, timeframe, source], () => void load(), { immediate: true });
onScopeDispose(() => activeRequest?.abort());
</script>

<template>
  <main class="market-page" aria-labelledby="market-title">
    <header class="market-header">
      <div>
        <p class="market-kicker">LIVE MARKET / READ ONLY</p>
        <h1 id="market-title">实时行情</h1>
        <p class="market-subtitle">来自行情服务的真实 K 线，不含演示样本或交易操作。</p>
      </div>
      <div class="market-status" :data-state="status" role="status">
        <span class="status-mark" aria-hidden="true" />{{ qualityLabel }}
      </div>
    </header>

    <section class="market-toolbar" aria-label="行情筛选">
      <label>交易对<select v-model="pair"><option v-for="item in pairs" :key="item.value" :value="item.value">{{ item.label }}</option></select></label>
      <label>周期<select v-model="timeframe"><option v-for="item in timeframes" :key="item" :value="item">{{ item }}</option></select></label>
      <label>数据源<select v-model="source"><option value="live">实时代理</option><option value="archive">数据库归档</option></select></label>
      <button type="button" class="refresh-button" :disabled="status === 'loading'" @click="load">{{ status === 'loading' ? '读取中…' : '刷新行情' }}</button>
    </section>

    <p v-if="status === 'unauthorized'" class="notice notice-error" role="alert">登录已过期，请重新登录后继续读取行情。</p>
    <p v-else-if="status === 'forbidden'" class="notice notice-error" role="alert">当前会话没有访问行情的权限。</p>
    <p v-else-if="status === 'error'" class="notice notice-error" role="alert">行情服务暂时不可用（{{ errorCode }}），请稍后刷新。</p>
    <p v-else-if="status === 'empty'" class="notice" role="status">当前数据源没有 {{ pair }} 的 {{ timeframe }} 数据。空数据库不会被显示为正常行情。</p>
    <p v-else-if="status === 'stale'" class="notice notice-warn" role="status">最后一根 K 线已过期，仅供回看；页面不会据此推导交易信号。</p>

    <section v-if="displaySnapshot?.candles.length" class="market-content">
      <div class="headline-card">
        <div><span class="label">{{ displaySnapshot?.pair }} · {{ displaySnapshot?.timeframe }}</span><strong>{{ formatNumber(latest?.close, 6) }}</strong><span class="change" :class="{ negative: change !== null && change < 0 }">{{ formatPercent(change) }}</span></div>
        <div class="asof"><span>最近 K 线</span><time :datetime="displaySnapshot?.lastCandle ?? undefined">{{ displaySnapshot?.lastCandle ?? '未知' }}</time></div>
      </div>
      <div class="market-grid">
        <section class="chart-card" aria-labelledby="chart-title">
          <div class="card-heading"><div><h2 id="chart-title">价格轨迹</h2><span>服务端返回的收盘价序列</span></div><span class="source-tag">{{ displaySnapshot?.source }}</span></div>
          <svg class="price-chart" viewBox="0 0 100 100" preserveAspectRatio="none" role="img" aria-label="价格轨迹"><line x1="0" y1="8" x2="100" y2="8" /><line x1="0" y1="50" x2="100" y2="50" /><line x1="0" y1="92" x2="100" y2="92" /><polyline :points="chartPoints" /></svg>
          <p class="chart-caption">{{ displaySnapshot?.candles.length }} 根有效 K 线 · {{ displaySnapshot?.asOf ?? '时间未知' }}</p>
          <table class="accessible-candles"><caption>最近行情数据</caption><thead><tr><th>时间</th><th>开盘</th><th>最高</th><th>最低</th><th>收盘</th><th>成交量</th></tr></thead><tbody><tr v-for="candle in displaySnapshot?.candles.slice(-5)" :key="candle.time"><td>{{ candle.time }}</td><td>{{ formatNumber(candle.open, 6) }}</td><td>{{ formatNumber(candle.high, 6) }}</td><td>{{ formatNumber(candle.low, 6) }}</td><td>{{ formatNumber(candle.close, 6) }}</td><td>{{ formatNumber(candle.volume, 4) }}</td></tr></tbody></table>
        </section>
        <section class="stats-card" aria-labelledby="stats-title"><div class="card-heading"><div><h2 id="stats-title">当前窗口</h2><span>最后一根有效观测</span></div></div><dl><div><dt>开盘</dt><dd>{{ formatNumber(latest?.open, 6) }}</dd></div><div><dt>最高</dt><dd>{{ formatNumber(latest?.high, 6) }}</dd></div><div><dt>最低</dt><dd>{{ formatNumber(latest?.low, 6) }}</dd></div><div><dt>成交量</dt><dd>{{ formatNumber(latest?.volume, 4) }}</dd></div></dl></section>
      </div>
    </section>
  </main>
</template>

<style scoped>
.market-page { --ink:var(--qt-foreground,#17212b); --muted:var(--qt-muted,#647382); --line:var(--qt-divider,#dfe6eb); --surface:var(--qt-workspace,#fff); --canvas:var(--qt-ocean,#f5f7f8); --accent:var(--qt-interactive,#0b7189); --positive:var(--qt-profit,#16785c); --negative:var(--qt-loss,#b54747); --attention:var(--qt-attention,#b9893f); min-height:100%; padding:clamp(22px,4vw,56px); color:var(--ink); background:var(--canvas); font-family:var(--qt-ui-font,Inter,'Noto Sans SC',sans-serif); }
.market-page *, .market-page *::before, .market-page *::after { box-sizing:border-box; }
.market-header, .market-toolbar, .card-heading, .headline-card { display:flex; align-items:center; justify-content:space-between; gap:18px; }
.market-header { max-width:1180px; margin:0 auto 24px; }
.market-kicker { margin:0 0 8px; color:var(--accent); font-size:11px; letter-spacing:.12em; }
h1,h2,p { margin:0; } h1 { font-size:clamp(28px,4vw,46px); font-weight:650; letter-spacing:-.035em; } h2 { font-size:16px; font-weight:650; }
.market-subtitle { margin-top:8px; color:var(--muted); font-size:13px; }
.market-status { display:flex; align-items:center; gap:8px; padding:9px 12px; border:1px solid var(--line); color:var(--muted); background:var(--surface); font-size:12px; }
.status-mark { width:8px; height:8px; border-radius:50%; background:var(--positive); } .market-status[data-state='loading'] .status-mark { background:var(--attention); } .market-status[data-state='error'] .status-mark,.market-status[data-state='forbidden'] .status-mark,.market-status[data-state='unauthorized'] .status-mark { background:var(--negative); }
.market-toolbar { max-width:1180px; margin:0 auto 16px; padding:12px 14px; border:1px solid var(--line); background:var(--surface); }
.market-toolbar label { display:grid; gap:6px; color:var(--muted); font-size:11px; } .market-toolbar select,.refresh-button { min-height:40px; padding:0 10px; border:1px solid var(--line); border-radius:var(--qt-radius-sm,8px); color:var(--ink); background:var(--surface); font:inherit; font-size:12px; } .refresh-button { color:var(--accent); cursor:pointer; } .refresh-button:disabled { opacity:.55; cursor:wait; }
.notice { max-width:1180px; margin:0 auto 16px; padding:12px 14px; border-left:3px solid var(--accent); color:var(--muted); background:var(--surface); font-size:13px; } .notice-error { border-left-color:var(--negative); } .notice-warn { border-left-color:var(--attention); }
.market-content { max-width:1180px; margin:0 auto; } .headline-card { align-items:flex-end; padding:20px 0; border-top:1px solid var(--line); border-bottom:1px solid var(--line); } .headline-card > div:first-child { display:flex; align-items:baseline; flex-wrap:wrap; gap:14px; } .label,.asof span,.card-heading span,.chart-caption { color:var(--muted); font-size:11px; } .headline-card strong { font-size:clamp(28px,5vw,44px); font-weight:550; letter-spacing:-.04em; font-variant-numeric:tabular-nums; } .change { color:var(--positive); font-size:14px; } .change.negative { color:var(--negative); } .asof { display:grid; gap:4px; text-align:right; } .asof time { color:var(--ink); font-size:12px; }
.market-grid { display:grid; grid-template-columns:minmax(0,1.55fr) minmax(240px,.65fr); gap:16px; margin-top:16px; } .chart-card,.stats-card { min-width:0; padding:18px; border:1px solid var(--line); background:var(--surface); } .card-heading { align-items:flex-start; } .card-heading > div { display:grid; gap:5px; } .source-tag { color:var(--accent)!important; }
.price-chart { display:block; width:100%; height:300px; margin-top:22px; overflow:visible; } .price-chart line { stroke:var(--line); stroke-width:.35; stroke-dasharray:1 2; } .price-chart polyline { fill:none; stroke:var(--accent); stroke-linejoin:round; stroke-linecap:round; stroke-width:1.3; vector-effect:non-scaling-stroke; } .chart-caption { margin-top:9px; }
.accessible-candles { position:absolute; width:1px; height:1px; overflow:hidden; clip:rect(0 0 0 0); white-space:nowrap; } .stats-card dl { display:grid; gap:0; margin:28px 0 0; } .stats-card dl div { display:flex; justify-content:space-between; gap:16px; padding:15px 0; border-bottom:1px solid var(--line); } dt { color:var(--muted); font-size:12px; } dd { margin:0; color:var(--ink); font-size:13px; font-variant-numeric:tabular-nums; }
@media (max-width:700px) { .market-page { padding:18px 14px 32px; } .market-header,.market-toolbar { align-items:flex-start; flex-direction:column; } .market-toolbar { display:grid; grid-template-columns:1fr 1fr; } .refresh-button { width:100%; } .headline-card { align-items:flex-start; flex-direction:column; } .asof { text-align:left; } .market-grid { grid-template-columns:1fr; } .price-chart { height:220px; } }
@media (prefers-reduced-motion:reduce) { .market-page * { scroll-behavior:auto!important; transition-duration:0.01ms!important; animation-duration:0.01ms!important; } }
</style>
