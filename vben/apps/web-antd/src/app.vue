<script setup lang="ts">
import type { createSession } from './session/session';

import { LogOut } from '@vben-core/icons';

import { Button, ConfigProvider, theme } from 'ant-design-vue';
import { computed, onBeforeUnmount, ref, watch } from 'vue';
import { RouterLink, RouterView, useRoute, useRouter } from 'vue-router';

import TerminalMark from './components/TerminalMark.vue';

const props = defineProps<{ session: ReturnType<typeof createSession> }>();
const state = props.session.state;
const router = useRouter();
const route = useRoute();
const appearance = window.matchMedia('(prefers-color-scheme: dark)');
const dark = ref(appearance.matches);
function updateAppearance(event: MediaQueryListEvent) {
  dark.value = event.matches;
}
appearance.addEventListener('change', updateAppearance);
onBeforeUnmount(() => appearance.removeEventListener('change', updateAppearance));

const antdTheme = computed(() => ({
  algorithm: dark.value ? theme.darkAlgorithm : theme.defaultAlgorithm,
  token: { borderRadius: 9, colorPrimary: dark.value ? '#7da4ff' : '#285cd6', controlHeight: 44 },
}));

watch([() => state.value.status, () => route.name], ([status, current]) => {
  if (!current) return;
  if (status === 'active' && current !== 'market') void router.replace({ name: 'market' });
  if (status === 'anonymous' && current !== 'login') void router.replace({ name: 'login' });
});

function focusWorkspace(event: MouseEvent) {
  const main = document.querySelector<HTMLElement>('#workspace-main');
  if (!main) return;
  event.preventDefault();
  main.focus();
}
</script>

<template>
  <ConfigProvider :theme="antdTheme">
    <div v-if="state.status === 'active' && route.name === 'market'" class="terminal-shell">
      <a class="terminal-skip" href="#workspace-main" @click="focusWorkspace">跳到行情内容</a>
      <aside class="terminal-rail">
        <div class="terminal-brand">
          <TerminalMark />
          <span>量化终端</span>
        </div>
        <nav aria-label="工作区" class="terminal-nav">
          <RouterLink to="/market" class="terminal-nav-item">
            <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.65" stroke-linecap="round" stroke-linejoin="round" width="20" height="20">
              <path d="M3.5 18.5h17m-14-4 4-4 3 2 4-5M17.5 7.5v3m0-3h-3" />
            </svg>
            行情工作台
          </RouterLink>
        </nav>
        <p class="terminal-rail-caption">市场数据 · 只读</p>
      </aside>
      <header class="terminal-toolbar">
        <span class="terminal-toolbar-label">市场观察</span>
        <div class="terminal-account">
          <span class="terminal-account-name">{{ state.username }}</span>
          <Button class="terminal-quiet-button" @click="props.session.signOut()">
            <template #icon><LogOut :size="16" aria-hidden="true" /></template>
            退出登录
          </Button>
        </div>
      </header>
      <main id="workspace-main" class="terminal-main" tabindex="-1">
        <RouterView v-slot="{ Component }">
          <component :is="Component" :token="state.token" @expired="props.session.expire()" />
        </RouterView>
      </main>
    </div>

    <RouterView
      v-else-if="route.name === 'login' && (state.status === 'anonymous' || state.status === 'signing-in')"
      :busy="state.status === 'signing-in'"
      :message="state.status === 'anonymous' ? state.message : undefined"
      @login="props.session.signIn"
    />

    <main v-else class="terminal-session" aria-labelledby="session-heading">
      <section class="terminal-session-body">
        <TerminalMark />
        <template v-if="state.status === 'unavailable'">
          <h1 id="session-heading">暂时无法验证会话</h1>
          <p role="alert">请检查认证服务是否运行，再试一次。</p>
          <div class="terminal-session-actions">
            <Button type="primary" @click="props.session.restore()">重试验证</Button>
            <Button @click="props.session.signOut()">退出登录</Button>
          </div>
        </template>
        <template v-else>
          <h1 id="session-heading">量化终端</h1>
          <p role="status">{{ state.status === 'checking' ? '正在验证会话…' : '正在打开工作台…' }}</p>
        </template>
      </section>
    </main>
  </ConfigProvider>
</template>
