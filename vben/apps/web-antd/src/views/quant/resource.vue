<script lang="ts" setup>
import { computed, onMounted, ref } from 'vue';
import { useRoute } from 'vue-router';

import { IconifyIcon } from '@vben/icons';

import {
  getQuantResource,
  type QuantAccount,
  type QuantCollection,
  type QuantHealth,
  type QuantPortfolio,
  type QuantResourceKey,
  type QuantRisk,
} from '#/api/quant';

type ResourceData = QuantAccount | QuantCollection | QuantHealth | QuantPortfolio | QuantRisk;

const route = useRoute();
const key = computed(() => (route.meta.resource ?? 'health') as QuantResourceKey);
const loading = ref(true);
const error = ref('');
const data = ref<ResourceData | null>(null);

const title = computed(() => String(route.meta.title ?? '量化资源'));
const subtitle = computed(() => {
  const descriptions: Record<string, string> = {
    account: '单一账户权益、保证金模式与当前仓位快照',
    universe: '当前可用永续合约池与数据质量字段',
    signals: '多周期波动调整动量产生的横截面候选',
    portfolio: '通过风险门后的组合目标与名义规模',
    risk: '加仓权限、停机原因与保护状态',
    health: '服务状态与最近公共快照',
    orders: '接口返回的订单记录。暂无返回时保持空状态',
    fills: '接口返回的逐笔成交记录。暂无返回时保持空状态',
    fees: '手续费与资金费记录。未提供接口时保持未知',
    reconciliation: '账实校验记录。未提供接口时保持未知',
    strategies: '已冻结策略版本。未提供接口时保持未知',
    runs: '研究运行与验收记录。未提供接口时保持未知',
    modes: 'Demo 与纸盘状态。未提供接口时保持未知',
  };
  return descriptions[key.value] ?? '只读量化服务资源';
});

const source = computed(() => data.value && 'source' in data.value ? data.value.source : undefined);
const sourceLabel = computed(() => {
  if (source.value === 'synthetic') return '合成数据 · 联调中';
  if (source.value === 'binance_usdm_public') return 'Binance 公共行情';
  return source.value ? `来源 ${source.value}` : '数据来源未知';
});
const asOf = computed(() => data.value && 'as_of_ms' in data.value ? data.value.as_of_ms : undefined);
const items = computed(() => {
  const value = data.value as QuantCollection | null;
  return Array.isArray(value?.items) ? value.items : [];
});
const hasItemsField = computed(() => data.value !== null && 'items' in data.value);
const resourceStatus = computed(() => data.value && 'status' in data.value ? String(data.value.status ?? '') : '');
const recordsKnownEmpty = computed(() => hasItemsField.value && resourceStatus.value !== 'not_configured' && resourceStatus.value !== 'unknown' && resourceStatus.value !== 'unavailable');
const topLevelRows = computed(() => {
  if (!data.value) return [];
  return Object.entries(data.value).filter(([field, value]) => field !== 'items' && !['source', 'as_of_ms', 'read_only'].includes(field) && ['string', 'number', 'boolean'].includes(typeof value));
});
const accountPositions = computed(() => {
  const value = data.value as QuantAccount | null;
  return Array.isArray(value?.positions) ? value.positions : [];
});
const accountPositionsKnown = computed(() => {
  const value = data.value as QuantAccount | null;
  return Array.isArray(value?.positions);
});
const portfolioTargets = computed(() => {
  const value = data.value as QuantPortfolio | null;
  return Array.isArray(value?.targets) ? value.targets : [];
});
const portfolioTargetsKnown = computed(() => {
  const value = data.value as QuantPortfolio | null;
  return Array.isArray(value?.targets);
});
const riskReasons = computed(() => {
  const value = data.value as QuantRisk | null;
  return Array.isArray(value?.reasons) ? value.reasons : [];
});

async function refresh() {
  loading.value = true;
  error.value = '';
  try {
    data.value = await getQuantResource(key.value);
  } catch (requestError) {
    data.value = null;
    error.value = requestError instanceof Error ? requestError.message : '接口暂不可用';
  } finally {
    loading.value = false;
  }
}

function formatValue(value: unknown) {
  if (value === null || value === undefined || value === '') return '—';
  if (typeof value === 'boolean') return value ? '是' : '否';
  return String(value);
}

function formatTime(timestamp: unknown) {
  if (typeof timestamp !== 'number') return '时间未知';
  return new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'medium', hour12: false }).format(timestamp);
}

function titleize(field: string) {
  const labels: Record<string, string> = {
    account_id: '账户 ID', as_of_ms: '快照时间', cancel_opening_orders: '取消开仓单', currency: '币种',
    daily_loss: '日损', day_start_equity: '日初权益', drawdown: '回撤', equity: '权益', gross_notional: '总名义',
    long_notional: '多头名义', margin_mode: '保证金模式', mode: '风险模式', peak_equity: '峰值权益',
    read_only: '只读', short_notional: '空头名义', status: '状态', allow_increase: '允许加仓', maintain_protection: '保护单维持',
  };
  return labels[field] ?? field.replaceAll('_', ' ');
}

onMounted(() => void refresh());
</script>

<template>
  <div class="resource-page">
    <header class="resource-header">
      <div>
        <p class="resource-kicker">QUANT / AUDIT VIEW <span>·</span> {{ key.toUpperCase() }}</p>
        <h1>{{ title }}</h1>
        <p>{{ subtitle }}</p>
      </div>
      <button class="refresh-button" :disabled="loading" @click="refresh"><IconifyIcon icon="lucide:refresh-cw" :class="{ spin: loading }" />刷新</button>
    </header>

    <section class="provenance-bar">
      <span class="provenance-dot" :class="{ synthetic: source === 'synthetic' }" />
      <strong>{{ sourceLabel }}</strong>
      <span>只读 {{ data && 'read_only' in data && data.read_only === false ? '否' : '是 / 未知' }}</span>
      <span>快照 {{ formatTime(asOf) }}</span>
    </section>

    <div v-if="loading" class="state-card"><IconifyIcon icon="lucide:loader-circle" class="spin" /><strong>正在读取接口</strong><span>等待 {{ key }} 快照返回</span></div>
    <div v-else-if="error" class="state-card state-card--error"><IconifyIcon icon="lucide:wifi-off" /><strong>未连接到量化服务</strong><span>{{ error }}</span><button @click="refresh">重试</button></div>
    <div v-else-if="!data" class="state-card"><IconifyIcon icon="lucide:circle-help" /><strong>状态未知</strong><span>接口未返回可审计的快照</span></div>
    <template v-else>
      <section v-if="topLevelRows.length" class="summary-grid">
        <article v-for="[field, value] in topLevelRows" :key="field" class="summary-card"><span>{{ titleize(field) }}</span><strong :class="{ mono: typeof value !== 'boolean' }">{{ formatValue(value) }}</strong></article>
      </section>

      <section v-if="key === 'risk' && riskReasons.length" class="reason-card"><div><IconifyIcon icon="lucide:triangle-alert" /><strong>风险原因</strong></div><ul><li v-for="reason in riskReasons" :key="reason">{{ reason }}</li></ul></section>
      <section v-if="key === 'account' && accountPositions.length" class="audit-panel"><header><h2>当前仓位</h2><span>{{ accountPositions.length }} 个</span></header><div class="audit-table"><div class="table-head"><span>交易对</span><span>方向</span><span>数量</span><span>开仓价</span></div><div v-for="position in accountPositions" :key="`${position.symbol}-${position.side}`" class="table-row"><strong>{{ position.symbol ?? '未知' }}</strong><span :class="position.side">{{ position.side === 'long' ? '做多' : position.side === 'short' ? '做空' : '未知' }}</span><span>{{ formatValue(position.quantity) }}</span><span>{{ formatValue(position.entry_price) }}</span></div></div></section>
      <section v-else-if="key === 'account' && accountPositionsKnown" class="empty-card">当前账户接口确认没有持仓。</section>
      <section v-else-if="key === 'account'" class="empty-card empty-card--unknown">当前接口未提供仓位快照，状态未知。</section>
      <section v-if="key === 'portfolio' && portfolioTargets.length" class="audit-panel"><header><h2>目标腿</h2><span>{{ portfolioTargets.length }} 个</span></header><div class="audit-table"><div class="table-head"><span>交易对</span><span>方向</span><span>数量</span><span>名义价值</span></div><div v-for="target in portfolioTargets" :key="`${target.symbol}-${target.side}`" class="table-row"><strong>{{ target.symbol ?? '未知' }}</strong><span :class="target.side">{{ target.side === 'long' ? '做多' : target.side === 'short' ? '做空' : '未知' }}</span><span>{{ formatValue(target.quantity) }}</span><span>{{ formatValue(target.notional) }}</span></div></div></section>
      <section v-else-if="key === 'portfolio' && portfolioTargetsKnown" class="empty-card">当前接口确认没有目标腿。</section>
      <section v-else-if="key === 'portfolio'" class="empty-card empty-card--unknown">当前接口未提供目标腿，状态未知。</section>
      <section v-if="hasItemsField && recordsKnownEmpty" class="audit-panel"><header><div><h2>记录列表</h2><p>字段保持接口原样，避免前端猜测业务含义</p></div><span>{{ items.length }} 条</span></header><div v-if="!items.length" class="empty-card">接口确认暂无记录。</div><div v-else class="audit-table audit-table--records"><div class="table-head"><span>标识</span><span>方向 / 状态</span><span>时间</span><span>原始字段</span></div><div v-for="(item, index) in items" :key="String(item.id ?? item.order_id ?? item.fill_id ?? index)" class="table-row"><strong>{{ formatValue(item.symbol ?? item.id ?? item.order_id ?? item.fill_id) }}</strong><span>{{ formatValue(item.side ?? item.status ?? item.mode) }}</span><span>{{ formatValue(item.as_of_ms ?? item.created_at_ms ?? item.timestamp_ms) }}</span><code>{{ JSON.stringify(item) }}</code></div></div></section>
      <section v-else-if="['orders','fills','fees','reconciliation','strategies','runs','modes'].includes(key)" class="empty-card empty-card--unknown"><IconifyIcon icon="lucide:database-zap" /><strong>接口尚未提供记录</strong><span>当前页面保留审计入口，不生成演示数据。</span></section>
      <section v-if="key === 'universe' && items.length" class="audit-panel"><header><h2>合约池</h2><span>{{ items.length }} 个</span></header><div class="audit-table audit-table--universe"><div class="table-head"><span>交易对</span><span>价格</span><span>24h 成交额</span><span>15m / 1h 收益</span></div><div v-for="(item, index) in items" :key="String(item.symbol ?? index)" class="table-row"><strong>{{ formatValue(item.symbol) }}</strong><span>{{ formatValue(item.price) }}</span><span>{{ formatValue(item.volume_24h_usdt) }}</span><span>{{ formatValue(item.returns_by_timeframe ? `${(item.returns_by_timeframe as Record<string, unknown>)['15m'] ?? '—'} / ${(item.returns_by_timeframe as Record<string, unknown>)['1h'] ?? '—'}` : undefined) }}</span></div></div></section>
    </template>
    <footer class="resource-footer">所有金额、数量和状态均保持接口语义。前端不执行交易，也不把空值转换成 0。</footer>
  </div>
</template>

<style scoped>
.resource-page{min-height:100%;padding:26px clamp(16px,3vw,40px);color:#e7eef8;background:linear-gradient(180deg,#0a1422,#08101c);font-family:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}.resource-header{display:flex;align-items:flex-start;justify-content:space-between;gap:20px;margin-bottom:18px}.resource-kicker{margin:0 0 7px;color:#7ed8dc;font-size:10px;font-weight:650;letter-spacing:.15em}.resource-kicker span{color:#5b718d;padding:0 6px}.resource-header h1{margin:0;color:#f1f5fb;font-size:25px;font-weight:560}.resource-header p:last-child{margin:7px 0 0;color:#8295ad;font-size:11px}.refresh-button{display:flex;align-items:center;gap:7px;border:1px solid rgba(131,167,196,.2);border-radius:8px;padding:8px 12px;background:#122335;color:#a7dedd;cursor:pointer;font-size:10px}.refresh-button:disabled{cursor:progress;opacity:.6}.spin{animation:spin 1s linear infinite}.provenance-bar{display:flex;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:14px;padding:9px 12px;border:1px solid rgba(125,164,193,.14);border-radius:8px;background:rgba(12,30,46,.72);color:#8499b1;font-size:10px}.provenance-bar strong{color:#b8c8da;font-weight:550}.provenance-dot{width:7px;height:7px;border-radius:50%;background:#6dd9bd;box-shadow:0 0 8px rgba(109,217,189,.6)}.provenance-dot.synthetic{background:#edc27b;box-shadow:0 0 8px rgba(237,194,123,.55)}.state-card,.empty-card{display:flex;min-height:180px;align-items:center;justify-content:center;flex-direction:column;gap:9px;padding:20px;border:1px dashed rgba(128,163,192,.2);border-radius:11px;background:rgba(14,29,45,.65);color:#8095ad;font-size:11px;text-align:center}.state-card strong{color:#d9e5f1;font-size:13px}.state-card--error{color:#d79aa8}.state-card--error strong{color:#e2aab5}.state-card button{border:1px solid rgba(115,205,203,.28);border-radius:7px;padding:6px 11px;background:#122b38;color:#9be4dc;cursor:pointer;font-size:10px}.summary-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px;margin-bottom:13px}.summary-card{min-height:75px;padding:12px 14px;border:1px solid rgba(127,163,193,.14);border-radius:9px;background:rgba(13,27,43,.87)}.summary-card span{display:block;color:#7e94ad;font-size:10px}.summary-card strong{display:block;overflow:hidden;margin-top:10px;color:#e3edf7;font-size:18px;font-weight:550;text-overflow:ellipsis;white-space:nowrap}.summary-card strong.mono{font-variant-numeric:tabular-nums}.audit-panel,.reason-card{margin-top:13px;border:1px solid rgba(126,163,194,.15);border-radius:10px;background:rgba(13,26,42,.9);overflow:hidden}.audit-panel>header{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:13px 15px;border-bottom:1px solid rgba(126,163,194,.11)}.audit-panel h2{margin:0;color:#dce7f2;font-size:12px;font-weight:600}.audit-panel header p{margin:4px 0 0;color:#788da4;font-size:9px}.audit-panel header>span{color:#86ced2;font-size:10px}.audit-table{overflow:auto}.table-head,.table-row{display:grid;grid-template-columns:minmax(100px,1fr) 90px minmax(110px,1fr) minmax(110px,1fr);align-items:center;gap:11px;min-width:570px;padding:8px 15px}.table-head{color:#70869e;background:rgba(32,59,81,.2);font-size:9px}.table-row{min-height:34px;border-top:1px solid rgba(126,163,194,.08);color:#9cb0c4;font-size:10px}.table-row strong{color:#dce8f4;font-weight:550}.table-row span.long{color:#76d8c5}.table-row span.short{color:#dfa6d0}.table-row code{overflow:hidden;color:#8298b0;font:9px ui-monospace,SFMono-Regular,Menlo,monospace;text-overflow:ellipsis;white-space:nowrap}.audit-table--records .table-row{grid-template-columns:minmax(100px,1fr) 110px 110px minmax(220px,2fr)}.audit-table--universe .table-row{grid-template-columns:minmax(100px,1fr) minmax(90px,1fr) minmax(110px,1fr) minmax(140px,1fr)}.reason-card{padding:13px 15px;color:#e6bd7a;font-size:10px}.reason-card>div{display:flex;align-items:center;gap:7px;color:#e6c98e}.reason-card ul{margin:9px 0 0;padding-left:22px;line-height:1.7;color:#d0aa75}.empty-card{margin-top:13px;min-height:120px}.empty-card--unknown{gap:7px}.empty-card--unknown strong{color:#c8d5e3;font-size:12px}.resource-footer{padding-top:18px;color:#647b93;font-size:9px}.resource-page svg{width:17px;height:17px;color:#8bd9dc}@keyframes spin{to{transform:rotate(360deg)}}@media(max-width:650px){.resource-page{padding:18px 13px}.resource-header{align-items:flex-start;flex-direction:column}.resource-header h1{font-size:22px}.resource-header .refresh-button{align-self:flex-start}.summary-grid{grid-template-columns:1fr 1fr}.summary-card{padding:10px}.summary-card strong{font-size:15px}.provenance-bar{line-height:1.5}.table-head,.table-row{padding-left:11px;padding-right:11px}}
</style>
