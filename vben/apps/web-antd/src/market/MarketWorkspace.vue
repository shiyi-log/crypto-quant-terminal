<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue';

import type { Feed, MarketSnapshot, Pair, Timeframe } from './market-feed';

import { getMarketSnapshot, isSnapshotStale, MarketError } from './market-feed';
import { formatNumber, formatTime } from './market-format';
import MarketChart from './MarketChart.vue';

const props = defineProps<{ token: string }>();
const emit = defineEmits<{ expired: [] }>();

const pairs: ReadonlyArray<{ label: string; value: Pair }> = [
  { label: 'BTC / USDT', value: 'BTC/USDT:USDT' },
  { label: 'ETH / USDT', value: 'ETH/USDT:USDT' },
  { label: 'TRX / USDT', value: 'TRX/USDT:USDT' },
];
const periods: ReadonlyArray<{ label: string; value: Timeframe }> = [
  { label: '5 分钟', value: '5m' },
  { label: '15 分钟', value: '15m' },
  { label: '1 小时', value: '1h' },
  { label: '4 小时', value: '4h' },
];
const pair = ref<Pair>('BTC/USDT:USDT');
const timeframe = ref<Timeframe>('1h');
const source = ref<Feed>('snapshot');
const snapshot = shallowRef<MarketSnapshot>();
const pending = ref(false);
const error = ref<MarketError['code']>();
const now = ref(Date.now());
let request: AbortController | undefined;
let clock: ReturnType<typeof setInterval> | undefined;

const asset = computed(() => pair.value.split('/')[0]);
const latest = computed(() => snapshot.value?.candles.at(-1));
const recent = computed(() => snapshot.value?.candles.slice(-6).reverse() ?? []);
const change = computed(() => (latest.value ? latest.value.close / latest.value.open - 1 : null));
const stale = computed(
  () =>
    snapshot.value &&
    isSnapshotStale(snapshot.value, timeframe.value, now.value, Boolean(error.value)),
);
const status = computed(() => {
  if (!props.token || error.value === 'expired') return '登录已过期';
  if (error.value === 'forbidden') return '没有行情读取权限';
  if (pending.value) return '正在读取行情';
  if (stale.value) return '行情已过期';
  if (error.value === 'invalid') return '行情响应无法识别';
  if (error.value) return '行情暂时不可用';
  if (latest.value) return source.value === 'archive' ? '归档已读取' : '快照已读取';
  return source.value === 'archive' ? '没有归档行情' : '没有快照行情';
});
const detail = computed(() => {
  if (error.value === 'forbidden') return '当前账号无法访问行情。';
  if (!props.token || error.value === 'expired') return '请重新登录后查看。';
  if (error.value === 'invalid')
    return latest.value
      ? '刷新收到无效数据，以下为上次成功读取的 K 线。'
      : '收到的行情格式不正确，请刷新重试。';
  if (error.value)
    return latest.value
      ? '刷新失败，以下为上次成功读取的 K 线。'
      : '未能连接行情服务，请刷新重试。';
  if (pending.value)
    return latest.value ? '正在刷新，暂时显示上次读取的行情。' : '正在获取所选市场和周期的 K 线。';
  if (stale.value) return '最近一根 K 线的起始时间距今已超过两个所选周期。';
  return source.value === 'archive'
    ? '本地数据库尚无这一交易对和周期的记录，可切换到 Binance 快照。'
    : '来源没有返回 K 线，请更换周期或稍后刷新。';
});
const statusTone = computed(() =>
  error.value || stale.value ? 'warning' : latest.value && !pending.value ? 'ready' : 'neutral',
);
const percent = new Intl.NumberFormat('zh-CN', {
  maximumFractionDigits: 2,
  minimumFractionDigits: 2,
  signDisplay: 'exceptZero',
  style: 'percent',
});

async function load(clear = false) {
  if (!clear && pending.value) return;
  request?.abort();
  if (clear) snapshot.value = undefined;
  error.value = undefined;
  if (!props.token) {
    pending.value = false;
    return;
  }
  const active = new AbortController();
  request = active;
  pending.value = true;
  try {
    const result = await getMarketSnapshot(
      { pair: pair.value, source: source.value, timeframe: timeframe.value },
      props.token,
      active.signal,
    );
    // 切换品种或登录身份后，已取消的请求即使迟到也不能改写当前行情。
    if (request === active && !active.signal.aborted) {
      snapshot.value = result;
      now.value = Date.now();
    }
  } catch (cause) {
    if (request !== active || active.signal.aborted) return;
    error.value = cause instanceof MarketError ? cause.code : 'unavailable';
    now.value = Date.now();
    if (error.value === 'expired' || error.value === 'forbidden') snapshot.value = undefined;
    if (error.value === 'expired') emit('expired');
  } finally {
    if (request === active) pending.value = false;
  }
}

watch([pair, timeframe, source, () => props.token], () => void load(true), { immediate: true });
onMounted(() => {
  clock = setInterval(() => {
    now.value = Date.now();
  }, 15_000);
});
onBeforeUnmount(() => {
  request?.abort();
  clearInterval(clock);
});
</script>

<template>
  <section class="market" aria-labelledby="market-title">
    <header class="market__header">
      <div>
        <h1 id="market-title">市场行情</h1>
        <p>查看 Binance 永续合约 K 线及本地归档。</p>
      </div>
      <button
        class="market__refresh"
        type="button"
        :aria-disabled="pending || !token"
        @click="load()"
      >
        <svg
          aria-hidden="true"
          width="17"
          height="17"
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          stroke-linecap="round"
          stroke-linejoin="round"
          stroke-width="1.65"
        >
          <path d="M20 8a8.5 8.5 0 1 0 .3 7M20 3.5V8h-4.5" />
        </svg>
        刷新行情
      </button>
    </header>

    <div class="market__surface">
      <div class="market__toolbar" aria-label="行情筛选" role="group">
        <label
          >交易对
          <select v-model="pair">
            <option v-for="item in pairs" :key="item.value" :value="item.value">
              {{ item.label }}
            </option>
          </select>
        </label>
        <label
          >周期
          <select v-model="timeframe">
            <option v-for="item in periods" :key="item.value" :value="item.value">
              {{ item.label }}
            </option>
          </select>
        </label>
        <label
          >数据来源
          <select v-model="source">
            <option value="snapshot">Binance 快照</option>
            <option value="archive">本地归档</option>
          </select>
        </label>
        <p class="market__status" role="status" :data-tone="statusTone">{{ status }}</p>
      </div>

      <div class="market__body" :aria-busy="pending">
        <section class="market__plot" aria-label="K 线行情">
          <div class="market__instrument">
            <h2>{{ asset }} / USDT</h2>
            <span>U 本位永续</span>
          </div>
          <div v-if="latest" class="market__price">
            <strong>{{ formatNumber(latest.close) }}</strong>
            <span>USDT</span>
            <span
              v-if="change !== null"
              class="market__change"
              :data-direction="change === 0 ? 'flat' : change > 0 ? 'up' : 'down'"
              title="该 K 线的开盘至最新价格变动"
            >
              {{ percent.format(change) }} <span>本周期</span>
            </span>
          </div>
          <p v-if="latest && (stale || pending)" class="market__notice">{{ detail }}</p>
          <MarketChart
            v-if="snapshot && latest"
            :candles="snapshot.candles"
            :timeframe="timeframe"
          />
          <div v-else class="market__placeholder">
            <svg
              aria-hidden="true"
              width="33"
              height="33"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-linecap="round"
              stroke-linejoin="round"
              stroke-width="1.3"
            >
              <path d="M3 3v18h18M8 7v10m4-13v9m4-5v10" />
              <path d="M7 10h2v4H7zm4-3h2v3h-2zm4 5h2v3h-2z" fill="var(--market-surface)" />
            </svg>
            <p>{{ detail }}</p>
          </div>
        </section>
        <aside class="market__facts" aria-labelledby="market-facts-title">
          <h2 id="market-facts-title">数据概况</h2>
          <dl>
            <div>
              <dt>来源</dt>
              <dd>{{ source === 'archive' ? '本地 PostgreSQL' : 'Binance 永续合约' }}</dd>
            </div>
            <div>
              <dt>最近 K 线起始时间</dt>
              <dd>
                <time v-if="latest" :datetime="latest.date">{{ formatTime(latest.time) }} UTC</time
                ><span v-else>{{ snapshot ? '无记录' : '未知' }}</span>
              </dd>
            </div>
            <div>
              <dt>查询完成时间</dt>
              <dd>
                <time v-if="snapshot" :datetime="new Date(snapshot.receivedAt).toISOString()"
                  >{{ formatTime(snapshot.receivedAt) }} UTC</time
                ><span v-else>尚未读取</span>
              </dd>
            </div>
            <div>
              <dt>本次 K 线数量</dt>
              <dd>{{ snapshot ? snapshot.candles.length : '—' }}</dd>
            </div>
          </dl>
          <p>仅在打开页面、切换筛选或手动刷新时读取。最近一根 K 线可能尚未收盘。</p>
        </aside>
      </div>
    </div>

    <section v-if="recent.length" class="market__history" aria-labelledby="market-history-title">
      <h2 id="market-history-title">最近 K 线</h2>
      <div class="market__table" role="region" aria-labelledby="market-history-title" tabindex="0">
        <table aria-label="最近 K 线明细，价格单位 USDT">
          <thead>
            <tr>
              <th scope="col">起始时间 (UTC)</th>
              <th scope="col">开盘</th>
              <th scope="col">最高</th>
              <th scope="col">最低</th>
              <th scope="col">最新</th>
              <th scope="col">成交量 ({{ asset }})</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="candle in recent" :key="candle.date">
              <th scope="row">
                <time :datetime="candle.date">{{ formatTime(candle.time) }}</time>
              </th>
              <td>{{ formatNumber(candle.open) }}</td>
              <td>{{ formatNumber(candle.high) }}</td>
              <td>{{ formatNumber(candle.low) }}</td>
              <td>{{ formatNumber(candle.close) }}</td>
              <td>{{ formatNumber(candle.volume) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>
  </section>
</template>

<style scoped>
.market {
  --market-brand: var(--qt-accent, #285cd6);
  --market-ink: var(--qt-ink, #10243b);
  --market-muted: var(--qt-muted, #495f76);
  --market-surface: var(--qt-surface, #fff);
  --market-divider: var(--qt-border, #dbe4ec);
  --market-positive: var(--qt-positive, #14715e);
  --market-negative: var(--qt-negative, #a13248);
  --market-warning: var(--qt-warning, #78511b);
  --market-soft: var(--qt-bg, #edf2f7);
  display: grid;
  max-width: 91rem;
  min-width: 0;
  margin-inline: auto;
  gap: 1.25rem;
  color: var(--market-ink);
}
.market :where(h1, h2, p, dl, dd) {
  margin: 0;
}
.market :where(button, select, [tabindex]):focus-visible {
  outline: 2px solid var(--market-brand);
  outline-offset: 3px;
}
.market__header {
  display: flex;
  flex-wrap: wrap;
  gap: 0.75rem 1.25rem;
  align-items: end;
  justify-content: space-between;
}
.market__header h1 {
  font-size: clamp(1.75rem, 3vw, 2.5rem);
  font-weight: 670;
  line-height: 1.15;
}
.market__header p {
  margin-top: 0.4rem;
  color: var(--market-muted);
  line-height: 1.6;
}
.market__refresh {
  display: inline-flex;
  gap: 0.45rem;
  align-items: center;
}
.market :where(button, select) {
  min-height: 44px;
  border: 1px solid var(--qt-field-border, #788da4);
  border-radius: 8px;
  padding: 0.45rem 0.75rem;
  background: var(--market-surface);
  color: var(--market-ink);
  font: inherit;
  cursor: pointer;
}
.market :where(button, select):hover:not([aria-disabled='true']) {
  border-color: var(--market-brand);
}
.market button[aria-disabled='true'] {
  opacity: 0.6;
  cursor: wait;
}
.market__surface,
.market__history {
  overflow: hidden;
  border: 1px solid var(--market-divider);
  border-radius: 14px;
  background: var(--market-surface);
}
.market__toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 0.75rem;
  align-items: end;
  padding: 0.9rem clamp(0.75rem, 2.6vw, 1.5rem);
  border-bottom: 1px solid var(--market-divider);
}
.market__toolbar label {
  display: grid;
  gap: 0.2rem;
  min-width: 0;
  color: var(--market-muted);
  font-size: 0.875rem;
}
.market__toolbar select {
  max-width: 100%;
  font-size: 0.9375rem;
}
.market__status {
  display: inline-flex;
  align-items: center;
  min-height: 44px;
  margin-inline-start: auto;
  padding-inline: 0.4rem;
  font-size: 0.875rem;
  color: var(--market-muted);
}
.market__status::before {
  width: 0.48rem;
  height: 0.48rem;
  margin-inline-end: 0.5rem;
  border-radius: 50%;
  background: currentcolor;
  content: '';
}
.market__status[data-tone='ready'] {
  color: var(--market-positive);
}
.market__status[data-tone='warning'],
.market__notice {
  color: var(--market-warning);
}
.market__body {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(11rem, 24%);
}
.market__plot {
  min-width: 0;
  padding: 1.3rem clamp(0.75rem, 2.6vw, 1.5rem) 1.15rem;
}
.market__instrument {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: 0.35rem 0.65rem;
}
.market__instrument h2 {
  color: var(--market-ink);
  font-size: 1.15rem;
  font-weight: 680;
}
.market__instrument > span {
  color: var(--market-muted);
  font-size: 0.8125rem;
}
.market__price {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  min-width: 0;
  gap: 0.25rem 0.65rem;
  margin-top: 0.35rem;
  color: var(--market-muted);
  font-size: 0.8125rem;
}
.market__price strong {
  color: var(--market-ink);
  font-size: clamp(1.7rem, 3.6vw, 2.5rem);
  font-weight: 670;
  font-variant-numeric: tabular-nums;
  line-height: 1.18;
  overflow-wrap: anywhere;
}
.market__change {
  color: var(--market-muted);
  font-variant-numeric: tabular-nums;
}
.market__change[data-direction='up'] {
  color: var(--market-positive);
}
.market__change[data-direction='down'] {
  color: var(--market-negative);
}
.market__change span {
  color: var(--market-muted);
}
.market__notice {
  margin-top: 0.6rem;
  font-size: 0.875rem;
}
.market__placeholder {
  display: grid;
  min-height: 19rem;
  place-content: center;
  justify-items: center;
  gap: 0.65rem;
  padding: 1rem;
  color: var(--market-muted);
  line-height: 1.55;
  text-align: center;
}
.market__placeholder svg {
  color: var(--market-brand);
}
.market__facts {
  border-inline-start: 1px solid var(--market-divider);
  padding: 1.45rem 1rem;
}
.market__facts h2,
.market__history h2 {
  font-size: 1rem;
  font-weight: 680;
}
.market__facts dl {
  margin-top: 0.45rem;
}
.market__facts dl > div {
  padding-block: 0.7rem;
  border-bottom: 1px solid var(--market-divider);
}
.market__facts dt,
.market__facts p {
  color: var(--market-muted);
  font-size: 0.8125rem;
  line-height: 1.55;
}
.market__facts dd {
  margin-top: 0.15rem;
  font-size: 0.9rem;
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}
.market__facts p {
  margin-top: 0.75rem;
}
.market__history h2 {
  padding: 1rem clamp(0.75rem, 2.6vw, 1.5rem);
}
.market__table {
  max-width: 100%;
  overflow-x: auto;
}
.market__table:focus-visible {
  outline-offset: -2px;
}
.market table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.875rem;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.market th,
.market td {
  padding: 0.65rem clamp(0.75rem, 2.6vw, 1.5rem);
  border-top: 1px solid var(--market-divider);
  text-align: right;
}
.market th:first-child {
  text-align: left;
}
.market thead th {
  background: var(--market-soft);
  color: var(--market-muted);
  font-weight: 550;
}
.market tbody th {
  font-weight: 500;
}
@media (max-width: 850px) {
  .market__body {
    grid-template-columns: minmax(0, 1fr);
  }
  .market__facts {
    border-inline-start: 0;
    border-top: 1px solid var(--market-divider);
  }
  .market__facts dl {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(min(9.5rem, 100%), 1fr));
    column-gap: 1rem;
  }
}
@media (max-width: 470px) {
  .market__toolbar label {
    flex: 1 0 42%;
  }
  .market__status {
    margin-inline-start: 0;
  }
  .market__placeholder {
    min-height: 13rem;
  }
}
@media (prefers-contrast: more) {
  .market {
    --market-divider: var(--market-muted);
  }
}
</style>
