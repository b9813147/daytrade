<template>
  <div class="page">
    <h2>系統</h2>
    <div v-if="cfg" class="card small">
      <div class="row"><span class="muted">環境</span><span>{{ cfg.mode === 'live' ? '正式環境' : '模擬環境' }}</span></div>
      <div class="row"><span class="muted">自動下單</span><span>{{ cfg.orders_enabled ? '開啟' : '關閉（只發訊號）' }}</span></div>
      <div class="row"><span class="muted">二次驗證</span><span>{{ cfg.totp_enabled ? '已設定' : '未設定（無法修改風控）' }}</span></div>
      <div class="row"><span class="muted">風控狀態</span><span>{{ stateText[risk?.state] || '—' }}</span></div>
      <div v-for="(reason, key) in risk?.blocks || {}" :key="key" class="row">
        <span class="warn">只出不進：{{ reason }}</span>
        <button class="btn" @click="ask({ kind: 'unblock', key, label: reason })">解除</button>
      </div>
    </div>

    <h2>風控參數 <span v-if="cfg?.intraday" class="badge warn">盤中只能調得更保守</span></h2>
    <p v-if="error" class="error">{{ error }}</p>
    <div v-if="cfg" class="card list">
      <div v-for="(v, k) in cfg.risk" :key="k" class="item">
        <span>{{ labels[k] || k }}</span>
        <span class="num">{{ v }}</span>
        <button class="btn small" @click="ask({ kind: 'risk', key: k, label: labels[k] || k, value: v })">修改</button>
      </div>
    </div>

    <h2>修改紀錄</h2>
    <div class="card list">
      <div v-for="h in cfg?.history || []" :key="h.id" class="item small">
        <span class="num muted">{{ h.ts.slice(5, 16).replace('T', ' ') }}</span>
        <span>{{ h.key }}</span>
        <span class="num">{{ h.old_value }} → {{ h.new_value }}</span>
      </div>
      <div v-if="!cfg?.history?.length" class="empty">沒有修改紀錄</div>
    </div>

    <div class="row foot">
      <span class="small muted">交易時段、成本、策略參數請改 config/settings.yaml</span>
      <button class="btn" @click="out">登出</button>
    </div>

    <ConfirmDialog :open="!!editing" :title="editing?.kind === 'unblock' ? '解除只出不進' : `修改 ${editing?.label}`"
                   need-totp :busy="busy" :error="dlgError" :message="dialogMessage"
                   @cancel="editing = null" @confirm="save">
      <input v-if="editing?.kind === 'risk'" v-model="newValue" inputmode="decimal" placeholder="新的數值" />
    </ConfirmDialog>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { api, logout, refresh, state } from '../store.js'

const labels = {
  max_slippage_ticks: '單筆最大滑價（檔）', max_qty_per_order: '單筆最大張數', max_positions_per_code: '同標的最大持倉',
  max_stops_per_code: '同標的單日停損次數', min_best_level_qty: '最佳一檔掛單量下限', min_volume_5m: '近 5 分鐘成交量下限',
  max_open_positions: '同時持倉檔數', max_margin_usage_pct: '交易額度使用率上限 %', max_daily_loss_pct: '單日最大虧損 %',
  max_trades_per_day: '單日最大交易次數', max_consecutive_losses: '連續虧損次數', pause_minutes: '連續虧損暫停分鐘',
  stale_quote_seconds: '報價中斷秒數', order_ack_timeout_s: '委託無回報秒數', max_orders_per_minute: '每分鐘委託上限',
}
const stateText = { normal: '正常', exit_only: '只出不進', flatten: '平倉中', halted: '已停止' }
const cfg = ref(null)
const error = ref('')
const editing = ref(null)
const newValue = ref('')
const busy = ref(false)
const dlgError = ref('')
const router = useRouter()
const risk = computed(() => state.status?.risk)
const dialogMessage = computed(() => (editing.value?.kind === 'unblock'
  ? `確定原因「${editing.value.label}」已經處理好，要恢復開新倉？`
  : `目前 ${editing.value?.value}。在下方輸入新的數值，再輸入二次驗證碼。`))

async function load() {
  try { cfg.value = await api('/api/settings') } catch (e) { error.value = e.message }
}

function ask(item) {
  editing.value = item
  newValue.value = item.value ?? ''
  dlgError.value = ''
}

async function save(code) {
  busy.value = true
  dlgError.value = ''
  try {
    if (editing.value.kind === 'unblock') {
      await api(`/api/risk/unblock/${editing.value.key}`, { method: 'POST', totp: code })
    } else {
      await api('/api/settings', { method: 'POST', body: { key: editing.value.key, value: Number(newValue.value) }, totp: code })
    }
    editing.value = null
    await load()
    refresh()
  } catch (e) {
    dlgError.value = e.message
  } finally {
    busy.value = false
  }
}

function out() {
  logout()
  router.replace('/login')
}

onMounted(load)
</script>

<style scoped>
.item { display: grid !important; grid-template-columns: 1fr auto auto; }
.warn { color: var(--warn); }
.foot { margin-top: 24px; }
</style>
