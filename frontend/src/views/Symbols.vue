<template>
  <div class="page">
    <div class="row">
      <h2>監控清單<span v-if="rows.length" class="small">（{{ rows.length }} 檔）</span></h2>
      <div class="actions">
        <button v-if="rows.length" class="btn small" :disabled="saving" @click="askClear">全部刪除</button>
        <router-link to="/picker" class="btn primary small">＋ 選股</router-link>
      </div>
    </div>
    <p v-if="error" class="error">{{ error }}</p>
    <p v-if="wl?.pending" class="small warn-note">
      清單已修改，<strong>下一個交易日生效</strong>；今天仍監控：{{ wl.active.join('、') || '無' }}
    </p>

    <div v-if="removed.length && !rows.length" class="card row" role="status">
      <span class="small">已刪除 {{ removed.length }} 檔</span>
      <button class="btn small" :disabled="saving" @click="undo">復原</button>
    </div>

    <div class="card list">
      <div v-for="s in rows" :key="s.code" class="item">
        <router-link :to="`/symbols/${s.code}`" class="main">
          <div><strong>{{ s.code }}</strong> <span class="muted">{{ s.note }}</span></div>
          <div class="small" :class="progressClass(s.code)">{{ progressText(s.code) }}</div>
        </router-link>
        <div class="r">
          <div class="num">{{ s.last ?? '—' }}</div>
          <div class="small muted num">VWAP {{ s.vwap ? s.vwap.toFixed(2) : '—' }}</div>
        </div>
        <button class="btn small" :disabled="saving" :aria-label="`移除 ${s.code}`" @click="remove(s.code)">移除</button>
      </div>
      <div v-if="!rows.length" class="empty">監控清單是空的，按右上角「選股」挑股票，或在下面直接輸入代號</div>
    </div>

    <form class="add card" @submit.prevent="add">
      <input v-model.trim="newCode" placeholder="輸入股票代號，例如 2330" inputmode="numeric" maxlength="6" />
      <button class="btn primary" :disabled="!newCode || saving">加入</button>
    </form>
    <p class="small muted">
      一律整張（1000 股）下單。收盤後到隔天 07:30 前修改會直接套用；盤中修改從下一個交易日開始生效。
    </p>

    <ConfirmDialog :open="confirming" title="刪除全部監控股票" danger confirm-text="全部刪除" :busy="saving" :error="error"
                   :message="`會移除清單裡的 ${rows.length} 檔股票。清單是空的時候，自動交易模擬不會運作。`"
                   @cancel="confirming = false" @confirm="clearAll" />
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { api, state } from '../store.js'

const live = ref([])
const wl = ref(null)
const error = ref('')
const newCode = ref('')
const saving = ref(false)

const near = computed(() => Object.fromEntries((state.status?.funnel?.near_codes || []).map((n) => [n.code, n.progress])))
const held = computed(() => new Set((state.status?.positions || []).map((p) => p.code)))
const progressText = (code) => (held.value.has(code) ? '持倉中' : near.value[code] ? `接近 ${Math.round(near.value[code] * 100)}%` : '')
const progressClass = (code) => (held.value.has(code) ? 'up' : 'muted')

// 顯示存下來的清單；今天有在監控的再帶上即時價格
const rows = computed(() => {
  const prices = Object.fromEntries(live.value.map((s) => [s.code, s]))
  return (wl.value?.items || []).map((i) => ({ ...i, last: prices[i.code]?.last, vwap: prices[i.code]?.vwap }))
})

async function load() {
  try {
    [live.value, wl.value] = await Promise.all([api('/api/symbols'), api('/api/watchlist')])
  } catch (e) { error.value = e.message }
}

async function save(items) {
  saving.value = true
  error.value = ''
  try {
    wl.value = await api('/api/watchlist', { method: 'PUT', body: { items } })
    live.value = await api('/api/symbols')
  } catch (e) {
    error.value = e.message
  } finally {
    saving.value = false
  }
}

function add() {
  const code = newCode.value.toUpperCase()
  if ((wl.value?.items || []).some((i) => i.code === code)) { newCode.value = ''; return }
  save([...(wl.value?.items || []), { code, note: '' }]).then(() => { if (!error.value) newCode.value = '' })
}

function remove(code) {
  save((wl.value?.items || []).filter((i) => i.code !== code))
}

// ---- 全部刪除（可以復原，離開這頁就不能了）----
const confirming = ref(false)
const removed = ref([])
function askClear() { error.value = ''; confirming.value = true }
async function clearAll() {
  const before = [...(wl.value?.items || [])]
  await save([])
  if (error.value) return
  removed.value = before
  confirming.value = false
}
async function undo() {
  await save(removed.value)
  if (!error.value) removed.value = []
}

let timer
onMounted(() => { load(); timer = setInterval(load, 5000) })
onBeforeUnmount(() => clearInterval(timer))
</script>

<style scoped>
.item { display: grid !important; grid-template-columns: 1fr auto auto; }
.main { min-width: 0; }
.r { text-align: right; }
.actions { display: flex; gap: 8px; align-items: center; }
.add { display: flex; gap: 8px; }
.add input { flex: 1; }
.warn-note { color: var(--warn); }
</style>
