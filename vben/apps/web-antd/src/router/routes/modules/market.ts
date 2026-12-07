import type { RouteRecordRaw } from 'vue-router';

const routes: RouteRecordRaw[] = [
  {
    component: () => import('#/views/market/LiveMarket.vue'),
    meta: {
      icon: 'lucide:chart-candlestick',
      title: '实时行情',
    },
    name: 'LiveMarket',
    path: '/market/live',
  },
];

export default routes;
