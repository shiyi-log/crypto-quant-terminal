<script lang="ts" setup>
import { computed, onMounted, ref } from 'vue';
import { useRouter } from 'vue-router';

import { IconifyIcon } from '@vben/icons';

import {
  getQuantAccount,
  getQuantCollection,
  getQuantHealth,
  getQuantPortfolio,
  getQuantRisk,
  getQuantSignals,
  getQuantUniverse,
} from '#/api/quant';
import type {
  QuantAccount,
  QuantHealth,
  QuantPortfolio,
  QuantRisk,
  QuantSignal,
  QuantSignals,
  QuantUniverse,
} from '#/api/quant';

import {
  evidenceExpired,
  issueLabel,
  protectionLabel,
  useRiskReasons,
  useSnapshotClock,
} from './account-audit';
import { demoExecutionLabel } from './demo-status';
import { marketAccessMessage } from './market-status';
import SignalField from './signal-field.vue';

const router = useRouter();
const quantMark = `${import.meta.env.BASE_URL}quant-mark.svg`;
const timeframes = [
  { key: '15m', label: '15 分钟' },
  { key: '1h', label: '1 小时' },
  { key: '4h', label: '4 小时' },
  { key: '1d', label: '1 天' },
] as const;

type LoadState<T> = { data: null | T; error: string; loading: boolean };
function makeState<T>(): LoadState<T> {
  return { data: null, error: '', loading: true };
}

const account = ref(makeState<QuantAccount>());
const universe = ref(makeState<QuantUniverse>());
const signals = ref(makeState<QuantSignals>());
const portfolio = ref(makeState<QuantPortfolio>());
const risk = ref(makeState<QuantRisk>());
const health = ref(makeState<QuantHealth>());
const activity = ref(makeState<{ items?: Record<string, unknown>[]; source?: string; as_of_ms?: number; status?: string }>());
const timeframe = ref<(typeof timeframes)[number]['key']>('15m');
const focused = ref('');
const paused = ref(false);
const refreshing = ref(false);
const now = useSnapshotClock(() => account.value.data?.reconciliation);
const riskReasons = useRiskReasons(() => risk.value.data);
const protectionStatus = computed(() => {
  const snapshot = account.value.data?.reconciliation;
  if (!snapshot) return '未知';
  return evidenceExpired(snapshot, now.value) ? '未知（快照已过期）' : protectionLabel(snapshot.protection?.status);
});
const lastRefresh = ref<number | null>(null);

function errorText(error: unknown) {
  if (error instanceof Error && error.message) return error.message;
  return '接口暂不可用';
}

async function loadInto<T>(state: LoadState<T>, request: () => Promise<T>) {
  state.loading = true;
  state.error = '';
  try {
    state.data = await request();
  } catch (error) {
    state.data = null;
    state.error = errorText(error);
  } finally {
    state.loading = false;
  }
}

async function refreshSnapshot() {
  if (refreshing.value) return;
  refreshing.value = true;
  health.value = makeState<QuantHealth>();
  // 健康接口只读取缓存，在交易池与信号共用的采集任务结束后再取本轮状态。
  const market = Promise.all([
    loadInto(universe.value, getQuantUniverse),
    loadInto(signals.value, getQuantSignals),
  ]);
  await Promise.all([
    loadInto(account.value, getQuantAccount),
    loadInto(portfolio.value, getQuantPortfolio),
    loadInto(risk.value, getQuantRisk),
    market.then(() => loadInto(health.value, getQuantHealth)),
    loadInto(activity.value, () => getQuantCollection('orders')),
  ]);
  lastRefresh.value = Date.now();
  if (!focused.value && signalRows.value[0]) focused.value = signalRows.value[0].symbol ?? '';
  refreshing.value = false;
}

function selectTimeframe(key: (typeof timeframes)[number]['key']) {
  timeframe.value = key;
  void refreshSnapshot();
}

const signalRows = computed(() => signals.value.data?.items ?? []);
const universeRows = computed(() => universe.value.data?.items ?? []);
const targetRows = computed(() => portfolio.value.data?.targets ?? []);
const signalsUnavailable = computed(() => signals.value.data?.status === 'unavailable');
const demoExecution = computed(() => health.value.data?.runtime?.services?.demo);
const marketMessage = computed(() =>
  marketAccessMessage(signals.value.data?.error) ||
  marketAccessMessage(universe.value.data?.error) ||
  marketAccessMessage(health.value.data?.market_data),
);
const portfolioKnown = computed(() =>
  !portfolio.value.loading &&
  Array.isArray(portfolio.value.data?.targets) &&
  !['unavailable', 'unknown', 'not_configured'].includes(portfolio.value.data?.status ?? ''),
);
const marketConnection = computed(() => {
  if (health.value.loading) return '检查中';
  if (health.value.data?.connected === true) return '已连接';
  if (health.value.data?.connected === false) return '不可用';
  return '状态未知';
});
const visualSignals = computed(() =>
  signalRows.value.filter(
    (item): item is QuantSignal & { symbol: string; score: string; side: 'long' | 'short' | 'flat'; rank: number } =>
      Boolean(item.symbol) && item.score !== undefined && typeof item.rank === 'number' && ['long', 'short', 'flat'].includes(item.side ?? ''),
  ),
);
const visualTargets = computed(() => {
  if (!portfolioKnown.value) return null;
  return targetRows.value.filter(
    (item): item is NonNullable<typeof item> & { symbol: string; notional: string; side: 'long' | 'short' } =>
      Boolean(item.symbol) && item.notional !== undefined && ['long', 'short'].includes(item.side ?? ''),
  );
});
const source = computed(() => {
  const sources = [...new Set(
    [account.value.data?.source, signals.value.data?.source, universe.value.data?.source, portfolio.value.data?.source]
      .filter((value): value is string => Boolean(value)),
  )];
  if (sources.includes('synthetic')) return 'synthetic';
  if (sources.length === 0) return 'unknown';
  return sources.length === 1 ? sources[0] : 'mixed';
});
const positionsCount = computed(() => account.value.data?.positions?.length ?? 0);
const grossNotional = computed(() => portfolio.value.data?.gross_notional);
const equity = computed(() => account.value.data?.equity);
const dayChange = computed(() => {
  const currentValue = account.value.data?.equity;
  const startValue = account.value.data?.day_start_equity;
  if (currentValue === undefined || currentValue === null || currentValue === '' || startValue === undefined || startValue === null || startValue === '') return null;
  const current = Number(currentValue);
  const start = Number(startValue);
  return Number.isFinite(current) && Number.isFinite(start) ? current - start : null;
});
const dayChangePercent = computed(() => {
  const currentValue = account.value.data?.equity;
  const startValue = account.value.data?.day_start_equity;
  if (currentValue === undefined || currentValue === null || currentValue === '' || startValue === undefined || startValue === null || startValue === '') return null;
  const current = Number(currentValue);
  const start = Number(startValue);
  return Number.isFinite(current) && Number.isFinite(start) && start !== 0
    ? ((current - start) / start) * 100
    : null;
});
const selectedMarket = computed(() => universeRows.value.find((item) => item.symbol === focused.value));
const selectedSignal = computed(() => signalRows.value.find((item) => item.symbol === focused.value));
const selectedNotional = computed(() => {
  if (!portfolioKnown.value) return '未知';
  const notional = targetRows.value.find((item) => item.symbol === focused.value)?.notional;
  return notional ? `${formatMoney(notional)} USDT` : '暂无目标';
});
const currentTimeframeReturn = computed(() => selectedMarket.value?.returns_by_timeframe?.[timeframe.value]);
const currentTimeframeVol = computed(() => selectedMarket.value?.vol_by_timeframe?.[timeframe.value]);
const freshness = computed(() => {
  const timestamps = [
    account.value.data?.as_of_ms,
    signals.value.data?.as_of_ms,
    universe.value.data?.as_of_ms,
    portfolio.value.data?.as_of_ms,
    risk.value.data?.as_of_ms,
  ].filter((timestamp): timestamp is number => typeof timestamp === 'number');
  return timestamps.length > 0 ? Math.max(0, now.value - Math.min(...timestamps)) : null;
});
const sourceLabel = computed(() => {
  if (source.value === 'synthetic') return '合成数据 · 联调中';
  if (source.value === 'binance_usdm_public') {
    return health.value.data?.status === 'unavailable' ? 'Binance 公共行情不可用' : 'Binance 公共行情';
  }
  if (source.value === 'live') return '实时接口数据';
  if (source.value === 'mixed') return '多来源快照';
  return '数据来源未知';
});

function formatMoney(value?: string | null) {
  if (value === undefined || value === null || value.trim() === '') return '—';
  const numeric = Number(value);
  return Number.isFinite(numeric)
    ? new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 }).format(numeric)
    : value;
}

function formatPercent(value: number | null | undefined) {
  if (value === undefined || value === null || !Number.isFinite(value)) return '—';
  return `${value > 0 ? '+' : ''}${value.toFixed(2)}%`;
}

function formatDecimalPercent(value?: string) {
  const parsed = Number(value);
  return value === undefined || value === '' || !Number.isFinite(parsed)
    ? '—'
    : formatPercent(parsed * 100);
}

function formatAge(ageMs: number | null) {
  if (ageMs === null) return '未知';
  if (ageMs < 60_000) return `${Math.floor(ageMs / 1000)} 秒前`;
  if (ageMs < 3_600_000) return `${Math.floor(ageMs / 60_000)} 分钟前`;
  return `${Math.floor(ageMs / 3_600_000)} 小时前`;
}

function formatDate(timestamp: number | undefined) {
  if (!timestamp) return '时间未知';
  return new Intl.DateTimeFormat('zh-CN', {
    dateStyle: 'medium',
    timeStyle: 'medium',
    hour12: false,
  }).format(timestamp);
}

function go(path: string) {
  void router.push(path);
}

function openFocusedDetail() {
  if (focused.value) {
    void router.push({ path: '/quant/signals', query: { symbol: focused.value } });
  }
}

function sideLabel(side?: string) {
  if (side === 'long') return '做多';
  if (side === 'short') return '做空';
  if (side === 'flat') return '观望';
  return '未知';
}

onMounted(() => void refreshSnapshot());
</script>

<template>
  <div class="quant-shell">
    <header class="topbar">
      <div class="brand">
        <img :src="quantMark" alt="" />
        <div><strong>QUANT / TERMINAL</strong><span>横截面强弱 · 组合监控</span></div>
      </div>
      <div class="topbar-right">
        <span class="source-pill" :class="{ 'is-synthetic': source === 'synthetic' }"><i />{{ sourceLabel }}</span>
        <span class="readonly-pill">只读界面</span>
        <button class="refresh-button" :disabled="refreshing" @click="refreshSnapshot">
        <IconifyIcon icon="lucide:refresh-cw" :class="{ spinning: refreshing }" />
          <span>{{ refreshing ? '读取中' : '刷新' }}</span>
        </button>
      </div>
    </header>

    <main class="dashboard">
      <section class="hero-row">
        <div>
          <p class="eyebrow">USDⓈ-M PERPETUALS <span>·</span> CROSS-SECTIONAL MOMENTUM</p>
          <h1>市场态势 <span>数据总览</span></h1>
          <p class="hero-description">每 15 分钟审视横截面强弱、候选风险与组合目标。所有显示值均来自当前接口快照。</p>
        </div>
        <div class="snapshot-clock">
          <IconifyIcon icon="lucide:clock-3" />
          <span>最近刷新 {{ lastRefresh ? formatDate(lastRefresh) : '尚未连接' }}</span>
        </div>
      </section>

      <section class="metrics-grid" aria-label="账户和风险指标">
        <article class="metric-card">
          <div class="metric-caption"><span>账户权益</span><span class="metric-icon"><IconifyIcon icon="lucide:activity" /></span></div>
          <p class="metric-value">{{ account.loading ? '读取中' : account.error ? '—' : formatMoney(equity) }}<small>{{ account.data?.currency ?? 'USDT' }}</small></p>
          <p class="metric-foot">{{ account.data?.margin_mode === 'isolated' ? '逐仓保证金' : account.data?.margin_mode ?? '保证金模式未知' }}</p>
          <p v-if="account.error" class="inline-error">{{ account.error }}</p>
        </article>
        <article class="metric-card">
          <div class="metric-caption"><span>UTC 日内变化</span><span class="metric-icon" :class="dayChange !== null && dayChange < 0 ? 'down' : 'up'"><IconifyIcon :icon="dayChange !== null && dayChange < 0 ? 'lucide:arrow-down-left' : 'lucide:arrow-up-right'" /></span></div>
          <p class="metric-value" :class="{ positive: dayChange !== null && dayChange > 0, negative: dayChange !== null && dayChange < 0 }">{{ account.loading ? '读取中' : account.error ? '—' : dayChange === null ? '未知' : `${dayChange > 0 ? '+' : ''}${formatMoney(String(dayChange))}` }}<small>USDT</small></p>
          <p class="metric-foot">权益变动 {{ dayChangePercent === null ? '—' : formatPercent(dayChangePercent) }}</p>
          <p v-if="account.error" class="inline-error">{{ account.error }}</p>
        </article>
        <article class="metric-card">
          <div class="metric-caption"><span>组合总名义</span><span class="metric-icon"><IconifyIcon icon="lucide:activity" /></span></div>
          <p class="metric-value">{{ portfolio.loading ? '读取中' : portfolio.error ? '—' : formatMoney(grossNotional) }}<small>USDT</small></p>
          <p class="metric-foot">多 {{ formatMoney(portfolio.data?.long_notional) }} <span>·</span> 空 {{ formatMoney(portfolio.data?.short_notional) }}</p>
          <p v-if="portfolio.error" class="inline-error">{{ portfolio.error }}</p>
        </article>
        <article class="metric-card risk-card" :class="risk.data?.mode === 'reduce_only' ? 'risk-card--alert' : ''">
          <div class="metric-caption"><span>风险闸门</span><span class="metric-icon"><IconifyIcon icon="lucide:shield-alert" /></span></div>
          <p class="metric-value">{{ risk.loading ? '读取中' : risk.error ? '未知' : risk.data?.mode === 'reduce_only' ? '仅允许减仓' : risk.data?.mode === 'normal' ? '正常' : '未知' }}</p>
          <p class="metric-foot">{{ risk.data?.allow_increase === true ? '允许新增风险' : risk.data?.allow_increase === false ? '禁止增加风险' : '加仓权限未知' }}</p>
          <p v-if="risk.error" class="inline-error">{{ risk.error }}</p>
        </article>
      </section>

      <section class="main-grid">
        <article class="panel flow-panel">
          <header class="panel-heading">
            <div><h2>信号与组合流</h2><p>市场候选 → 风险检查 → 目标持仓</p></div>
            <div class="panel-tools">
              <div class="timeframes" aria-label="刷新周期">
                <button v-for="item in timeframes" :key="item.key" :class="{ active: timeframe === item.key }" @click="selectTimeframe(item.key)">{{ item.label }}</button>
              </div>
              <button class="motion-toggle" :aria-pressed="paused" @click="paused = !paused">{{ paused ? '恢复动效' : '暂停动效' }}</button>
            </div>
          </header>
          <div v-if="signals.loading || universe.loading" class="field-state">正在读取行情与信号…</div>
          <div v-else-if="signals.error || universe.error || signalsUnavailable || universe.data?.status === 'unavailable'" class="field-state field-state--error">
            <IconifyIcon icon="lucide:wifi-off" />
            <strong>市场数据暂不可用</strong>
            <span>{{ marketMessage || signals.error || universe.error || '公共行情接口未返回可用快照' }}</span>
            <button @click="refreshSnapshot">重新连接</button>
          </div>
          <SignalField
            v-else
            :signals="visualSignals"
            :targets="visualTargets"
            :focused="focused"
            :paused="paused"
            @select="focused = $event"
          />
          <footer class="flow-legend">
            <span><i class="legend-dot long" />多头候选 {{ signalRows.filter((row) => row.side === 'long').length }}</span>
            <span><i class="legend-dot short" />空头候选 {{ signalRows.filter((row) => row.side === 'short').length }}</span>
            <span><i class="legend-dot neutral" />当前持仓 {{ account.data?.positions?.length ?? '未知' }}</span>
            <span class="flow-meta">{{ signals.data?.as_of_ms ? formatDate(signals.data.as_of_ms) : '时间未知' }}</span>
          </footer>
          <p v-if="signals.data?.source === 'synthetic' || portfolio.data?.source === 'synthetic'" class="synthetic-note">合成联调数据。此视图不代表实际行情、账户或交易结果。</p>
        </article>

        <aside class="side-stack">
          <article class="panel symbol-panel">
            <header class="panel-heading"><div><h2>币种观察</h2><p>点击中央信号节点切换详情</p></div><button class="text-button" @click="go('/quant/universe')">交易池 <span>↗</span></button></header>
            <div v-if="!focused" class="symbol-empty">选择一个信号，查看其市场快照</div>
            <div v-else class="symbol-detail">
              <div class="symbol-title"><strong>{{ focused }}</strong><span class="side-chip" :class="selectedSignal?.side">{{ sideLabel(selectedSignal?.side) }}</span></div>
              <div class="detail-row"><span>当前价格</span><strong>{{ selectedMarket?.price ? formatMoney(selectedMarket.price) : '未知' }}</strong></div>
              <div class="detail-row"><span>24 小时成交额</span><strong>{{ selectedMarket?.volume_24h_usdt ? `${formatMoney(selectedMarket.volume_24h_usdt)} USDT` : '未知' }}</strong></div>
              <div class="detail-row"><span>{{ timeframe }} 收益</span><strong :class="Number(currentTimeframeReturn) > 0 ? 'positive' : Number(currentTimeframeReturn) < 0 ? 'negative' : ''">{{ formatDecimalPercent(currentTimeframeReturn) }}</strong></div>
              <div class="detail-row"><span>{{ timeframe }} 波动率</span><strong>{{ formatDecimalPercent(currentTimeframeVol) }}</strong></div>
              <div class="detail-row"><span>信号分数 / 排名</span><strong>{{ selectedSignal?.score ?? '未知' }} <small>· #{{ selectedSignal?.rank ?? '—' }}</small></strong></div>
              <div class="detail-row"><span>候选名义价值</span><strong>{{ selectedNotional }}</strong></div>
              <button class="detail-action" @click="openFocusedDetail">查看信号记录 <span>→</span></button>
            </div>
            <p v-if="universe.error" class="inline-error">行情快照不可用：{{ universe.error }}</p>
          </article>

          <article class="panel health-panel">
            <header class="panel-heading"><div><h2>连接与数据新鲜度</h2><p>只读服务状态 · 最近快照</p></div><IconifyIcon :icon="health.data?.connected ? 'lucide:wifi' : 'lucide:wifi-off'" :class="health.data?.connected ? 'health-ok' : 'health-down'" /></header>
            <div class="health-row"><span>量化 API</span><strong>{{ health.loading ? '检查中' : health.error ? '未连接' : health.data ? '已连接' : '状态未知' }}</strong></div>
            <div class="health-row"><span>公共行情</span><strong :class="health.data?.connected ? 'positive' : 'warning'">{{ marketConnection }}</strong></div>
            <div v-if="health.data?.status === 'degraded'" class="health-row"><span>服务状态</span><strong class="warning">部分功能受限</strong></div>
            <div v-if="demoExecution" class="health-row"><span>Demo 执行</span><strong>{{ demoExecutionLabel(demoExecution) }}</strong></div>
            <div class="health-row"><span>市场与账户数据</span><strong :class="freshness !== null && freshness < 90_000 ? 'positive' : 'warning'">{{ formatAge(freshness) }}</strong></div>
            <div class="health-row"><span>账户仓位</span><strong>{{ account.data?.positions === null || account.data?.positions === undefined ? '未知' : `${positionsCount} 个` }}</strong></div>
            <div class="health-row"><span>普通挂单</span><strong>{{ activity.loading ? '读取中' : activity.error || !['ok', 'partial'].includes(activity.data?.status ?? '') ? '未知' : activity.data?.items ? `${(activity.data.items as unknown[]).length} 笔订单` : '未知' }}</strong></div>
            <div v-if="riskReasons.length" class="risk-reasons"><span>风险提示</span><ul><li v-for="reason in riskReasons" :key="reason">{{ issueLabel(reason) }}</li></ul></div>
            <p v-if="health.error" class="inline-error">{{ health.error }}</p>
          </article>
        </aside>
      </section>

      <section class="lower-grid">
        <article class="panel table-panel">
          <header class="panel-heading"><div><h2>多空目标</h2><p>来自组合目标快照，不代表已成交持仓</p></div><button class="text-button" @click="go('/quant/portfolio')">全部目标 <span>↗</span></button></header>
          <div v-if="portfolio.loading" class="inline-state">正在读取组合目标…</div>
          <div v-else-if="portfolio.error" class="inline-state inline-state--error">读取失败：{{ portfolio.error }}</div>
          <div v-else-if="!portfolioKnown" class="inline-state">目标组合未知</div>
          <div v-else-if="!targetRows.length" class="inline-state">暂无合格目标仓位</div>
          <div v-else class="target-list">
            <button v-for="row in targetRows.slice(0, 8)" :key="row.symbol" class="target-row" @click="focused = row.symbol ?? ''">
              <span class="target-symbol"><i :class="row.side" />{{ row.symbol }}</span><span class="side-chip" :class="row.side">{{ sideLabel(row.side) }}</span><span class="target-quantity">{{ row.quantity ?? '数量未知' }}</span><strong>{{ formatMoney(row.notional) }}<small> USDT</small></strong>
            </button>
          </div>
        </article>
        <article class="panel snapshot-panel">
          <header class="panel-heading"><div><h2>账户与保护</h2><p>账户接口快照</p></div><button class="text-button" @click="go('/quant/account')">账户详情 <span>↗</span></button></header>
          <div class="snapshot-stat"><span>峰值权益</span><strong>{{ account.data?.peak_equity ? `${formatMoney(account.data.peak_equity)} USDT` : '未知' }}</strong></div>
          <div class="snapshot-stat"><span>持仓数</span><strong>{{ account.data?.positions === null || account.data?.positions === undefined ? '未知' : positionsCount }}</strong></div>
          <div class="snapshot-stat"><span>保护单状态</span><strong>{{ protectionStatus }}</strong></div>
          <div class="snapshot-stat"><span>开仓单取消要求</span><strong>{{ risk.data?.cancel_opening_orders === true ? '需要取消' : risk.data?.cancel_opening_orders === false ? '无需取消' : '未知' }}</strong></div>
          <div v-if="risk.data?.mode === 'reduce_only'" class="protection-alert"><IconifyIcon icon="lucide:shield-alert" />风险闸门已进入仅减仓模式</div>
        </article>
      </section>
      <footer class="page-footer"><span>QUANT TERMINAL <i /> 独立只读界面</span><span>数据新鲜度 {{ formatAge(freshness) }} <i /> {{ sourceLabel }} <i /> 时间周期 {{ timeframe }}</span></footer>
    </main>
  </div>
</template>

<style scoped>
.quant-shell{min-height:100%;color:var(--qt-ink);background:var(--qt-canvas);font-family:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.topbar{height:64px;border-bottom:1px solid var(--qt-line);display:flex;align-items:center;justify-content:space-between;padding:0 clamp(16px,2.4vw,36px);background:var(--qt-panel)}
.brand,.topbar-right,.source-pill,.refresh-button,.snapshot-clock,.metric-caption,.panel-heading,.panel-tools,.flow-legend,.symbol-title,.target-symbol,.page-footer{display:flex;align-items:center}
.brand{gap:11px}
.brand img{width:34px;height:34px}
.brand strong{display:block;font-size:11px;letter-spacing:.12em;color:var(--qt-ink)}
.brand span{display:block;margin-top:3px;color:var(--qt-muted);font-size:10px;letter-spacing:.05em}
.topbar-right{gap:10px}
.source-pill,.readonly-pill{border:1px solid var(--qt-line);border-radius:20px;padding:6px 10px;color:var(--qt-body);font-size:10px}
.source-pill{gap:7px}
.source-pill i,.page-footer i{width:6px;height:6px;display:inline-block;border-radius:50%;background:var(--qt-accent);box-shadow:0 0 9px color-mix(in srgb, var(--qt-accent) 55%, transparent)}
.source-pill.is-synthetic i{background:var(--qt-warning);box-shadow:0 0 8px color-mix(in srgb, var(--qt-warning) 50%, transparent)}
.readonly-pill{color:var(--qt-muted)}
.refresh-button,.motion-toggle,.timeframes button{border:1px solid var(--qt-control-line);background:var(--qt-panel);color:var(--qt-body);cursor:pointer}
.refresh-button{gap:7px;border-radius:8px;padding:7px 11px;font-size:11px}
.refresh-button:disabled{color:var(--qt-muted);cursor:progress}
.refresh-button:enabled:hover,.motion-toggle:hover,.motion-toggle[aria-pressed="true"],.timeframes button:hover,.field-state button:hover{color:var(--qt-accent);border-color:var(--qt-accent);background:var(--qt-accent-soft)}
.text-button:hover,.detail-action:hover{text-decoration:underline}
.quant-shell button:focus-visible{outline:2px solid var(--qt-accent);outline-offset:2px}
.spinning{animation:spin .9s linear infinite}
.dashboard{max-width:1720px;margin:0 auto;padding:24px clamp(16px,2.4vw,36px) 16px}
.hero-row{display:flex;align-items:flex-end;justify-content:space-between;margin-bottom:19px}
.eyebrow{margin:0 0 8px;color:var(--qt-accent);font-size:10px;font-weight:650;letter-spacing:.13em}
.eyebrow span{padding:0 6px;color:var(--qt-muted)}
.hero-row h1{margin:0;color:var(--qt-ink);font-size:25px;font-weight:580;letter-spacing:.02em}
.hero-row h1 span{color:var(--qt-muted);font-size:14px;font-weight:450;margin-left:8px}
.hero-description{margin:8px 0 0;color:var(--qt-muted);font-size:11px}
.snapshot-clock{gap:7px;color:var(--qt-muted);font-size:10px;padding-bottom:3px}
.metrics-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:13px}
.metric-card,.panel{position:relative;overflow:hidden;border:1px solid var(--qt-line);border-radius:12px;background:var(--qt-panel);box-shadow:var(--qt-shadow)}
.metric-card{padding:15px 17px;min-height:112px}
.metric-card:after{position:absolute;content:"";right:-30px;bottom:-59px;width:135px;height:103px;border:1px solid color-mix(in srgb, var(--qt-accent) 11%, transparent);border-radius:50%;box-shadow:0 0 0 10px color-mix(in srgb, var(--qt-accent) 3%, transparent),0 0 0 22px color-mix(in srgb, var(--qt-accent) 2%, transparent)}
.metric-caption{justify-content:space-between;color:var(--qt-body);font-size:11px}
.metric-icon{width:27px;height:27px;border:1px solid color-mix(in srgb, var(--qt-accent) 22%, transparent);border-radius:8px;display:grid;place-items:center;color:var(--qt-accent)}
.metric-icon.up{color:var(--qt-success)}
.metric-icon.down{color:var(--qt-danger)}
.metric-value{font-variant-numeric:tabular-nums;margin:13px 0 5px;color:var(--qt-ink);font-size:24px;font-weight:570;line-height:1.1}
.metric-value small{margin-left:7px;color:var(--qt-muted);font-size:10px;font-weight:450}
.metric-foot{position:relative;z-index:1;margin:0;color:var(--qt-muted);font-size:10px}
.metric-foot span{padding:0 5px}
.positive{color:var(--qt-success)!important}
.negative{color:var(--qt-danger)!important}
.warning{color:var(--qt-warning)!important}
.risk-card--alert{border-color:color-mix(in srgb, var(--qt-danger) 35%, transparent);background:linear-gradient(140deg,var(--qt-danger-soft),var(--qt-panel))}
.risk-card--alert .metric-value{color:var(--qt-danger);font-size:19px}
.risk-card--alert .metric-icon{color:var(--qt-danger);border-color:color-mix(in srgb,currentColor 25%,transparent)}
.main-grid{display:grid;grid-template-columns:minmax(0,1.85fr) minmax(290px,.85fr);gap:13px}
.panel{padding:15px}
.flow-panel{min-height:432px}
.panel-heading{justify-content:space-between;gap:12px;margin-bottom:12px}
.panel-heading h2{margin:0;color:var(--qt-ink);font-size:13px;font-weight:600;letter-spacing:.015em}
.panel-heading p{margin:5px 0 0;color:var(--qt-muted);font-size:10px}
.panel-tools{justify-content:flex-end;gap:7px;flex-wrap:wrap}
.timeframes{display:flex;padding:2px;border:1px solid var(--qt-line);border-radius:7px;background:var(--qt-raised)}
.timeframes button{border:0;border-radius:5px;padding:5px 8px;font-size:10px;background:transparent;color:var(--qt-muted)}
.timeframes button.active{background:var(--qt-accent-soft);color:var(--qt-accent);box-shadow:inset 0 0 0 1px color-mix(in srgb, var(--qt-accent) 25%, transparent)}
.motion-toggle{padding:5px 8px;border-radius:6px;font-size:10px;color:var(--qt-body)}
.field-state{display:flex;min-height:300px;flex-direction:column;align-items:center;justify-content:center;gap:10px;border:1px dashed var(--qt-line);border-radius:11px;background:radial-gradient(ellipse at center,var(--qt-raised),transparent 65%);color:var(--qt-muted);font-size:11px;text-align:center}
.field-state--error{color:var(--qt-body)}
.field-state--error strong{color:var(--qt-danger);font-size:12px}
.field-state button{border:1px solid color-mix(in srgb, var(--qt-accent) 30%, transparent);border-radius:7px;padding:6px 10px;background:var(--qt-accent-soft);color:var(--qt-accent);cursor:pointer;font-size:10px}
.flow-legend{gap:17px;min-height:27px;color:var(--qt-muted);font-size:10px;flex-wrap:wrap}
.flow-legend>span{display:flex;align-items:center;gap:6px}
.legend-dot{width:7px;height:7px;border-radius:50%}
.legend-dot.long{background:var(--qt-long);box-shadow:0 0 6px var(--qt-long)}
.legend-dot.short{background:var(--qt-short);box-shadow:0 0 6px var(--qt-short)}
.legend-dot.neutral{background:var(--qt-neutral)}
.flow-meta{margin-left:auto}
.synthetic-note{margin:3px 0 0;color:var(--qt-warning);font-size:10px}
.side-stack{display:flex;flex-direction:column;gap:13px}
.side-stack .panel{flex:1}
.symbol-panel{min-height:238px}
.text-button{white-space:nowrap;border:0;background:none;color:var(--qt-accent);font-size:10px;cursor:pointer}
.text-button span{margin-left:3px}
.symbol-empty{height:156px;display:grid;place-items:center;color:var(--qt-muted);font-size:10px}
.symbol-detail{padding:3px 1px 0}
.symbol-title{justify-content:space-between;margin:2px 0 9px}
.symbol-title strong{color:var(--qt-ink);font-size:17px;letter-spacing:.02em}
.side-chip{display:inline-flex;align-items:center;border:1px solid color-mix(in srgb, var(--qt-long) 25%, transparent);border-radius:20px;padding:3px 8px;color:var(--qt-long);background:color-mix(in srgb, var(--qt-long) 10%, transparent);font-size:10px}
.side-chip.short{color:var(--qt-short);border-color:color-mix(in srgb, var(--qt-short) 25%, transparent);background:color-mix(in srgb, var(--qt-short) 10%, transparent)}
.side-chip.flat{color:var(--qt-body);border-color:var(--qt-line);background:var(--qt-raised)}
.detail-row,.health-row,.snapshot-stat{display:flex;justify-content:space-between;align-items:center;gap:12px;min-height:25px;border-bottom:1px solid var(--qt-line);color:var(--qt-muted);font-size:10px}
.detail-row strong,.health-row strong,.snapshot-stat strong{max-width:65%;overflow:hidden;color:var(--qt-body);font-size:10px;font-weight:550;text-align:right;text-overflow:ellipsis;white-space:nowrap;font-variant-numeric:tabular-nums}
.detail-row strong small{color:var(--qt-muted);font-size:10px}
.detail-action{display:flex;justify-content:space-between;width:100%;margin-top:9px;border:0;background:none;color:var(--qt-accent);cursor:pointer;text-align:left;font-size:10px}
.health-panel{min-height:169px}
.health-ok{color:var(--qt-success)}
.health-down{color:var(--qt-danger)}
.health-row{min-height:24px}
.risk-reasons{margin-top:8px;color:var(--qt-warning);font-size:10px}
.risk-reasons ul{margin:4px 0 0;padding-left:17px;color:inherit}
.lower-grid{display:grid;grid-template-columns:minmax(0,1.45fr) minmax(260px,.8fr);gap:13px;margin-top:13px}
.table-panel,.snapshot-panel{min-height:186px}
.target-list{display:flex;flex-direction:column}
.target-row{display:grid;grid-template-columns:minmax(90px,1fr) 64px minmax(75px,1fr) minmax(90px,.8fr);align-items:center;gap:10px;min-height:27px;border:0;border-bottom:1px solid var(--qt-line);background:none;color:var(--qt-body);text-align:left;font-variant-numeric:tabular-nums;cursor:pointer}
.target-row:hover{background:var(--qt-raised)}
.target-symbol{gap:7px;font-size:10px;font-weight:600}
.target-symbol i{width:6px;height:6px;border-radius:50%;background:var(--qt-long)}
.target-symbol i.short{background:var(--qt-short)}
.target-quantity{overflow:hidden;color:var(--qt-muted);font-size:10px;text-overflow:ellipsis}
.target-row strong{text-align:right;color:var(--qt-ink);font-size:10px;font-weight:550}
.target-row strong small{color:var(--qt-muted);font-size:10px}
.inline-state{padding:25px 8px;color:var(--qt-muted);text-align:center;font-size:10px}
.inline-state--error,.inline-error{color:var(--qt-danger)}
.inline-error{position:relative;z-index:1;margin:7px 0 0;font-size:10px;overflow-wrap:anywhere}
.snapshot-stat{min-height:30px;font-size:10px}
.protection-alert{display:flex;align-items:center;gap:7px;margin-top:9px;color:var(--qt-danger);font-size:10px}
.page-footer{justify-content:space-between;gap:12px;padding-top:17px;color:var(--qt-muted);font-size:10px}
.page-footer span{display:flex;align-items:center;gap:8px}
.page-footer i{width:4px;height:4px;box-shadow:none;background:var(--qt-neutral)}
.target-row:last-child,.detail-row:last-of-type,.health-row:last-of-type{border-bottom:0}
.snapshot-clock svg{color:var(--qt-muted)}
@keyframes spin{to{transform:rotate(360deg)}
}

@media(max-width:1150px){.main-grid{grid-template-columns:minmax(0,1.45fr) minmax(260px,.9fr)}
.flow-legend{gap:10px}
.metric-card{padding:13px}
.metric-value{font-size:21px}
}

@media(max-width:850px){.main-grid{grid-template-columns:1fr}
.side-stack{display:grid;grid-template-columns:1fr 1fr}
.lower-grid{grid-template-columns:1fr 1fr}
.flow-panel{min-height:0}
}

@media(max-width:600px){.topbar{height:56px}
.brand strong{font-size:10px}
.brand img{width:29px;height:29px}
.topbar-right{gap:5px}
.readonly-pill{display:none}
.source-pill{padding:5px 7px;font-size:10px}
.refresh-button{padding:6px 8px}
.dashboard{padding-top:17px}
.hero-row{align-items:flex-start;flex-direction:column;gap:10px}
.hero-row h1{font-size:22px}
.hero-description{max-width:95%;line-height:1.6}
.metrics-grid{grid-template-columns:1fr 1fr;gap:8px}
.metric-card{min-height:103px;padding:11px}
.metric-value{font-size:19px}
.metric-caption{font-size:10px}
.side-stack,.lower-grid{grid-template-columns:1fr}
.panel{padding:12px}
.panel-tools{gap:5px}
.timeframes button{padding:5px 6px}
.flow-legend{gap:8px}
.flow-meta{margin-left:0}
.target-row{grid-template-columns:minmax(82px,1fr) 52px minmax(66px,.7fr) minmax(76px,.75fr);gap:5px}
.page-footer{align-items:flex-start;flex-direction:column}
}
</style>
