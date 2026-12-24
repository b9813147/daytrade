<template>
  <header class="bar">
    <span class="dot" :class="dotClass" />
    <span>{{ connText }}</span>
    <span class="muted small num">{{ ageText }}</span>
    <span v-if="s" class="badge" :class="s.mode === 'live' ? 'live' : 'sim'">{{ s.mode === 'live' ? '正式' : '模擬' }}</span>
    <span v-if="s?.broker === 'local-sim'" class="badge sim">不送 Shioaji</span>
    <span v-if="s && !s.orders_enabled" class="badge warn">只發訊號</span>
    <span class="clock num">{{ clock }}</span>
  </header>
</template>

<script setup>
import { computed, onBeforeUnmount, ref } from 'vue'
import { state } from '../store.js'

const now = ref(Date.now())
const timer = setInterval(() => { now.value = Date.now() }, 200)
onBeforeUnmount(() => clearInterval(timer))

const s = computed(() => state.status)
const age = computed(() => (state.lastUpdate ? (now.value - state.lastUpdate) / 1000 : null))
const quoteExpected = computed(() => ['trading', 'exit_only', 'flatten_1', 'flatten_2', 'flatten_3']
  .includes(s.value?.phase))
const quoteAge = computed(() => s.value?.quote_age_s)
const quoteStale = computed(() => quoteExpected.value && (s.value?.risk?.blocks?.stale
  || (quoteAge.value != null && quoteAge.value > (s.value?.quote_stale_after_s ?? 10))))
const healthy = computed(() => state.wsConnected && s.value?.connected && age.value !== null && age.value < 10
  && (!quoteExpected.value || (!!s.value?.subscribed && quoteAge.value != null && !quoteStale.value)))
const dotClass = computed(() => (!state.wsConnected || (s.value && !s.value.connected)
  ? 'bad' : healthy.value ? 'ok' : 'warn'))
const connText = computed(() => {
  if (!state.wsConnected) return '與系統斷線'
  if (!s.value?.connected) return '券商未連線'
  if (quoteExpected.value) {
    if (!s.value.ready) return '啟動檢查中'
    if (!s.value.subscribed) return '尚未訂閱行情'
    if (quoteStale.value) return '行情中斷'
    if (quoteAge.value == null) return '等待第一筆行情'
    return `監控中 ${s.value.funnel?.monitored ?? 0} 檔`
  }
  return '永豐連線中'
})
const ageText = computed(() => {
  if (quoteExpected.value) return quoteAge.value == null ? '' : `行情 ${quoteAge.value.toFixed(1)} 秒前`
  return age.value === null ? '' : `${age.value.toFixed(1)} 秒前更新`
})
const clock = computed(() => new Date(now.value).toLocaleTimeString('zh-TW', { hour12: false, timeZone: 'Asia/Taipei' }))
</script>

<style scoped>
.bar { position: sticky; top: 0; z-index: 20; display: flex; align-items: center; gap: 8px;
  padding: calc(10px + env(safe-area-inset-top)) 16px 10px; background: rgba(0,0,0,.85);
  backdrop-filter: blur(8px); font-size: 14px; }
.dot { width: 8px; height: 8px; border-radius: 50%; display: inline-block; }
.dot.ok { background: var(--accent); box-shadow: 0 0 8px var(--accent); }
.dot.warn { background: var(--warn); }
.dot.bad { background: var(--danger); }
.clock { margin-left: auto; font-size: 20px; font-weight: 300; letter-spacing: .5px; }
</style>
