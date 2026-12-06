<script lang="ts" setup>
import type { OrderflowPair, OrderflowStats } from '#/api/orderflow';

import { onScopeDispose, ref, shallowRef, watch } from 'vue';

import { getOrderflowStats, OrderflowRequestError } from '#/api/orderflow';

const pair = ref<OrderflowPair>('');
const stats = shallowRef<OrderflowStats>();
const status = ref<'error' | 'expired' | 'forbidden' | 'loading' | 'ready'>(
  'loading',
);
const receivedAt = ref('');
let active: AbortController | undefined;

async function loadStats() {
  active?.abort();
  const request = new AbortController();
  active = request;
  status.value = 'loading';
  try {
    const next = await getOrderflowStats(pair.value, request.signal);
    if (active !== request) return;
    stats.value = next;
    receivedAt.value = new Date().toLocaleTimeString('zh-CN', {
      hour12: false,
    });
    status.value = 'ready';
  } catch (error) {
    if (active !== request) return;
    if (
      error instanceof OrderflowRequestError &&
      (error.status === 401 || error.status === 403)
    ) {
      stats.value = undefined;
      status.value = error.status === 401 ? 'expired' : 'forbidden';
    } else {
      status.value = 'error';
    }
  }
}

watch(
  pair,
  () => {
    stats.value = undefined;
    void loadStats();
  },
  { flush: 'sync', immediate: true },
);

onScopeDispose(() => {
  active?.abort();
  active = undefined;
});

const percentage = new Intl.NumberFormat('zh-CN', {
  maximumFractionDigits: 2,
  minimumFractionDigits: 2,
  style: 'percent',
});

function formatPercentage(value: null | number) {
  return value === null ? '未知' : percentage.format(value);
}
</script>

<template>
  <section class="orderflow" aria-labelledby="orderflow-title">
    <header class="orderflow-heading">
      <div>
        <h1 id="orderflow-title">订单流统计</h1>
        <p>USDT 永续合约的 5 分钟成交量突增</p>
      </div>
      <div class="orderflow-controls">
        <label for="orderflow-pair">交易对</label>
        <select id="orderflow-pair" v-model="pair">
          <option value="">全部</option>
          <option value="BTC/USDT:USDT">BTC/USDT</option>
          <option value="ETH/USDT:USDT">ETH/USDT</option>
        </select>
        <button
          id="orderflow-refresh"
          type="button"
          :disabled="status === 'loading'"
          @click="loadStats"
        >
          刷新统计
        </button>
      </div>
    </header>

    <p v-if="status === 'loading'" class="orderflow-status" role="status">
      正在读取统计…
    </p>
    <p
      v-else-if="status === 'error'"
      class="orderflow-status orderflow-error"
      role="alert"
    >
      {{
        stats
          ? '刷新失败。下方为上次读取的结果，请刷新重试。'
          : '暂时无法读取统计，请刷新重试。'
      }}
    </p>
    <p
      v-else-if="status === 'expired'"
      class="orderflow-status orderflow-error"
      role="alert"
    >
      登录已过期，请重新登录。
    </p>
    <p
      v-else-if="status === 'forbidden'"
      class="orderflow-status orderflow-error"
      role="alert"
    >
      当前会话没有访问权限。
    </p>

    <template v-if="stats">
      <dl class="orderflow-counts">
        <div>
          <dt>突增观测</dt>
          <dd>{{ stats.counts.total }}</dd>
        </div>
        <div>
          <dt>全部窗口已成熟</dt>
          <dd>{{ stats.counts.matured ?? '未知' }}</dd>
        </div>
        <div>
          <dt>待定</dt>
          <dd>{{ stats.counts.unknown ?? '未知' }}</dd>
        </div>
        <div>
          <dt>无效</dt>
          <dd>{{ stats.counts.invalid ?? '未知' }}</dd>
        </div>
      </dl>
      <p v-if="stats.counts.total === 0" class="orderflow-status" role="status">
        暂无突增观测。
      </p>
      <div class="orderflow-table">
        <table>
          <caption>
            各窗口独立统计成熟样本。
          </caption>
          <thead>
            <tr>
              <th scope="col">到期窗口</th>
              <th scope="col">成熟样本</th>
              <th scope="col">平均毛收益</th>
              <th scope="col">胜率</th>
              <th scope="col">实际费率</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="window in stats.windows" :key="window.horizon">
              <th scope="row">{{ window.horizon }}</th>
              <td>{{ window.sampleCount ?? '未知' }}</td>
              <td>{{ formatPercentage(window.grossReturn) }}</td>
              <td>{{ formatPercentage(window.winRate) }}</td>
              <td>{{ formatPercentage(window.actualFee) }}</td>
            </tr>
          </tbody>
        </table>
      </div>
      <div class="orderflow-details">
        <div>
          <h2>采集预热</h2>
          <p v-if="stats.warmup.length === 0">预热状态未知。</p>
          <ul v-else>
            <li v-for="entry in stats.warmup" :key="entry.pair">
              <strong>{{ entry.pair }}</strong>
              <span
                >{{ entry.valid ?? '未知' }} / {{ entry.required ?? '未知' }} 根
                K 线</span
              >
              <span>{{
                entry.ready === null
                  ? '状态未知'
                  : entry.ready
                    ? '就绪'
                    : '未就绪'
              }}</span>
            </li>
          </ul>
        </div>
        <dl>
          <div>
            <dt>本地读取时间</dt>
            <dd>{{ receivedAt }}</dd>
          </div>
          <div>
            <dt>统计口径</dt>
            <dd>{{ stats.method }}</dd>
          </div>
        </dl>
      </div>
    </template>
  </section>
</template>

<style scoped>
.orderflow {
  --rule: #284154;
  --muted: #a8bfcd;
  --accent: #7fd4e5;
  display: grid;
  gap: 1.35rem;
  max-width: 80rem;
  margin: 1rem auto;
  padding: clamp(1rem, 3vw, 2.5rem);
  border: 1px solid var(--rule);
  border-radius: 0.6rem;
  background: #102433;
  color: #edf5fb;
}
.orderflow-heading,
.orderflow-controls,
.orderflow-details,
.orderflow-details li {
  display: flex;
  flex-wrap: wrap;
  align-items: end;
  gap: 0.65rem;
}
.orderflow-heading,
.orderflow-details {
  justify-content: space-between;
}
.orderflow h1 {
  margin: 0;
  font-size: clamp(1.6rem, 4vw, 2.3rem);
  font-weight: 650;
  line-height: 1.15;
}
.orderflow h2 {
  margin: 0 0 0.5rem;
  font-size: 0.95rem;
}
.orderflow p {
  margin: 0.45rem 0 0;
  color: var(--muted);
}
.orderflow-controls {
  align-items: center;
}
.orderflow-controls select,
.orderflow-controls button {
  min-height: 2.5rem;
  border: 1px solid #4f6b7d;
  border-radius: 0.3rem;
  background: #1a3648;
  color: inherit;
  padding: 0.35rem 0.65rem;
}
.orderflow-controls button {
  color: var(--accent);
  font-weight: 600;
}
.orderflow-controls button:disabled {
  opacity: 0.6;
}
.orderflow-controls :focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 3px;
}
.orderflow p.orderflow-status {
  margin: 0;
}
.orderflow p.orderflow-error {
  color: #ffd2ab;
}
.orderflow-counts {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(8rem, 1fr));
  gap: 0.65rem;
  margin: 0;
  padding-block: 0.9rem;
  border-block: 1px solid var(--rule);
}
.orderflow dt {
  color: var(--muted);
  font-size: 0.85rem;
}
.orderflow dd {
  margin: 0;
}
.orderflow-counts dd {
  font-size: 1.5rem;
  font-weight: 650;
  font-variant-numeric: tabular-nums;
}
.orderflow-table {
  overflow-x: auto;
}
.orderflow table {
  width: 100%;
  border-collapse: collapse;
  text-align: right;
  font-variant-numeric: tabular-nums;
}
.orderflow caption {
  padding-bottom: 0.5rem;
  color: var(--muted);
  text-align: left;
}
.orderflow th,
.orderflow td {
  padding: 0.65rem 0.45rem;
  border-bottom: 1px solid var(--rule);
}
.orderflow th:first-child {
  text-align: left;
  white-space: nowrap;
}
.orderflow tbody th {
  color: var(--accent);
}
.orderflow-details {
  align-items: start;
}
.orderflow-details dl,
.orderflow-details ul {
  display: grid;
  gap: 0.45rem;
  margin: 0;
  padding: 0;
}
.orderflow-details dl div {
  display: grid;
  grid-template-columns: 6rem 1fr;
  gap: 0.45rem;
}
.orderflow-details dd {
  overflow-wrap: anywhere;
}
</style>
