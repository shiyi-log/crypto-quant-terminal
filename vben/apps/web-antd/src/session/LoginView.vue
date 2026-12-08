<script setup lang="ts">
import { Button } from 'ant-design-vue';
import { ref, watch } from 'vue';

import TerminalMark from '../components/TerminalMark.vue';

const props = defineProps<{ busy: boolean; message?: string }>();
const emit = defineEmits<{ login: [username: string, password: string] }>();
const username = ref('');
const password = ref('');
const passwordInput = ref<HTMLInputElement>();

watch(() => props.busy, (busy, wasBusy) => {
  if (wasBusy && !busy && props.message) passwordInput.value?.focus();
}, { flush: 'post' });

function submit() {
  if (props.busy || !username.value.trim() || !password.value) return;
  emit('login', username.value, password.value);
  password.value = '';
}
</script>

<template>
  <main class="terminal-login" aria-labelledby="login-heading">
    <div class="terminal-login-frame">
      <div class="terminal-login-identity">
        <div class="terminal-brand terminal-brand-large"><TerminalMark /><span>量化终端</span></div>
        <div class="terminal-login-monogram" aria-hidden="true"><TerminalMark /></div>
        <p>行情工作台</p>
      </div>
      <div class="terminal-login-panel">
        <div class="terminal-login-intro">
          <h1 id="login-heading">登录工作台</h1>
          <p>使用项目账户查看市场数据。</p>
        </div>
        <form class="terminal-login-form" :aria-busy="busy" @submit.prevent="submit">
          <div class="terminal-login-field">
            <label for="terminal-username">用户名</label>
            <input
              id="terminal-username"
              v-model="username"
              type="text"
              name="username"
              autocomplete="username"
              autocapitalize="none"
              spellcheck="false"
              required
              :disabled="busy"
            />
          </div>
          <div class="terminal-login-field">
            <label for="terminal-password">密码</label>
            <input
              id="terminal-password"
              ref="passwordInput"
              v-model="password"
              type="password"
              name="password"
              autocomplete="current-password"
              required
              :disabled="busy"
            />
          </div>
          <p v-if="message" class="terminal-login-feedback" role="alert">{{ message }}</p>
          <Button type="primary" html-type="submit" :loading="busy" :disabled="busy">
            {{ busy ? '正在登录…' : '登录' }}
          </Button>
        </form>
      </div>
    </div>
  </main>
</template>
