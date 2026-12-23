<template>
  <div class="page">
    <div class="row">
      <h2>績效</h2>
      <select v-model.number="days" class="range" @change="load">
        <option :value="5">近 5 天</option>
        <option :value="30">近 30 天</option>
        <option :value="90">近 90 天</option>
        <option :value="365">近一年</option>
      </select>
    </div>
    <p v-if="error" class="error">{{ error }}</p>
    <div class="grid">
      <div v-for="c in cards" :key="c.label" class="card stat">
        <div class="muted small">{{ c.label }}</div>
        <div class="num v" :class="c.cls">{{ c.value }}</div>
      </div>
    </div>

    <h2>每日淨損益</h2>
    <div class="card">
      <svg v-if="daily.length" :viewBox="`0 0 ${W} ${H}`" class="chart" role="img" aria-label="每日淨損益">
        <line :x1="0" :x2="W" :y1="zero" :y2="zero" class="axis-line" />
        <rect v-for="(d, i) in daily" :key="d.trade_date" :x="i * bw + 2" :width="Math.max(1, bw - 4)"
              :y="d.realized >= 0 ? y(d.realized) : zero" :height="Math.abs(y(d.realized) - zero)"
              :class="d.realized >= 0 ? 'u' : 'd'"><title>{{ d.trade_date }} {{ money(d.realized) }}</title></rect>
        <polyline :points="cumPts" class="cum" />
      </svg>
      <div v-else class="empty">還沒有盤後結算資料</div>
      <div class="small muted">長條：每日淨損益（紅賺綠賠）　線：累計</div>
    </div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import { api, money, pnlClass } from '../store.js'

const days = ref(30)
const data = ref(null)
const error = ref('')
const W = 640, H = 220

const daily = computed(() => data.value?.daily || [])
const sm = computed(() => data.value?.summary || {})
const cards = computed(() => [
  { label: '淨損益', value: money(sm.value.net), cls: pnlClass(sm.value.net) },
  { label: '交易筆數', value: sm.value.trades ?? 0 },
  { label: '勝率', value: sm.value.trades ? `${Math.round(sm.value.win_rate * 100)}%` : '—' },
  { label: '獲利因子', value: sm.value.profit_factor ?? '—' },
  { label: '最大回撤', value: money(sm.value.max_drawdown), cls: 'down' },
  { label: '成本占比', value: sm.value.cost_ratio != null ? `${Math.round(sm.value.cost_ratio * 100)}%` : '—' },
])

const cum = computed(() => { let c = 0; return daily.value.map((d) => (c += d.realized)) })
const ext = computed(() => {
  const vals = [...daily.value.map((d) => d.realized), ...cum.value, 0]
  return [Math.min(...vals), Math.max(...vals)]
})
const y = (v) => 10 + (H - 20) * (1 - (v - ext.value[0]) / ((ext.value[1] - ext.value[0]) || 1))
const zero = computed(() => y(0))
const bw = computed(() => W / Math.max(1, daily.value.length))
const cumPts = computed(() => cum.value.map((v, i) => `${(i * bw.value + bw.value / 2).toFixed(1)},${y(v).toFixed(1)}`).join(' '))

async function load() {
  try { data.value = await api(`/api/performance?days=${days.value}`) } catch (e) { error.value = e.message }
}
onMounted(load)
</script>

<style scoped>
.range { width: auto; padding: 6px 10px; }
.grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
.stat { margin: 0; }
.v { font-size: 18px; margin-top: 4px; }
.chart { width: 100%; height: auto; }
.axis-line { stroke: #2d333b; }
.u { fill: var(--up); }
.d { fill: var(--down); }
.cum { fill: none; stroke: var(--accent); stroke-width: 2; }
</style>
