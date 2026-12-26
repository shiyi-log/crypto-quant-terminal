<script lang="ts" setup>
import { BasicLayout, LockScreen } from '@vben/layouts';
import { useAccessStore } from '@vben/stores';

const accessStore = useAccessStore();
const logo = `${import.meta.env.BASE_URL}quant-mark.svg`;
const displayName = '只读观察员';

function handleUnlock() {
  accessStore.unlockScreen();
}
</script>

<template>
  <BasicLayout :avatar="logo" :logo-src="logo" :logo-src-dark="logo" :text="displayName">
    <template #lock-screen>
      <LockScreen :avatar="logo" :text="displayName" @to-login="handleUnlock" />
    </template>
  </BasicLayout>
</template>
