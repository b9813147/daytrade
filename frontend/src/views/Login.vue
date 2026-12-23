<template>
  <div class="page login">
    <h1>現股當沖</h1>
    <p class="muted">輸入後端 .env 裡的 DASHBOARD_TOKEN 登入</p>
    <form @submit.prevent="submit">
      <input v-model="token" type="password" placeholder="登入碼" autocomplete="current-password" />
      <p v-if="error" class="error">{{ error }}</p>
      <button class="btn primary" :disabled="!token || busy">{{ busy ? '登入中…' : '登入' }}</button>
    </form>
  </div>
</template>

<script setup>
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { setToken, state } from '../store.js'

const token = ref('')
const error = ref('')
const busy = ref(false)
const router = useRouter()

async function submit() {
  busy.value = true
  error.value = ''
  try {
    const res = await fetch('/api/status', { headers: { Authorization: `Bearer ${token.value}` } })
    if (res.status === 401) throw new Error('登入碼不對')
    if (!res.ok) throw new Error(`系統回應 ${res.status}`)
    setToken(token.value)
    state.status = await res.json()
    router.replace('/')
  } catch (e) {
    error.value = e.message === 'Failed to fetch' ? '連不到系統，請確認後端有在執行' : e.message
  } finally {
    busy.value = false
  }
}
</script>

<style scoped>
.login { padding-top: 22vh; }
h1 { font-weight: 300; font-size: 28px; margin: 0 0 6px; }
form { display: flex; flex-direction: column; gap: 12px; margin-top: 24px; }
</style>
