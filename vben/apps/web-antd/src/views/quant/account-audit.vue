<script setup lang="ts">
import type { QuantAudit } from '#/api/quant';

import { computed } from 'vue';

import {
  auditLabel,
  checkNames,
  evidenceExpired,
  issueLabel,
  protectionLabel,
  useSnapshotClock,
} from './account-audit';

const props = defineProps<{ audit: QuantAudit; detailed?: boolean }>();
const now = useSnapshotClock(() => props.audit);
const expired = computed(() => evidenceExpired(props.audit, now.value));
const protection = computed(() => props.audit.protection);
</script>

<template>
  <section class="account-audit" aria-label="账户只读核对">
    <header>
      <h2>账户只读核对</h2>
      <span>仅查询，不会创建或撤销保护单</span>
    </header>
    <p v-if="expired" class="warning" role="status">
      {{ audit.as_of_ms ? '快照已过期，请刷新' : '账户快照不可用' }} · 保护单状态未知
    </p>
    <template v-else>
      <div class="summary">
        <strong v-if="audit.status" :class="{ warning: audit.status === 'mismatch' }">
          {{ auditLabel(audit.status) }}
        </strong>
        <strong :class="{ warning: !['covered', 'not_applicable'].includes(protection?.status ?? '') }">
          {{ protectionLabel(protection?.status) }}
        </strong>
        <span>普通挂单 {{ protection?.regular_count ?? '未知' }} · 算法挂单 {{ protection?.algo_count ?? '未知' }}</span>
      </div>
      <div v-for="leg in protection?.items" :key="leg.symbol + leg.side" class="check">
        <span>{{ leg.symbol }} · {{ leg.side === 'long' ? '多仓' : '空仓' }}</span>
        <span>止损覆盖 {{ leg.covered_quantity ?? '—' }} / {{ leg.required_quantity ?? '—' }}</span>
        <strong>{{ protectionLabel(leg.status) }}</strong>
      </div>
      <template v-if="detailed">
        <div v-for="row in audit.items" :key="row.id" class="check">
          <span>{{ checkNames[row.id] ?? row.id }}</span>
          <span>{{ row.left_count ?? '—' }} / {{ row.right_count ?? '—' }} 条</span>
          <strong :class="{ warning: ['mismatch', 'unknown'].includes(row.status) }">
            {{ auditLabel(row.status) }}
          </strong>
        </div>
        <p>两侧条数按核对项中的顺序排列。止损覆盖仅统计有效的平仓止损市价单，不能保证成交。</p>
      </template>
    </template>
    <ul v-if="audit.issues?.length">
      <li v-for="issue in audit.issues" :key="issue">{{ issueLabel(issue) }}</li>
    </ul>
  </section>
</template>

<style scoped>
.account-audit {
  padding: 16px;
  margin-block: 14px;
  color: var(--qt-body);
  font-size: 12px;
  border: 1px solid var(--qt-line);
  border-radius: 10px;
  background: var(--qt-panel);
}
header, .summary, .check {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 8px 18px;
}
h2 { margin: 0; color: var(--qt-ink); font-size: 14px; }
header span, p, ul { color: var(--qt-muted); }
.summary { justify-content: flex-start; margin-block: 14px; }
.check { border-top: 1px solid var(--qt-line); padding-block: 10px; }
.check span:first-child { flex: 1 1 200px; }
.check strong { min-width: 90px; text-align: right; }
ul { padding-left: 18px; margin-bottom: 0; list-style: disc; line-height: 1.8; }
.warning { color: var(--qt-warning); }
</style>
