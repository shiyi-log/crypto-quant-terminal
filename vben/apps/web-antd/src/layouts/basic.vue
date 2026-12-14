<script lang="ts" setup>
import { computed } from 'vue';

import { BasicLayout, LockScreen } from '@vben/layouts';
import { preferences } from '@vben/preferences';
import { useAccessStore } from '@vben/stores';

const accessStore = useAccessStore();
const avatar = computed(() => preferences.app.defaultAvatar);
const displayName = '只读观察员';

function handleUnlock() {
  accessStore.unlockScreen();
}
</script>

<template>
  <BasicLayout :avatar :text="displayName">
    <template #lock-screen>
      <LockScreen :avatar :text="displayName" @to-login="handleUnlock" />
    </template>
  </BasicLayout>
</template>
