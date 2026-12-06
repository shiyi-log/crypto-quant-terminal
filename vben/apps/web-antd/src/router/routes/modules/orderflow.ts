import type { RouteRecordRaw } from 'vue-router';

const routes: RouteRecordRaw[] = [
  {
    component: () => import('#/views/orderflow/OrderflowStats.vue'),
    meta: { icon: 'lucide:chart-no-axes-column', title: '订单流统计' },
    name: 'OrderflowStats',
    path: '/market/orderflow-stats',
  },
];

export default routes;
