<template>
  <div v-if="alerts.length" class="alerts">
    <div v-for="a in alerts" :key="a.id" class="alert">
      <span>{{ a.text }}</span>
      <button class="btn" @click="ack(a.id)">確認</button>
    </div>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import { api, refresh, state } from '../store.js'

const alerts = computed(() => state.status?.alerts || [])
async function ack(id) {
  try {
    await api(`/api/alerts/${id}/ack`, { method: 'POST' })
  } finally {
    refresh()
  }
}
</script>

<style scoped>
.alerts { position: fixed; top: calc(52px + env(safe-area-inset-top)); left: 12px; right: 12px; z-index: 50;
  display: flex; flex-direction: column; gap: 8px; max-width: 616px; margin: 0 auto; }
.alert { display: flex; gap: 10px; align-items: center; justify-content: space-between; padding: 12px 14px;
  border-radius: 12px; background: #2a0f10; border: 1px solid var(--danger); font-size: 14px; line-height: 1.4; }
.alert .btn { flex-shrink: 0; }
</style>
