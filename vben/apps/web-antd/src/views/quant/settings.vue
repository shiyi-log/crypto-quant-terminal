<script lang="ts" setup>
import { onMounted, reactive, ref } from 'vue';

import { IconifyIcon } from '@vben/icons';

import {
  getQuantDemoSettings,
  saveQuantDemoSettings,
  testQuantDemoConnection,
  type QuantDemoSettings,
} from '#/api/quant';

const loading = ref(true);
const saving = ref(false);
const testing = ref(false);
const error = ref('');
const notice = ref('');
const settings = ref<QuantDemoSettings | null>(null);
const form = reactive({
  account_read_enabled: false,
  api_key: '',
  api_secret: '',
  enabled: true,
});

async function loadSettings() {
  loading.value = true;
  error.value = '';
  try {
    settings.value = await getQuantDemoSettings();
    form.enabled = settings.value.configured
      ? settings.value.enabled === true
      : true;
    form.account_read_enabled = settings.value.account_read_enabled === true;
  } catch (requestError) {
    settings.value = null;
    error.value =
      requestError instanceof Error ? requestError.message : '设置接口暂不可用';
  } finally {
    loading.value = false;
  }
}

function payload() {
  return {
    account_read_enabled: form.account_read_enabled,
    api_key: form.api_key.trim(),
    api_secret: form.api_secret,
    enabled: form.enabled,
    order_submission_enabled: false as const,
  };
}

function validateCredentials() {
  const hasKey = Boolean(form.api_key.trim());
  const hasSecret = Boolean(form.api_secret);
  if (hasKey !== hasSecret) {
    notice.value = '';
    error.value = 'API Key 和 API Secret 需要同时填写';
    return false;
  }
  if (!hasKey && !settings.value?.configured) {
    notice.value = '';
    error.value = '首次配置需要填写 Demo API Key 和 Secret';
    return false;
  }
  return true;
}

async function testConnection() {
  if (!validateCredentials()) return;
  testing.value = true;
  error.value = '';
  notice.value = '';
  try {
    const result = await testQuantDemoConnection(payload());
    if (result.connected && result.account_readable) {
      notice.value = 'Demo 账户连接成功，账户读取权限已验证';
    } else {
      error.value = result.reason || 'Demo 账户连接未通过';
    }
  } catch (requestError) {
    error.value =
      requestError instanceof Error
        ? requestError.message
        : 'Demo 账户连接失败';
  } finally {
    testing.value = false;
  }
}

async function saveSettings() {
  if (!validateCredentials()) return;
  saving.value = true;
  error.value = '';
  notice.value = '';
  try {
    settings.value = await saveQuantDemoSettings(payload());
    form.api_secret = '';
    form.api_key = '';
    notice.value = '设置已保存。Secret 不会在页面中回显';
  } catch (requestError) {
    error.value =
      requestError instanceof Error ? requestError.message : '设置保存失败';
  } finally {
    saving.value = false;
  }
}

onMounted(() => void loadSettings());
</script>

<template>
  <div class="settings-page">
    <header class="settings-header">
      <div>
        <p class="settings-kicker">QUANT / CONNECTION SETTINGS</p>
        <h1>Demo 账户设置</h1>
        <p>
          配置 Binance USDⓈ-M Demo
          的只读账户连接，用于读取权益、仓位和订单状态。
        </p>
      </div>
      <IconifyIcon icon="lucide:key-round" class="header-icon" />
    </header>

    <div v-if="loading" class="state-card">
      <IconifyIcon icon="lucide:loader-circle" class="spin" /><strong
        >正在读取非敏感配置</strong
      >
    </div>
    <template v-else>
      <section class="notice-card notice-card--warning">
        <IconifyIcon icon="lucide:shield-check" />
        <div>
          <strong>安全边界</strong>
          <p>
            Secret 只发送到本机量化服务，保存到系统
            Keychain，不写入浏览器存储，不在接口响应中回显。订单提交权限固定关闭。
          </p>
        </div>
      </section>

      <section class="form-card">
        <div class="card-heading">
          <div>
            <h2>Binance Demo</h2>
            <p>API Key 创建于 Binance Demo 环境，不能使用主网密钥。</p>
          </div>
          <span class="status-pill" :class="{ active: settings?.configured }">{{
            settings?.configured ? '已配置' : '未配置'
          }}</span>
        </div>
        <label class="field"
          ><span>API Key</span
          ><input
            v-model="form.api_key"
            autocomplete="off"
            placeholder="输入 Demo API Key"
        /></label>
        <div v-if="settings?.configured" class="masked-row">
          <span>当前 API Key</span><code>{{ settings.api_key_masked }}</code
          ><small>已脱敏，重新保存时留空即可保留</small>
        </div>
        <label class="field"
          ><span>API Secret</span
          ><input
            v-model="form.api_secret"
            autocomplete="new-password"
            type="password"
            placeholder="首次配置填写，已配置时留空保留"
        /></label>
        <label class="switch-row"
          ><span
            ><strong>启用 Demo 账户读取</strong
            ><small>允许服务读取余额、持仓、未完成订单和成交历史</small></span
          ><input v-model="form.account_read_enabled" type="checkbox" /><i
            aria-hidden="true"
        /></label>
        <label class="switch-row switch-row--disabled"
          ><span
            ><strong>Demo 自动下单</strong
            ><small>执行恢复和账实对账完成前固定关闭</small></span
          ><input type="checkbox" disabled /><i aria-hidden="true"
        /></label>
        <p v-if="error" class="inline-message inline-message--error">
          <IconifyIcon icon="lucide:circle-alert" />{{ error }}
        </p>
        <p v-if="notice" class="inline-message inline-message--success">
          <IconifyIcon icon="lucide:circle-check" />{{ notice }}
        </p>
        <div class="actions">
          <button
            class="button button--secondary"
            :disabled="testing || saving"
            @click="testConnection"
          >
            <IconifyIcon icon="lucide:plug-zap" />{{
              testing ? '验证中…' : '验证连接'
            }}</button
          ><button
            class="button button--primary"
            :disabled="saving || testing"
            @click="saveSettings"
          >
            <IconifyIcon icon="lucide:save" />{{
              saving ? '保存中…' : '保存设置'
            }}
          </button>
        </div>
      </section>

      <section class="steps-card">
        <h2>启用前检查</h2>
        <ol>
          <li>在 Binance Demo 创建 API Key，只授予读取权限。</li>
          <li>验证账户读取成功后，检查“账户与保证金”和“账实对账”页面。</li>
          <li>
            执行恢复、保护单和对账全部通过后，才会由后端单独评估 Demo 下单权限。
          </li>
        </ol>
      </section>
    </template>
  </div>
</template>

<style scoped>
.settings-page {
  min-height: 100%;
  padding: 28px clamp(16px, 3vw, 42px);
  color: #e7eef8;
  background: #08111f;
  font-family:
    Inter,
    -apple-system,
    BlinkMacSystemFont,
    'Segoe UI',
    'PingFang SC',
    'Microsoft YaHei',
    sans-serif;
}
.settings-header {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 20px;
  margin-bottom: 18px;
}
.settings-kicker {
  margin: 0 0 8px;
  color: #7ed8dc;
  font-size: 10px;
  font-weight: 650;
  letter-spacing: 0.15em;
}
.settings-header h1 {
  margin: 0;
  color: #f1f5fb;
  font-size: 25px;
  font-weight: 560;
}
.settings-header p:last-child {
  margin: 7px 0 0;
  color: #8295ad;
  font-size: 11px;
}
.header-icon {
  width: 28px;
  height: 28px;
  color: #7ed8dc;
}
.notice-card,
.form-card,
.steps-card {
  border: 1px solid rgba(126, 163, 194, 0.15);
  border-radius: 11px;
  background: rgba(13, 27, 43, 0.9);
}
.notice-card {
  display: flex;
  gap: 11px;
  padding: 13px 15px;
  color: #e4c88e;
}
.notice-card svg {
  flex: none;
  margin-top: 1px;
  color: #e6c27b;
}
.notice-card strong {
  font-size: 11px;
}
.notice-card p {
  margin: 5px 0 0;
  color: #a99470;
  font-size: 10px;
  line-height: 1.6;
}
.form-card {
  max-width: 720px;
  margin-top: 14px;
  padding: 18px;
}
.card-heading {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 18px;
}
.card-heading h2,
.steps-card h2 {
  margin: 0;
  color: #dce7f2;
  font-size: 14px;
  font-weight: 600;
}
.card-heading p {
  margin: 5px 0 0;
  color: #788da4;
  font-size: 10px;
}
.status-pill {
  padding: 4px 8px;
  border: 1px solid rgba(221, 173, 112, 0.25);
  border-radius: 20px;
  color: #d5ae76;
  font-size: 9px;
}
.status-pill.active {
  border-color: rgba(110, 214, 186, 0.25);
  color: #7dd8be;
}
.masked-row {
  display: flex;
  align-items: center;
  gap: 9px;
  margin-top: -7px;
  color: #71869d;
  font-size: 10px;
}
.masked-row code {
  padding: 3px 7px;
  border-radius: 5px;
  background: #0a1928;
  color: #b9f0e6;
  font:
    10px ui-monospace,
    SFMono-Regular,
    Menlo,
    monospace;
}
.masked-row small {
  color: #687d94;
  font-size: 9px;
}
.field {
  display: flex;
  flex-direction: column;
  gap: 7px;
  margin-top: 13px;
}
.field > span {
  color: #9cb0c4;
  font-size: 10px;
}
.field input {
  box-sizing: border-box;
  width: 100%;
  border: 1px solid rgba(126, 163, 194, 0.2);
  border-radius: 7px;
  padding: 10px 11px;
  outline: none;
  background: #0a1928;
  color: #dce8f4;
  font: 11px inherit;
}
.field input:focus {
  border-color: rgba(114, 211, 207, 0.7);
  box-shadow: 0 0 0 2px rgba(114, 211, 207, 0.1);
}
.switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
  margin-top: 18px;
  padding-top: 15px;
  border-top: 1px solid rgba(126, 163, 194, 0.1);
  cursor: pointer;
}
.switch-row span {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.switch-row strong {
  color: #c8d7e6;
  font-size: 11px;
  font-weight: 550;
}
.switch-row small {
  color: #71869d;
  font-size: 9px;
}
.switch-row input {
  position: absolute;
  opacity: 0;
  pointer-events: none;
}
.switch-row i {
  position: relative;
  width: 34px;
  height: 19px;
  border-radius: 20px;
  background: #26394b;
  transition: 0.2s;
}
.switch-row i::after {
  position: absolute;
  top: 3px;
  left: 3px;
  width: 13px;
  height: 13px;
  border-radius: 50%;
  background: #7a91a6;
  content: '';
  transition: 0.2s;
}
.switch-row input:checked + i {
  background: #246a69;
}
.switch-row input:checked + i::after {
  left: 18px;
  background: #9be4dc;
}
.switch-row--disabled {
  cursor: not-allowed;
  opacity: 0.58;
}
.inline-message {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 16px 0 0;
  font-size: 10px;
}
.inline-message--error {
  color: #df9ca9;
}
.inline-message--success {
  color: #7ed8be;
}
.actions {
  display: flex;
  justify-content: flex-end;
  gap: 9px;
  margin-top: 20px;
}
.button {
  display: flex;
  align-items: center;
  gap: 7px;
  border-radius: 7px;
  padding: 8px 13px;
  cursor: pointer;
  font-size: 10px;
}
.button:disabled {
  cursor: wait;
  opacity: 0.55;
}
.button--secondary {
  border: 1px solid rgba(126, 163, 194, 0.23);
  background: #122335;
  color: #add4d4;
}
.button--primary {
  border: 1px solid rgba(113, 207, 199, 0.34);
  background: #164c52;
  color: #b9f0e6;
}
.steps-card {
  max-width: 720px;
  margin-top: 14px;
  padding: 16px 18px;
}
.steps-card ol {
  margin: 11px 0 0;
  padding-left: 20px;
  color: #8298af;
  font-size: 10px;
  line-height: 1.9;
}
.steps-card li::marker {
  color: #6ccfc6;
}
.state-card {
  display: flex;
  min-height: 180px;
  align-items: center;
  justify-content: center;
  flex-direction: column;
  gap: 9px;
  border: 1px dashed rgba(128, 163, 192, 0.2);
  border-radius: 11px;
  color: #8095ad;
  font-size: 11px;
}
.state-card strong {
  color: #d9e5f1;
  font-size: 13px;
}
.spin {
  animation: spin 1s linear infinite;
}
@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}
@media (max-width: 650px) {
  .settings-page {
    padding: 20px 14px;
  }
  .settings-header h1 {
    font-size: 22px;
  }
  .form-card,
  .steps-card {
    padding: 14px;
  }
  .actions {
    justify-content: stretch;
  }
  .button {
    flex: 1;
    justify-content: center;
  }
}
</style>
