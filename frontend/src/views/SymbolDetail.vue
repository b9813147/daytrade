<template>
  <div class="page">
    <div class="row head">
      <router-link to="/symbols" class="muted">‹ 個股</router-link>
      <strong>{{ code }}</strong>
      <span class="muted small">{{ d?.spec?.name }}</span>
    </div>
    <p v-if="error" class="error">{{ error }}</p>
    <div v-if="d" class="card">
      <div class="row small">
        <span>最新 <span class="num">{{ d.last ?? '—' }}</span></span>
        <span>VWAP <span class="num">{{ d.vwap ? d.vwap.toFixed(2) : '—' }}</span></span>
        <span class="muted">每張 {{ d.spec?.multiplier }} 股</span>
      </div>
      <PriceChart :code="code" :bars="d.bars" :or-high="orb.or_high" :or-low="orb.or_low" :signals="d.signals" />
      <div class="small muted legend">橘線：VWAP　虛線：開盤區間　三角形：訊號</div>
    </div>

    <template v-if="d?.position">
      <h2>持倉</h2>
      <div class="card">
        <div class="row">
          <span :class="d.position.side === 'long' ? 'up' : 'down'">{{ d.position.side === 'long' ? '多單' : '空單' }}
            {{ d.position.qty }} 張 @ {{ d.position.avg_price }}</span>
          <span class="num" :class="pnlClass(d.position.unrealized)">{{ money(d.position.unrealized) }}</span>
        </div>
        <div class="small muted">停損 {{ d.position.stop ?? '—' }}　停利 {{ d.position.target ?? '—' }}
          <span v-if="d.position.source === 'adopted'">　（接管的外部部位）</span></div>
      </div>
    </template>

    <h2>今日訊號</h2>
    <div class="card list">
      <div v-for="s in d?.signals || []" :key="s.id" class="item small">
        <span class="num">{{ s.ts.slice(11, 16) }}</span>
        <span :class="s.side === 'long' ? 'up' : 'down'">{{ s.side === 'long' ? '多' : '空' }} @ {{ s.price }}</span>
        <span class="muted">停損 {{ s.stop }}／停利 {{ s.target }}</span>
        <span>{{ s.risk_ok ? '已下單' : s.risk_reason }}</span>
      </div>
      <div v-if="!d?.signals?.length" class="empty">今天沒有訊號</div>
    </div>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import PriceChart from '../components/PriceChart.vue'
import { api, money, pnlClass } from '../store.js'

const route = useRoute()
const code = computed(() => route.params.code)
const d = ref(null)
const error = ref('')
const orb = computed(() => d.value?.strategies?.orb_vwap || {})

async function load() {
  try { d.value = await api(`/api/symbols/${code.value}`) } catch (e) { error.value = e.message }
}
let timer
onMounted(() => { load(); timer = setInterval(load, 15000) })
onBeforeUnmount(() => clearInterval(timer))
</script>

<style scoped>
.head { justify-content: flex-start; margin: 8px 0 12px; }
.legend { margin-top: 6px; }
.item { flex-wrap: wrap; }
</style>
