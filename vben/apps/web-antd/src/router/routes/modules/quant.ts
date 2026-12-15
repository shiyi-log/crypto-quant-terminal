import type { RouteRecordRaw } from 'vue-router';

const routes: RouteRecordRaw[] = [
  {
    meta: {
      icon: 'lucide:orbit',
      ignoreAccess: true,
      order: -100,
      title: '量化终端',
    },
    name: 'QuantTerminal',
    path: '/quant',
    redirect: '/quant/overview',
    children: [
      {
        name: 'QuantOverview',
        path: 'overview',
        component: () => import('#/views/quant/overview.vue'),
        meta: { affixTab: true, icon: 'lucide:scan-line', ignoreAccess: true, title: '数据总览' },
      },
      {
        name: 'QuantAccount',
        path: 'account',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:wallet-cards', ignoreAccess: true, title: '账户与保证金', resource: 'account' },
      },
      {
        name: 'QuantUniverse',
        path: 'universe',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:scan-search', ignoreAccess: true, title: '交易池', resource: 'universe' },
      },
      {
        name: 'QuantSignals',
        path: 'signals',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:radar', ignoreAccess: true, title: '信号排名', resource: 'signals' },
      },
      {
        name: 'QuantPortfolio',
        path: 'portfolio',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:layers-3', ignoreAccess: true, title: '目标组合', resource: 'portfolio' },
      },
      {
        name: 'QuantPositions',
        path: 'positions',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:briefcase-business', ignoreAccess: true, title: '当前持仓', resource: 'account' },
      },
      {
        name: 'QuantOrders',
        path: 'orders',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:receipt-text', ignoreAccess: true, title: '订单', resource: 'orders' },
      },
      {
        name: 'QuantFills',
        path: 'fills',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:circle-check-big', ignoreAccess: true, title: '成交', resource: 'fills' },
      },
      {
        name: 'QuantFees',
        path: 'fees',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:coins', ignoreAccess: true, title: '费用与资金费', resource: 'fees' },
      },
      {
        name: 'QuantRisk',
        path: 'risk',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:shield-alert', ignoreAccess: true, title: '风险与停机', resource: 'risk' },
      },
      {
        name: 'QuantReconciliation',
        path: 'reconciliation',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:clipboard-check', ignoreAccess: true, title: '账实对账', resource: 'reconciliation' },
      },
      {
        name: 'QuantStrategies',
        path: 'strategies',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:git-branch', ignoreAccess: true, title: '策略版本', resource: 'strategies' },
      },
      {
        name: 'QuantRuns',
        path: 'runs',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:flask-conical', ignoreAccess: true, title: '研究运行', resource: 'runs' },
      },
      {
        name: 'QuantModes',
        path: 'modes',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:toggle-right', ignoreAccess: true, title: 'Demo 与纸盘', resource: 'modes' },
      },
      {
        name: 'QuantSettings',
        path: 'settings',
        component: () => import('#/views/quant/settings.vue'),
        meta: { icon: 'lucide:settings-2', ignoreAccess: true, title: 'Demo 账户设置' },
      },
      {
        name: 'QuantHealth',
        path: 'health',
        component: () => import('#/views/quant/resource.vue'),
        meta: { icon: 'lucide:activity', ignoreAccess: true, title: '系统健康', resource: 'health' },
      },
    ],
  },
];

export default routes;
