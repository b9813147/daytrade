<template>
  <button class="stop" aria-label="緊急停止" @click="open = true">停</button>
  <ConfirmDialog :open="open" title="緊急停止" danger confirm-text="全部平倉並停止" :busy="busy" :error="error"
                 message="會刪掉所有進場委託、全部持倉以對手價平倉（5 秒內沒平完改市價），並停止所有策略。今天之內無法從 App 重新啟動。"
                 @cancel="open = false" @confirm="go" />
</template>

<script setup>
import { ref } from 'vue'
import { api, refresh } from '../store.js'
import ConfirmDialog from './ConfirmDialog.vue'

const open = ref(false)
const busy = ref(false)
const error = ref('')

async function go() {
  busy.value = true
  error.value = ''
  try {
    await api('/api/emergency-stop', { method: 'POST', body: { confirm: true } })
    open.value = false
    refresh()
  } catch (e) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}
</script>

<style scoped>
.stop { position: fixed; right: 18px; bottom: calc(84px + env(safe-area-inset-bottom)); z-index: 40;
  width: 58px; height: 58px; border-radius: 16px; border: none; background: var(--danger); color: #fff;
  font-size: 18px; font-weight: 700; box-shadow: 0 6px 24px rgba(229, 62, 62, .45); }
</style>
