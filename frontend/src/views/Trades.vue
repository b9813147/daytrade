<template>
  <div class="page">
    <h2>持倉</h2>
    <div class="card list">
      <div v-for="p in positions" :key="p.code" class="item">
        <div>
          <strong>{{ p.code }}</strong>
          <span :class="p.side === 'long' ? 'up' : 'down'">　{{ p.side === 'long' ? '多' : '空' }} {{ p.qty }} 張</span>
          <div class="small muted">均價 {{ p.avg_price }}　停損 {{ p.stop ?? '—' }}　停利 {{ p.target ?? '—' }}</div>
        </div>
        <span class="num" :class="pnlClass(p.unrealized)">{{ money(p.unrealized) }}</span>
        <button class="btn" @click="closing = p">平倉</button>
      </div>
      <div v-if="!positions.length" class="empty">目前沒有持倉</div>
    </div>

    <h2>委託</h2>
    <div class="card">
      <table>
        <thead><tr><th>時間</th><th>股票</th><th>用途</th><th class="r">價格</th><th>狀態</th></tr></thead>
        <tbody>
          <tr v-for="o in orders" :key="o.local_id">
            <td class="num">{{ o.created_at.slice(11, 19) }}</td>
            <td>{{ o.code }} <span :class="o.action === 'buy' ? 'up' : 'down'">{{ o.action === 'buy' ? '買' : '賣' }}</span></td>
            <td>{{ purpose[o.purpose] || o.purpose }}</td>
            <td class="r num">{{ o.price_type === 'LMT' ? o.price : o.price_type }}</td>
            <td :title="o.note">{{ statusText[o.status] }}<span v-if="o.filled_qty" class="muted">　{{ o.avg_fill_price?.toFixed(2) }}</span></td>
          </tr>
        </tbody>
      </table>
      <div v-if="!orders.length" class="empty">今天還沒有委託</div>
    </div>

    <h2>已平倉交易</h2>
    <div class="card">
      <table>
        <thead><tr><th>股票</th><th>方向</th><th class="r">進→出</th><th class="r">淨損益</th><th>原因</th></tr></thead>
        <tbody>
          <tr v-for="t in trades" :key="t.id">
            <td>{{ t.code }}</td>
            <td :class="t.side === 'long' ? 'up' : 'down'">{{ t.side === 'long' ? '多' : '空' }}</td>
            <td class="r num">{{ t.entry_price }}→{{ t.exit_price }}</td>
            <td class="r num" :class="pnlClass(t.net)">{{ money(t.net) }}</td>
            <td class="small">{{ t.exit_reason }}</td>
          </tr>
        </tbody>
      </table>
      <div v-if="!trades.length" class="empty">今天還沒有平倉</div>
    </div>
    <p class="small muted">App 只提供平倉，不提供手動開新倉，降低帳號被盜用時的損失。</p>

    <ConfirmDialog :open="!!closing" :title="`平倉 ${closing?.code}`" danger confirm-text="以對手價平倉"
                   :busy="busy" :error="error" message="以對手價送出平倉單；如果已經有出場委託，會改送市價。"
                   @cancel="closing = null" @confirm="close" />
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import ConfirmDialog from '../components/ConfirmDialog.vue'
import { api, money, pnlClass, refresh, state } from '../store.js'

const positions = computed(() => state.status?.positions || [])
const orders = ref([])
const trades = ref([])
const closing = ref(null)
const busy = ref(false)
const error = ref('')
const purpose = { entry: '進場', stop: '停損', target: '停利', signal_exit: '策略出場', flatten: '強制平倉',
  manual: '手動', emergency: '緊急', risk: '風控' }
const statusText = { pending: '待送出', sent: '已送出', working: '委託中', partial: '部分成交', filled: '成交',
  cancelled: '已刪單', failed: '失敗' }

async function load() {
  try {
    [orders.value, trades.value] = await Promise.all([api('/api/orders'), api('/api/trades')])
  } catch (e) { error.value = e.message }
}

async function close() {
  busy.value = true
  error.value = ''
  try {
    await api(`/api/positions/${closing.value.code}/close`, { method: 'POST', body: { confirm: true } })
    closing.value = null
    refresh()
    setTimeout(load, 1500)
  } catch (e) {
    error.value = e.message
  } finally {
    busy.value = false
  }
}

let timer
onMounted(() => { load(); timer = setInterval(load, 5000) })
onBeforeUnmount(() => clearInterval(timer))
</script>

<style scoped>
.item { display: grid !important; grid-template-columns: 1fr auto auto; }
</style>
