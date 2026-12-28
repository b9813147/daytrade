<template>
  <div class="page">
    <h2>策略</h2>
    <p v-if="error" class="error">{{ error }}</p>
    <div v-for="s in list" :key="s.name" class="card">
      <div class="row">
        <div>
          <div><strong>{{ s.label }}</strong> <span class="muted small">{{ s.name }}</span></div>
          <div class="small muted">今日訊號 {{ s.signals_today.length }} 個（通過風控 {{ passed(s) }} 個）</div>
        </div>
        <button class="btn" :class="s.enabled ? '' : 'primary'" @click="toggle(s)">
          {{ s.enabled ? '停用' : '啟用' }}
        </button>
      </div>
      <details>
        <summary class="small muted">參數</summary>
        <dl class="params">
          <div v-for="(v, k) in s.params" :key="k" :class="{ off: unused(k, s.params) }">
            <dt>{{ paramLabel(k) }}</dt>
            <dd class="num">{{ paramValue(k, v) }}</dd>
            <p v-if="paramInfo[k]" class="small muted">{{ paramInfo[k].help }}<template v-if="unused(k, s.params)">（目前沒用到：{{ paramInfo[k].why }}）</template></p>
          </div>
        </dl>
        <p class="small muted">參數請在 config/settings.yaml 修改後重新啟動，避免盤中改動策略邏輯。</p>
      </details>
      <div class="list">
        <div v-for="g in s.signals_today.slice(0, 10)" :key="g.id" class="item small">
          <span class="num">{{ g.ts.slice(11, 16) }}</span>
          <router-link :to="`/symbols/${g.code}`">{{ g.code }}</router-link>
          <span :class="g.side === 'long' ? 'up' : 'down'">{{ g.side === 'long' ? '多' : '空' }} {{ g.price }}</span>
          <span :class="g.risk_ok ? '' : 'muted'">{{ g.risk_ok ? '已下單' : g.risk_reason }}</span>
        </div>
      </div>
    </div>
    <ConfirmDialog :open="!!pending" title="重新啟用策略" need-totp :busy="busy" :error="dlgError"
                   message="重新啟用會讓系統開始依這個策略下單，需要二次驗證。"
                   @cancel="pending = null" @confirm="enable" />
  </div>
</template>

<script setup>
import { onMounted, ref } from 'vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { api } from '../store.js'
import { paramInfo, paramLabel, paramValue } from '../strategyParams.js'

const list = ref([])
const error = ref('')
const pending = ref(null)
const busy = ref(false)
const dlgError = ref('')

const unused = (k, params) => !!paramInfo[k]?.unused?.(params)
const passed = (s) => s.signals_today.filter((g) => g.risk_ok).length

async function load() {
  try { list.value = await api('/api/strategies') } catch (e) { error.value = e.message }
}

async function toggle(s) {
  if (s.enabled) {
    try {
      await api(`/api/strategies/${s.name}/enabled`, { method: 'POST', body: { enabled: false } })
      await load()
    } catch (e) { error.value = e.message }
  } else {
    pending.value = s
    dlgError.value = ''
  }
}

async function enable(code) {
  busy.value = true
  try {
    await api(`/api/strategies/${pending.value.name}/enabled`, { method: 'POST', body: { enabled: true }, totp: code })
    pending.value = null
    await load()
  } catch (e) {
    dlgError.value = e.message
  } finally {
    busy.value = false
  }
}

onMounted(load)
</script>

<style scoped>
.params { margin: 6px 0 0; }
.params > div { display: grid; grid-template-columns: 1fr auto; gap: 2px 12px; padding: 10px 4px; border-bottom: 1px solid var(--line); }
.params dt { font-size: 14px; }
.params dd { margin: 0; font-size: 14px; font-weight: 600; text-align: right; }
.params p { grid-column: 1 / -1; margin: 0; line-height: 1.5; }
.params .off dt, .params .off dd { opacity: .5; }
details { margin: 10px 0; }
.item { display: grid !important; grid-template-columns: 48px 64px 90px 1fr; }
</style>
