<script lang="ts" setup>
import { computed } from 'vue';
import { useRoute } from 'vue-router';

import { useAntdDesignTokens } from '@vben/hooks';
import { preferences, usePreferences } from '@vben/preferences';

import { App, ConfigProvider, theme } from 'ant-design-vue';

import { antdLocale } from '#/locales';

defineOptions({ name: 'App' });

const { isDark, theme: mode } = usePreferences();
const { tokens } = useAntdDesignTokens();
const route = useRoute();
const isQuantRoute = computed(
  () => route.path === '/quant' || route.path.startsWith('/quant/'),
);

const tokenTheme = computed(() => {
  const algorithm = isDark.value
    ? [theme.darkAlgorithm]
    : [theme.defaultAlgorithm];

  // antd 紧凑模式算法
  if (preferences.app.compact) {
    algorithm.push(theme.compactAlgorithm);
  }

  const accent = isDark.value ? '#7ce2db' : '#00686b';
  const quantTokens = isQuantRoute.value
    ? {
        colorBgBase: isDark.value ? '#0d1929' : '#ffffff',
        colorBgContainer: isDark.value ? '#0d1929' : '#ffffff',
        colorBgElevated: isDark.value ? '#101f32' : '#ffffff',
        colorBgLayout: isDark.value ? '#08111f' : '#f3f6fa',
        colorBorder: isDark.value ? '#607691' : '#798da4',
        colorBorderSecondary: isDark.value ? '#26374a' : '#d7e0ea',
        colorInfo: accent,
        colorPrimary: accent,
        colorTextBase: isDark.value ? '#e7eef8' : '#152943',
      }
    : {};

  return {
    algorithm,
    token: { ...tokens, ...quantTokens },
  };
});
</script>

<template>
  <ConfigProvider :locale="antdLocale" :theme="tokenTheme">
    <App>
      <div class="contents" :class="isQuantRoute ? ['quant-theme', mode] : []">
        <RouterView />
      </div>
    </App>
  </ConfigProvider>
</template>

<style src="./views/quant/theme.css"></style>
