import type { QuantAudit, QuantRisk } from '#/api/quant';

import { computed, ref, watchEffect } from 'vue';

function evidenceDeadline(audit?: QuantAudit) {
  const timestamp = audit?.as_of_ms;
  if (typeof timestamp !== 'number' || !Number.isFinite(timestamp)) return Number.NaN;
  const expiry = audit?.expires_at_ms;
  // 快照在 60 秒整时仍有效，止损单从到期毫秒起失效。
  const limit = timestamp + 60_001;
  if (expiry === undefined) {
    // 旧接口可显示缺失状态，不能在缺少订单期限时声称有止损覆盖。
    const hasCoverage = (status?: string) => status === 'covered' || status === 'partial';
    const protection = audit?.protection;
    if (hasCoverage(protection?.status) || protection?.items?.some((leg) => hasCoverage(leg.status))) {
      return Number.NaN;
    }
    return limit;
  }
  return typeof expiry === 'number' && Number.isSafeInteger(expiry)
    ? Math.min(expiry, limit)
    : Number.NaN;
}

export function useSnapshotClock(readAudit: () => null | QuantAudit | undefined) {
  const now = ref(Date.now());
  watchEffect((onCleanup) => {
    const audit = readAudit();
    if (audit === null) return;
    const deadline = evidenceDeadline(audit);
    let timer: ReturnType<typeof setTimeout>;
    function tick() {
      const current = Date.now();
      now.value = current;
      const remaining = deadline - current;
      timer = setTimeout(tick, remaining > 0 ? Math.min(1000, remaining) : 1000);
    }
    tick();
    onCleanup(() => clearTimeout(timer));
  });
  return now;
}

export function evidenceExpired(audit: QuantAudit, now: number) {
  const current = Math.max(now, Date.now());
  if (audit.fresh === false || typeof audit.as_of_ms !== 'number') return true;
  return !(audit.as_of_ms <= current && current < evidenceDeadline(audit));
}

export function useRiskReasons(readRisk: () => null | QuantRisk | undefined) {
  const now = useSnapshotClock(() => readRisk() ?? null);
  return computed(() => {
    const risk = readRisk();
    if (!Array.isArray(risk?.reasons)) return [];
    if (!evidenceExpired(risk, now.value)) return risk.reasons;
    return [...new Set(risk.reasons.map((reason) =>
      typeof reason === 'string' && reason.startsWith('protection_') ? 'protection_unknown' : reason,
    ))];
  });
}

export function protectionLabel(status?: string) {
  const labels: Record<string, string> = {
    covered: '止损单已覆盖',
    missing: '缺少止损单',
    not_applicable: '无持仓，无需保护',
    partial: '止损单部分覆盖',
  };
  return labels[status ?? ''] ?? '未知';
}

export function auditLabel(status?: string) {
  const labels: Record<string, string> = {
    disabled: '读取已关闭',
    empty: '双方均为空',
    matched: '一致',
    mismatch: '存在差异',
    partial: '部分核对',
    unavailable: '查询失败',
  };
  return labels[status ?? ''] ?? '未知';
}

export const checkNames: Record<string, string> = {
  balance: 'USDT 余额 · 账户与余额接口',
  ledger: '独立账本与历史流水',
  orders: '普通挂单 · 本地工作流与交易所',
  positions: '持仓 · 账户与持仓风险接口',
  workflow_positions: '单向持仓 · 本地成交与交易所',
};

export function issueLabel(code: string) {
  const labels: Record<string, string> = {
    account_history_truncated: '历史记录已达单页上限',
    account_reconciliation_mismatch: '账户核对存在差异',
    account_reconciliation_partial: '账户仅完成部分核对',
    account_reconciliation_unknown: '账户对账未知',
    account_snapshot_stale: '快照已过期，请刷新',
    algo_orders_unavailable: '算法挂单查询失败',
    available_balance_mismatch: '可用余额不同',
    balance_query_unavailable: '余额查询失败',
    demo_account_changed: '账户或授权已变更，请刷新',
    demo_account_read_failed: 'Demo 账户读取失败',
    duplicate_snapshot_key: '记录重复',
    fill_history_scope_limited: '成交记录仅覆盖本次查询的合约',
    ledger_baseline_missing: '缺少独立账本基线，无法核对全量历史',
    local_order_missing_venue: '本地挂单未在交易所查到',
    order_fill_mismatch: '成交数量不同',
    order_id_mismatch: '交易所订单编号不同',
    order_quantity_mismatch: '挂单数量不同',
    order_status_mismatch: '挂单状态不同',
    position_entry_mismatch: '开仓价不同',
    position_missing_side: '持仓仅出现在一侧',
    position_mode_mismatch: '持仓方向或模式不一致',
    position_quantity_mismatch: '持仓数量不同',
    position_risk_unavailable: '持仓风险查询失败',
    protection_missing: '缺少止损单',
    protection_partial: '止损单部分覆盖',
    protection_unknown: '止损单状态未知',
    stale_observation: '本地观测已过期',
    venue_order_unexpected: '交易所存在本地未记录的挂单',
    wallet_balance_mismatch: '钱包余额不同',
    workflow_orders_unknown: '本地挂单证据不足',
    workflow_positions_unknown: '无法从本地成交重建持仓',
    workflow_store_unavailable: '本地工作流不可用',
  };
  return labels[code] ?? code;
}
