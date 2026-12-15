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
  type QuantAccount,
  type QuantHealth,
  type QuantPortfolio,
  type QuantRisk,
  type QuantSignal,
  type QuantSignals,
  type QuantUniverseItem,
} from '#/api/quant';

import SignalField from './signal-field.vue';

const router = useRouter();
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
const universe = ref(makeState<{ items?: QuantUniverseItem[]; source?: string; as_of_ms?: number }>());
const signals = ref(makeState<QuantSignals>());
const portfolio = ref(makeState<QuantPortfolio>());
const risk = ref(makeState<QuantRisk>());
const health = ref(makeState<QuantHealth>());
const activity = ref(makeState<{ items?: Record<string, unknown>[]; source?: string; as_of_ms?: number; status?: string }>());
const timeframe = ref<(typeof timeframes)[number]['key']>('15m');
const focused = ref('');
const paused = ref(false);
const refreshing = ref(false);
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
  await Promise.all([
    loadInto(account.value, getQuantAccount),
    loadInto(universe.value, getQuantUniverse),
    loadInto(signals.value, getQuantSignals),
    loadInto(portfolio.value, getQuantPortfolio),
    loadInto(risk.value, getQuantRisk),
    loadInto(health.value, getQuantHealth),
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
const portfolioUnavailable = computed(() => portfolio.value.data?.status === 'unavailable');
const visualSignals = computed(() =>
  signalRows.value.filter(
    (item): item is QuantSignal & { symbol: string; score: string; side: 'long' | 'short' | 'flat'; rank: number } =>
      Boolean(item.symbol) && item.score !== undefined && typeof item.rank === 'number' && ['long', 'short', 'flat'].includes(item.side ?? ''),
  ),
);
const visualTargets = computed(() =>
  targetRows.value.filter(
    (item): item is NonNullable<typeof item> & { symbol: string; notional: string; side: 'long' | 'short' } =>
      Boolean(item.symbol) && item.notional !== undefined && ['long', 'short'].includes(item.side ?? ''),
  ),
);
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
  return timestamps.length ? Math.max(0, Date.now() - Math.min(...timestamps)) : null;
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

const sideLabel = (side?: string) =>
  side === 'long' ? '做多' : side === 'short' ? '做空' : side === 'flat' ? '观望' : '未知';

onMounted(() => void refreshSnapshot());
</script>

<template>
  <div class="quant-shell">
    <header class="topbar">
      <div class="brand">
        <img src="/quant-mark.svg" alt="" />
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
          <div v-if="signals.loading || portfolio.loading" class="field-state">正在读取信号与目标组合…</div>
          <div v-else-if="signals.error || portfolio.error || signalsUnavailable || portfolioUnavailable" class="field-state field-state--error">
            <IconifyIcon icon="lucide:wifi-off" />
            <strong>市场数据暂不可用</strong>
            <span>{{ signals.error || portfolio.error || '公共行情接口未返回可用快照' }}</span>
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
              <div class="detail-row"><span>候选名义价值</span><strong>{{ targetRows.find((item) => item.symbol === focused)?.notional ? `${formatMoney(targetRows.find((item) => item.symbol === focused)?.notional)} USDT` : '暂无目标' }}</strong></div>
              <button class="detail-action" @click="openFocusedDetail">查看信号记录 <span>→</span></button>
            </div>
            <p v-if="universe.error" class="inline-error">行情快照不可用：{{ universe.error }}</p>
          </article>

          <article class="panel health-panel">
            <header class="panel-heading"><div><h2>连接与数据新鲜度</h2><p>只读服务状态 · 最近快照</p></div><IconifyIcon :icon="health.data?.status === 'ok' ? 'lucide:wifi' : 'lucide:wifi-off'" :class="health.data?.status === 'ok' ? 'health-ok' : 'health-down'" /></header>
            <div class="health-row"><span>量化 API</span><strong :class="health.data?.status === 'ok' ? 'positive' : ''">{{ health.loading ? '检查中' : health.error ? '未连接' : health.data?.status === 'ok' ? '已连接' : health.data?.status ?? '状态未知' }}</strong></div>
            <div class="health-row"><span>市场与账户数据</span><strong :class="freshness !== null && freshness < 90_000 ? 'positive' : 'warning'">{{ formatAge(freshness) }}</strong></div>
            <div class="health-row"><span>账户仓位</span><strong>{{ account.data?.positions === null || account.data?.positions === undefined ? '未知' : `${positionsCount} 个` }}</strong></div>
            <div class="health-row"><span>开仓单状态</span><strong>{{ activity.loading ? '读取中' : activity.error || activity.data?.status === 'not_configured' ? '未知' : activity.data?.items ? `${(activity.data.items as unknown[]).length} 笔订单` : '未知' }}</strong></div>
            <div v-if="risk.data?.reasons?.length" class="risk-reasons"><span>风险提示</span><ul><li v-for="reason in risk.data.reasons" :key="reason">{{ reason }}</li></ul></div>
            <p v-if="health.error" class="inline-error">{{ health.error }}</p>
          </article>
        </aside>
      </section>

      <section class="lower-grid">
        <article class="panel table-panel">
          <header class="panel-heading"><div><h2>多空目标</h2><p>来自组合目标快照，不代表已成交持仓</p></div><button class="text-button" @click="go('/quant/portfolio')">全部目标 <span>↗</span></button></header>
          <div v-if="portfolio.loading" class="inline-state">正在读取组合目标…</div>
          <div v-else-if="portfolio.error" class="inline-state inline-state--error">读取失败：{{ portfolio.error }}</div>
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
          <div class="snapshot-stat"><span>保护单状态</span><strong>{{ risk.data?.maintain_protection === true ? '维持中' : risk.data?.maintain_protection === false ? '未确认' : '未知' }}</strong></div>
          <div class="snapshot-stat"><span>开仓单取消要求</span><strong>{{ risk.data?.cancel_opening_orders === true ? '需要取消' : risk.data?.cancel_opening_orders === false ? '无需取消' : '未知' }}</strong></div>
          <div v-if="risk.data?.mode === 'reduce_only'" class="protection-alert"><IconifyIcon icon="lucide:shield-alert" />风险闸门已进入仅减仓模式</div>
        </article>
      </section>
      <footer class="page-footer"><span>QUANT TERMINAL <i /> 独立只读界面</span><span>数据新鲜度 {{ formatAge(freshness) }} <i /> {{ sourceLabel }} <i /> 时间周期 {{ timeframe }}</span></footer>
    </main>
  </div>
</template>

<style scoped>
.quant-shell{--bg:#08111f;--panel:#0d1929;--line:rgba(133,164,195,.15);--text:#e7eef8;--muted:#8295ae;--cyan:#7ce2db;--violet:#b99de5;min-height:100%;color:var(--text);background:radial-gradient(ellipse at 48% -20%,rgba(49,107,150,.24),transparent 50%),linear-gradient(180deg,#091423,#080f1b 68%);font-family:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}.topbar{height:64px;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;padding:0 clamp(16px,2.4vw,36px);background:rgba(8,16,28,.72);backdrop-filter:blur(12px)}.brand,.topbar-right,.source-pill,.refresh-button,.snapshot-clock,.metric-caption,.panel-heading,.panel-tools,.flow-legend,.symbol-title,.target-symbol,.page-footer{display:flex;align-items:center}.brand{gap:11px}.brand img{width:34px;height:34px}.brand strong{display:block;font-size:11px;letter-spacing:.12em;color:#e6f1fd}.brand span{display:block;margin-top:3px;color:var(--muted);font-size:10px;letter-spacing:.05em}.topbar-right{gap:10px}.source-pill,.readonly-pill{border:1px solid var(--line);border-radius:20px;padding:6px 10px;color:#b8c7d9;font-size:10px}.source-pill{gap:7px}.source-pill i,.page-footer i{width:6px;height:6px;display:inline-block;border-radius:50%;background:var(--cyan);box-shadow:0 0 9px rgba(124,226,219,.7)}.source-pill.is-synthetic i{background:#efc17b;box-shadow:0 0 8px rgba(239,193,123,.5)}.readonly-pill{color:#a4b1c3}.refresh-button,.motion-toggle,.timeframes button{border:1px solid var(--line);background:rgba(255,255,255,.035);color:#cbd7e5;cursor:pointer}.refresh-button{gap:7px;border-radius:8px;padding:7px 11px;font-size:11px}.refresh-button:disabled{opacity:.6;cursor:progress}.spinning{animation:spin .9s linear infinite}.dashboard{max-width:1720px;margin:0 auto;padding:24px clamp(16px,2.4vw,36px) 16px}.hero-row{display:flex;align-items:flex-end;justify-content:space-between;margin-bottom:19px}.eyebrow{margin:0 0 8px;color:#83d8de;font-size:10px;font-weight:650;letter-spacing:.13em}.eyebrow span{padding:0 6px;color:#5b718f}.hero-row h1{margin:0;color:#f0f5fc;font-size:25px;font-weight:580;letter-spacing:.02em}.hero-row h1 span{color:#91a5bd;font-size:14px;font-weight:450;margin-left:8px}.hero-description{margin:8px 0 0;color:var(--muted);font-size:11px}.snapshot-clock{gap:7px;color:#8398b1;font-size:10px;padding-bottom:3px}.metrics-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:13px}.metric-card,.panel{position:relative;overflow:hidden;border:1px solid var(--line);border-radius:12px;background:linear-gradient(140deg,rgba(16,31,49,.96),rgba(12,23,38,.94));box-shadow:0 8px 25px rgba(2,7,16,.14)}.metric-card{padding:15px 17px;min-height:112px}.metric-card:after{position:absolute;content:"";right:-30px;bottom:-59px;width:135px;height:103px;border:1px solid rgba(117,190,204,.11);border-radius:50%;box-shadow:0 0 0 10px rgba(117,190,204,.025),0 0 0 22px rgba(117,190,204,.018)}.metric-caption{justify-content:space-between;color:#9cb0c7;font-size:11px}.metric-icon{width:27px;height:27px;border:1px solid rgba(122,211,214,.18);border-radius:8px;display:grid;place-items:center;color:#8edcdd}.metric-icon.up{color:#77dac0}.metric-icon.down{color:#e69dad}.metric-value{font-variant-numeric:tabular-nums;margin:13px 0 5px;color:#f2f6fc;font-size:24px;font-weight:570;line-height:1.1}.metric-value small{margin-left:7px;color:#8094ad;font-size:10px;font-weight:450}.metric-foot{position:relative;z-index:1;margin:0;color:#8093aa;font-size:10px}.metric-foot span{padding:0 5px;color:#51667f}.positive{color:#74d8bd!important}.negative{color:#e89aa7!important}.warning{color:#e7bd7e!important}.risk-card--alert{border-color:rgba(231,139,155,.38);background:linear-gradient(140deg,rgba(51,29,43,.95),rgba(29,25,41,.94))}.risk-card--alert .metric-value{color:#f0a6b0;font-size:19px}.main-grid{display:grid;grid-template-columns:minmax(0,1.85fr) minmax(290px,.85fr);gap:13px}.panel{padding:15px}.flow-panel{min-height:432px}.panel-heading{justify-content:space-between;gap:12px;margin-bottom:12px}.panel-heading h2{margin:0;color:#e4edf8;font-size:13px;font-weight:600;letter-spacing:.015em}.panel-heading p{margin:5px 0 0;color:#7388a1;font-size:10px}.panel-tools{justify-content:flex-end;gap:7px;flex-wrap:wrap}.timeframes{display:flex;padding:2px;border:1px solid var(--line);border-radius:7px;background:#091421}.timeframes button{border:0;border-radius:5px;padding:5px 8px;font-size:9px;background:transparent;color:#8194ac}.timeframes button.active{background:rgba(90,174,182,.18);color:#a7ece5;box-shadow:inset 0 0 0 1px rgba(106,201,202,.2)}.motion-toggle{padding:5px 8px;border-radius:6px;font-size:9px;color:#a4b5c8}.field-state{display:flex;min-height:300px;flex-direction:column;align-items:center;justify-content:center;gap:10px;border:1px dashed rgba(135,165,194,.19);border-radius:11px;background:radial-gradient(ellipse at center,rgba(55,102,138,.13),transparent 65%);color:#8fa4bc;font-size:11px;text-align:center}.field-state--error{color:#d0a6b0}.field-state--error strong{color:#e0b3bc;font-size:12px}.field-state button{border:1px solid rgba(122,195,201,.27);border-radius:7px;padding:6px 10px;background:#132634;color:#a7e6df;cursor:pointer;font-size:10px}.flow-legend{gap:17px;min-height:27px;color:#8094ab;font-size:9px;flex-wrap:wrap}.flow-legend>span{display:flex;align-items:center;gap:6px}.legend-dot{width:7px;height:7px;border-radius:50%}.legend-dot.long{background:#73e8de;box-shadow:0 0 6px #73e8de}.legend-dot.short{background:#e2a9d4;box-shadow:0 0 6px #e2a9d4}.legend-dot.neutral{background:#869ab6}.flow-meta{margin-left:auto}.synthetic-note{margin:3px 0 0;color:#d4b77f;font-size:9px}.side-stack{display:flex;flex-direction:column;gap:13px}.side-stack .panel{flex:1}.symbol-panel{min-height:238px}.text-button{white-space:nowrap;border:0;background:none;color:#88d8db;font-size:10px;cursor:pointer}.text-button span{margin-left:3px}.symbol-empty{height:156px;display:grid;place-items:center;color:#7388a1;font-size:10px}.symbol-detail{padding:3px 1px 0}.symbol-title{justify-content:space-between;margin:2px 0 9px}.symbol-title strong{color:#eff5fc;font-size:17px;letter-spacing:.02em}.side-chip{display:inline-flex;align-items:center;border:1px solid rgba(124,226,219,.2);border-radius:20px;padding:3px 8px;color:#89dcd4;background:rgba(70,151,147,.1);font-size:9px}.side-chip.short{color:#e1a9d0;border-color:rgba(212,152,198,.2);background:rgba(141,73,128,.12)}.side-chip.flat{color:#a5b5c8;border-color:rgba(160,181,202,.2);background:rgba(95,117,141,.1)}.detail-row,.health-row,.snapshot-stat{display:flex;justify-content:space-between;align-items:center;gap:12px;min-height:25px;border-bottom:1px solid rgba(125,154,184,.09);color:#8396ad;font-size:9px}.detail-row strong,.health-row strong,.snapshot-stat strong{max-width:65%;overflow:hidden;color:#c9d7e6;font-size:9px;font-weight:550;text-align:right;text-overflow:ellipsis;white-space:nowrap;font-variant-numeric:tabular-nums}.detail-row strong small{color:#71869f;font-size:9px}.detail-action{display:flex;justify-content:space-between;width:100%;margin-top:9px;border:0;background:none;color:#89dbe0;cursor:pointer;text-align:left;font-size:9px}.health-panel{min-height:169px}.health-ok{color:#75d9bd}.health-down{color:#e5a0aa}.health-row{min-height:24px}.risk-reasons{margin-top:8px;color:#e4bd7c;font-size:9px}.risk-reasons ul{margin:4px 0 0;padding-left:17px;color:#d2ac75}.lower-grid{display:grid;grid-template-columns:minmax(0,1.45fr) minmax(260px,.8fr);gap:13px;margin-top:13px}.table-panel,.snapshot-panel{min-height:186px}.target-list{display:flex;flex-direction:column}.target-row{display:grid;grid-template-columns:minmax(90px,1fr) 64px minmax(75px,1fr) minmax(90px,.8fr);align-items:center;gap:10px;min-height:27px;border:0;border-bottom:1px solid rgba(125,154,184,.08);background:none;color:#b8c8da;text-align:left;font-variant-numeric:tabular-nums;cursor:pointer}.target-row:hover{background:rgba(106,190,195,.05)}.target-symbol{gap:7px;font-size:10px;font-weight:600}.target-symbol i{width:6px;height:6px;border-radius:50%;background:#73e8de}.target-symbol i.short{background:#e2a9d4}.target-quantity{overflow:hidden;color:#869bb3;font-size:9px;text-overflow:ellipsis}.target-row strong{text-align:right;color:#d6e2ef;font-size:10px;font-weight:550}.target-row strong small{color:#778da5;font-size:8px}.inline-state{padding:25px 8px;color:#778ca5;text-align:center;font-size:10px}.inline-state--error,.inline-error{color:#d995a1}.inline-error{position:relative;z-index:1;margin:7px 0 0;font-size:9px;overflow-wrap:anywhere}.snapshot-stat{min-height:30px;font-size:10px}.protection-alert{display:flex;align-items:center;gap:7px;margin-top:9px;color:#e7a2ad;font-size:10px}.page-footer{justify-content:space-between;gap:12px;padding-top:17px;color:#62788f;font-size:9px}.page-footer span{display:flex;align-items:center;gap:8px}.page-footer i{width:4px;height:4px;box-shadow:none;background:#5c758f}.health-panel .inline-error{font-size:8px}.target-row:last-child,.detail-row:last-of-type,.health-row:last-of-type{border-bottom:0}.snapshot-clock svg{color:#7590aa}@keyframes spin{to{transform:rotate(360deg)}}
@media(max-width:1150px){.main-grid{grid-template-columns:minmax(0,1.45fr) minmax(260px,.9fr)}.flow-legend{gap:10px}.metric-card{padding:13px}.metric-value{font-size:21px}}
@media(max-width:850px){.main-grid{grid-template-columns:1fr}.side-stack{display:grid;grid-template-columns:1fr 1fr}.lower-grid{grid-template-columns:1fr 1fr}.flow-panel{min-height:0}}
@media(max-width:600px){.topbar{height:56px}.brand strong{font-size:9px}.brand span{font-size:8px}.brand img{width:29px;height:29px}.topbar-right{gap:5px}.readonly-pill{display:none}.source-pill{padding:5px 7px;font-size:8px}.refresh-button{padding:6px 8px}.dashboard{padding-top:17px}.hero-row{align-items:flex-start;flex-direction:column;gap:10px}.hero-row h1{font-size:22px}.hero-description{max-width:95%;line-height:1.6}.snapshot-clock{font-size:9px}.metrics-grid{grid-template-columns:1fr 1fr;gap:8px}.metric-card{min-height:103px;padding:11px}.metric-value{font-size:19px}.metric-caption{font-size:9px}.metric-foot{font-size:8px}.side-stack,.lower-grid{grid-template-columns:1fr}.panel{padding:12px}.panel-tools{gap:5px}.timeframes button{padding:5px 6px;font-size:8px}.motion-toggle{font-size:8px}.flow-legend{gap:8px}.flow-meta{margin-left:0}.target-row{grid-template-columns:minmax(82px,1fr) 52px minmax(66px,.7fr) minmax(76px,.75fr);gap:5px}.target-row strong{font-size:9px}.target-quantity,.target-symbol{font-size:8px}.page-footer{align-items:flex-start;flex-direction:column;font-size:8px}}
</style>
