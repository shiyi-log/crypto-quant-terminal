<script lang="ts" setup>
import { computed, onMounted, ref } from 'vue';
import { useRoute } from 'vue-router';

import { IconifyIcon } from '@vben/icons';

import { getQuantResource } from '#/api/quant';
import type {
  QuantAccount,
  QuantAudit,
  QuantCollection,
  QuantHealth,
  QuantPortfolio,
  QuantResourceKey,
  QuantRisk,
} from '#/api/quant';

import { issueLabel, useRiskReasons } from './account-audit';
import AccountAudit from './account-audit.vue';
import { demoExecutionLabel } from './demo-status';
import { marketAccessMessage } from './market-status';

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
    reconciliation: '核对普通挂单、本地成交流水与交易所快照，检查止损覆盖范围',
    strategies: '已冻结策略版本。未提供接口时保持未知',
    runs: '研究运行与验收记录。未提供接口时保持未知',
    modes: 'Demo 与纸盘状态。未提供接口时保持未知',
  };
  return descriptions[key.value] ?? '只读量化服务资源';
});

const source = computed(() => data.value && 'source' in data.value ? data.value.source : undefined);
const sourceLabel = computed(() => {
  if (source.value === 'binance_usdm_demo') return 'Binance Demo 只读';
  if (source.value === 'synthetic') return '合成数据 · 联调中';
  if (source.value === 'binance_usdm_public') return 'Binance 公共行情';
  return source.value ? `来源 ${source.value}` : '数据来源未知';
});
const asOf = computed(() => data.value && 'as_of_ms' in data.value ? data.value.as_of_ms : undefined);
const items = computed(() => {
  const value = data.value as QuantCollection | null;
  return Array.isArray(value?.items) ? value.items : [];
});
const resourceStatus = computed(() => data.value && 'status' in data.value ? String(data.value.status ?? '') : '');
const demoExecution = computed(() =>
  key.value === 'health' ? (data.value as QuantHealth | null)?.runtime?.services?.demo : undefined,
);
const audit = computed<QuantAudit | undefined>(() => {
  if (!data.value) return undefined;
  if (key.value === 'account') return (data.value as QuantAccount).reconciliation;
  if (key.value === 'reconciliation' && 'protection' in data.value) return data.value as QuantAudit;
  if (key.value === 'risk') {
    const risk = data.value as QuantRisk;
    if (risk.protection) {
      return { protection: risk.protection, as_of_ms: risk.as_of_ms, expires_at_ms: risk.expires_at_ms };
    }
  }
  return undefined;
});
const marketMessage = computed(() => {
  if (!['health', 'universe', 'signals'].includes(key.value)) return '';
  const snapshot = data.value as QuantCollection | null;
  return marketAccessMessage(snapshot?.market_data ?? snapshot?.error);
});
const recordsAvailable = computed(() => {
  if (!Array.isArray((data.value as QuantCollection | null)?.items)) return false;
  if (['orders', 'fills', 'fees'].includes(key.value)) {
    return ['ok', 'partial'].includes(resourceStatus.value);
  }
  return !['not_configured', 'unknown', 'unavailable'].includes(resourceStatus.value);
});
const topLevelRows = computed(() => {
  if (!data.value || (key.value === 'reconciliation' && audit.value)) return [];
  if (key.value === 'account' && audit.value) {
    return Object.entries(data.value).filter(([field]) =>
      ['equity', 'available_balance', 'currency', 'margin_mode', 'day_start_equity', 'peak_equity'].includes(field),
    );
  }
  return Object.entries(data.value).filter(([field, value]) => field !== 'items' && !['source', 'as_of_ms', 'expires_at_ms', 'read_only'].includes(field) && ['string', 'number', 'boolean'].includes(typeof value));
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
const riskReasons = useRiskReasons(() => (key.value === 'risk' ? data.value as QuantRisk | null : null));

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
    available_balance: '可用余额', account_id: '账户 ID', as_of_ms: '快照时间', cancel_opening_orders: '取消开仓单', currency: '币种',
    daily_loss: '日损', day_start_equity: '日初权益', drawdown: '回撤', equity: '权益', gross_notional: '总名义',
    long_notional: '多头名义', margin_mode: '保证金模式', mode: '风险模式', peak_equity: '峰值权益',
    read_only: '只读', short_notional: '空头名义', status: '状态', allow_increase: '允许加仓', maintain_protection: '要求维持保护单',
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
      <span>只读 {{ data?.read_only === true ? '是' : data?.read_only === false ? '否' : '未知' }}</span>
      <span>快照 {{ formatTime(asOf) }}</span>
    </section>

    <div v-if="loading" class="state-card"><IconifyIcon icon="lucide:loader-circle" class="spin" /><strong>正在读取接口</strong><span>等待 {{ key }} 快照返回</span></div>
    <div v-else-if="error" class="state-card state-card--error"><IconifyIcon icon="lucide:wifi-off" /><strong>未连接到量化服务</strong><span>{{ error }}</span><button @click="refresh">重试</button></div>
    <div v-else-if="!data" class="state-card"><IconifyIcon icon="lucide:circle-help" /><strong>状态未知</strong><span>接口未返回可审计的快照</span></div>
    <template v-else>
      <section v-if="marketMessage" class="reason-card" role="status">
        <div><IconifyIcon icon="lucide:triangle-alert" /><strong>{{ marketMessage }}</strong></div>
      </section>
      <section v-if="topLevelRows.length" class="summary-grid">
        <article v-if="demoExecution" class="summary-card">
          <span>Demo 执行</span><strong>{{ demoExecutionLabel(demoExecution) }}</strong>
        </article>
        <article v-for="[field, value] in topLevelRows" :key="field" class="summary-card"><span>{{ titleize(field) }}</span><strong :class="{ mono: typeof value !== 'boolean' }">{{ formatValue(value) }}</strong></article>
      </section>

      <AccountAudit v-if="audit" :audit="audit" :detailed="key === 'reconciliation'" />
      <section v-if="key === 'risk' && riskReasons.length" class="reason-card"><div><IconifyIcon icon="lucide:triangle-alert" /><strong>风险原因</strong></div><ul><li v-for="reason in riskReasons" :key="reason">{{ issueLabel(reason) }}</li></ul></section>
      <section v-if="key === 'account' && accountPositions.length" class="audit-panel"><header><h2>当前仓位</h2><span>{{ accountPositions.length }} 个</span></header><div class="audit-table"><div class="table-head"><span>交易对</span><span>方向</span><span>数量</span><span>开仓价</span></div><div v-for="position in accountPositions" :key="`${position.symbol}-${position.side}`" class="table-row"><strong>{{ position.symbol ?? '未知' }}</strong><span :class="position.side">{{ position.side === 'long' ? '做多' : position.side === 'short' ? '做空' : '未知' }}</span><span>{{ formatValue(position.quantity) }}</span><span>{{ formatValue(position.entry_price) }}</span></div></div></section>
      <section v-else-if="key === 'account' && accountPositionsKnown" class="empty-card">当前账户接口确认没有持仓。</section>
      <section v-else-if="key === 'account'" class="empty-card empty-card--unknown">当前接口未提供仓位快照，状态未知。</section>
      <section v-if="key === 'portfolio' && portfolioTargets.length" class="audit-panel"><header><h2>目标腿</h2><span>{{ portfolioTargets.length }} 个</span></header><div class="audit-table"><div class="table-head"><span>交易对</span><span>方向</span><span>数量</span><span>名义价值</span></div><div v-for="target in portfolioTargets" :key="`${target.symbol}-${target.side}`" class="table-row"><strong>{{ target.symbol ?? '未知' }}</strong><span :class="target.side">{{ target.side === 'long' ? '做多' : target.side === 'short' ? '做空' : '未知' }}</span><span>{{ formatValue(target.quantity) }}</span><span>{{ formatValue(target.notional) }}</span></div></div></section>
      <section v-else-if="key === 'portfolio' && portfolioTargetsKnown" class="empty-card">当前接口确认没有目标腿。</section>
      <section v-else-if="key === 'portfolio'" class="empty-card empty-card--unknown">当前接口未提供目标腿，状态未知。</section>
      <section v-if="!audit && recordsAvailable" class="audit-panel"><header><div><h2>记录列表</h2><p>字段保持接口原样，避免前端猜测业务含义</p></div><span>{{ items.length }} 条</span></header><div v-if="!items.length" class="empty-card">接口确认暂无记录。</div><div v-else class="audit-table audit-table--records"><div class="table-head"><span>标识</span><span>方向 / 状态</span><span>时间</span><span>原始字段</span></div><div v-for="(item, index) in items" :key="String(item.id ?? item.order_id ?? item.fill_id ?? index)" class="table-row"><strong>{{ formatValue(item.symbol ?? item.id ?? item.order_id ?? item.fill_id) }}</strong><span>{{ formatValue(item.side ?? item.status ?? item.mode) }}</span><span>{{ formatValue(item.as_of_ms ?? item.created_at_ms ?? item.timestamp_ms) }}</span><code>{{ JSON.stringify(item) }}</code></div></div></section>
      <section v-else-if="!audit && ['orders','fills','fees','reconciliation','strategies','runs','modes'].includes(key)" class="empty-card empty-card--unknown"><IconifyIcon icon="lucide:database-zap" /><strong>接口尚未提供记录</strong><span>当前页面保留审计入口，不生成演示数据。</span></section>
      <section v-if="key === 'universe' && items.length" class="audit-panel"><header><h2>合约池</h2><span>{{ items.length }} 个</span></header><div class="audit-table audit-table--universe"><div class="table-head"><span>交易对</span><span>价格</span><span>24h 成交额</span><span>15m / 1h 收益</span></div><div v-for="(item, index) in items" :key="String(item.symbol ?? index)" class="table-row"><strong>{{ formatValue(item.symbol) }}</strong><span>{{ formatValue(item.price) }}</span><span>{{ formatValue(item.volume_24h_usdt) }}</span><span>{{ formatValue(item.returns_by_timeframe ? `${(item.returns_by_timeframe as Record<string, unknown>)['15m'] ?? '—'} / ${(item.returns_by_timeframe as Record<string, unknown>)['1h'] ?? '—'}` : undefined) }}</span></div></div></section>
    </template>
    <footer class="resource-footer">所有金额、数量和状态均保持接口语义。前端不执行交易，也不把空值转换成 0。</footer>
  </div>
</template>

<style scoped>
.resource-page{min-height:100%;padding:26px clamp(16px,3vw,40px);color:var(--qt-ink);background:var(--qt-canvas);font-family:Inter,-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
.resource-header{display:flex;align-items:flex-start;justify-content:space-between;gap:20px;margin-bottom:18px}
.resource-kicker{margin:0 0 7px;color:var(--qt-accent);font-size:11px;font-weight:650;letter-spacing:.15em}
.resource-kicker span{color:var(--qt-muted);padding:0 6px}
.resource-header h1{margin:0;color:var(--qt-ink);font-size:25px;font-weight:560}
.resource-header p:last-child{margin:7px 0 0;color:var(--qt-muted);font-size:11px}
.refresh-button{display:flex;align-items:center;gap:7px;border:1px solid var(--qt-control-line);border-radius:8px;padding:8px 12px;background:var(--qt-panel);color:var(--qt-accent);cursor:pointer;font-size:11px}
.refresh-button:disabled{cursor:progress;color:var(--qt-muted);background:var(--qt-raised);border-color:var(--qt-line)}
.refresh-button:enabled:hover,.state-card button:hover{background:var(--qt-accent-soft);border-color:var(--qt-accent)}
.resource-page button:focus-visible{outline:2px solid var(--qt-accent);outline-offset:3px}
.spin{animation:spin 1s linear infinite}
.provenance-bar{display:flex;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:14px;padding:9px 12px;border:1px solid var(--qt-line);border-radius:8px;background:var(--qt-panel);color:var(--qt-muted);font-size:11px}
.provenance-bar strong{color:var(--qt-body);font-weight:550}
.provenance-dot{width:7px;height:7px;border-radius:50%;color:var(--qt-success);background:currentColor;box-shadow:0 0 8px color-mix(in srgb,currentColor 45%,transparent)}
.provenance-dot.synthetic{color:var(--qt-warning)}
.state-card,.empty-card{display:flex;min-height:180px;align-items:center;justify-content:center;flex-direction:column;gap:9px;padding:20px;border:1px dashed var(--qt-control-line);border-radius:11px;background:var(--qt-panel);color:var(--qt-muted);font-size:11px;text-align:center}
.state-card strong{color:var(--qt-ink);font-size:13px}
.state-card--error{color:var(--qt-danger);border-color:color-mix(in srgb,var(--qt-danger) 50%,var(--qt-line))}
.state-card--error strong{color:inherit}
.state-card button{border:1px solid var(--qt-control-line);border-radius:7px;padding:6px 11px;background:var(--qt-panel);color:var(--qt-accent);cursor:pointer;font-size:11px}
.summary-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:10px;margin-bottom:13px}
.summary-card{min-height:75px;padding:12px 14px;border:1px solid var(--qt-line);border-radius:9px;background:var(--qt-panel)}
.summary-card,.audit-panel{box-shadow:var(--qt-shadow)}
.summary-card span{display:block;color:var(--qt-muted);font-size:11px}
.summary-card strong{display:block;overflow:hidden;margin-top:10px;color:var(--qt-ink);font-size:18px;font-weight:550;text-overflow:ellipsis;white-space:nowrap}
.summary-card strong.mono{font-variant-numeric:tabular-nums}
.audit-panel,.reason-card{margin-top:13px;border:1px solid var(--qt-line);border-radius:10px;background:var(--qt-panel);overflow:hidden}
.audit-panel>header{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:13px 15px;border-bottom:1px solid var(--qt-line)}
.audit-panel h2{margin:0;color:var(--qt-ink);font-size:12px;font-weight:600}
.audit-panel header p{margin:4px 0 0;color:var(--qt-muted);font-size:11px}
.audit-panel header>span{color:var(--qt-accent);font-size:11px}
.audit-table{overflow:auto}
.table-head,.table-row{display:grid;grid-template-columns:minmax(100px,1fr) 90px minmax(110px,1fr) minmax(110px,1fr);align-items:center;gap:11px;min-width:570px;padding:8px 15px}
.table-head{color:var(--qt-body);background:var(--qt-raised);font-size:11px}
.table-row{min-height:34px;border-top:1px solid var(--qt-line);color:var(--qt-body);font-size:11px}
.table-row:hover{background:var(--qt-accent-soft)}
.table-row strong{color:var(--qt-ink);font-weight:550}
.table-row span.long{color:var(--qt-long)}
.table-row span.short{color:var(--qt-short)}
.table-row code{overflow:hidden;color:var(--qt-muted);font:11px ui-monospace,SFMono-Regular,Menlo,monospace;text-overflow:ellipsis;white-space:nowrap}
.audit-table--records .table-row{grid-template-columns:minmax(100px,1fr) 110px 110px minmax(220px,2fr)}
.audit-table--universe .table-row{grid-template-columns:minmax(100px,1fr) minmax(90px,1fr) minmax(110px,1fr) minmax(140px,1fr)}
.reason-card{padding:13px 15px;color:var(--qt-warning);background:var(--qt-warning-soft);border-color:color-mix(in srgb,var(--qt-warning) 35%,var(--qt-line));font-size:11px}
.reason-card>div{display:flex;align-items:center;gap:7px}
.reason-card ul{margin:9px 0 0;padding-left:22px;line-height:1.7}
.empty-card{margin-top:13px;min-height:120px}
.empty-card--unknown{gap:7px;background:var(--qt-raised)}
.empty-card--unknown strong{color:var(--qt-ink);font-size:12px}
.resource-footer{padding-top:18px;color:var(--qt-muted);font-size:11px}
.resource-page svg{width:17px;height:17px}
.state-card:not(.state-card--error) svg,.empty-card svg{color:var(--qt-accent)}
@keyframes spin{to{transform:rotate(360deg)}}
@media(max-width:650px){
.resource-page{padding:18px 13px}
.resource-header{align-items:flex-start;flex-direction:column}
.resource-header h1{font-size:22px}
.resource-header .refresh-button{align-self:flex-start}
.summary-grid{grid-template-columns:1fr 1fr}
.summary-card{padding:10px}
.summary-card strong{font-size:15px}
.provenance-bar{line-height:1.5}
.table-head,.table-row{padding-left:11px;padding-right:11px}
}
</style>
