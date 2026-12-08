import { createApp } from 'vue';
import { createRouter, createWebHashHistory } from 'vue-router';

import App from './app.vue';
import LoginView from './session/LoginView.vue';
import { createSession } from './session/session';

import 'ant-design-vue/dist/reset.css';
import './shell.css';

let storage: Storage | undefined;
try {
  storage = window.sessionStorage;
} catch {
  // 无法访问浏览器会话存储时，仍允许在当前页面登录。
}
const session = createSession(storage);
const router = createRouter({
  // run.py 的静态服务只托管产物，不依赖服务端的路由重写。
  history: createWebHashHistory(import.meta.env.VITE_BASE),
  routes: [
    { path: '/', redirect: { name: 'market' } },
    { path: '/login', name: 'login', component: LoginView },
    {
      path: '/market',
      name: 'market',
      component: () => import('./market/MarketWorkspace.vue'),
    },
    // 旧版量化页面保存在 Git 历史；原书签直接进入可用的行情页。
    { path: '/:pathMatch(.*)*', redirect: () => ({ name: 'market', query: {} }) },
  ],
});
router.beforeEach((to) => {
  if (to.name === 'market' && session.state.value.status === 'anonymous') {
    return { name: 'login', replace: true };
  }
  if (to.name === 'login' && session.state.value.status === 'active') {
    return { name: 'market', replace: true };
  }
});

createApp(App, { session }).use(router).mount('#app');
void session.restore();
