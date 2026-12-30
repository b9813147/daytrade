<template>
  <div class="page">
    <div class="row">
      <h2>績效</h2>
      <select v-model.number="days" class="range" aria-label="期間" @change="load">
        <option :value="5">近 5 天</option>
        <option :value="30">近 30 天</option>
        <option :value="90">近 90 天</option>
        <option :value="365">近一年</option>
      </select>
    </div>
    <p class="small muted intro">自動交易的成績<template v-if="data?.mode === 'simulation'">（模擬，不是真的錢）</template>。你自己記的在「日誌」頁。</p>
    <p v-if="error" class="error">{{ error }}</p>
    <div class="grid">
      <div v-for="c in cards" :key="c.label" class="card stat">
        <div class="muted small">{{ c.label }}</div>
        <div class="num v" :class="c.cls">{{ c.value }}</div>
        <div class="muted hint">{{ c.hint }}</div>
      </div>
    </div>

    <template v-if="daily.length">
      <h2>累積損益</h2>
      <div class="card"><EquityChart :daily="daily" /></div>

      <h2>每日淨損益</h2>
      <div class="card">
        <DailyBars :daily="daily" />
        <div class="small muted">紅賺綠賠，點長條可以看當天</div>
      </div>

      <h2>每日明細</h2>
      <div class="card">
        <div v-for="d in newest" :key="d.trade_date" class="day">
          <button class="dbtn" :disabled="!d.trades" :aria-expanded="opened === d.trade_date" @click="opened = opened === d.trade_date ? '' : d.trade_date">
            <span class="num">{{ d.trade_date }}<span class="small muted">　{{ d.trades ? `${d.trades} 筆，賺 ${d.wins} 賠 ${d.trades - d.wins}` : '沒有交易' }}</span></span>
            <span class="num" :class="pnlClass(d.net)">{{ d.trades ? money(d.net) : '—' }}</span>
            <span class="muted" aria-hidden="true">{{ d.trades ? (opened === d.trade_date ? '▾' : '▸') : '' }}</span>
          </button>
          <div v-if="opened === d.trade_date" class="trades">
            <div v-for="t in byDay[d.trade_date] || []" :key="t.id" class="row trade">
              <span><strong>{{ data.names[t.code] || t.code }}</strong> <span v-if="data.names[t.code]" class="small muted">{{ t.code }}</span>
                <span :class="t.side === 'long' ? 'up' : 'down'">　{{ t.side === 'long' ? '多' : '空' }}</span>
                <span class="small muted num"><br />{{ t.entry_ts.slice(11, 16) }}～{{ t.exit_ts.slice(11, 16) }}　{{ t.entry_price }}→{{ t.exit_price }}　{{ t.exit_reason }}</span></span>
              <span class="num" :class="pnlClass(t.net)">{{ money(t.net) }}</span>
            </div>
          </div>
        </div>
      </div>
    </template>
    <div v-else-if="data" class="card empty">這段期間還沒有盤後結算資料，交易日 13:45 後會更新</div>
  </div>
</template>

<script setup>
import { computed, onMounted, ref } from 'vue'
import DailyBars from '../components/DailyBars.vue'
import EquityChart from '../components/EquityChart.vue'
import { api, money, pnlClass } from '../store.js'

const days = ref(30)
const data = ref(null)
const error = ref('')
const opened = ref('')

const daily = computed(() => (data.value?.daily || []).map((d) => ({ ...d, net: Math.round(d.realized) })))
const newest = computed(() => [...daily.value].reverse())
const byDay = computed(() => {
  const g = {}
  for (const t of data.value?.trades || []) (g[t.trade_date] ||= []).push(t)
  return g
})
const sm = computed(() => data.value?.summary || {})
const cards = computed(() => {
  const s = sm.value
  const wins = Math.round((s.win_rate || 0) * (s.trades || 0))
  return [
    { label: '淨損益', value: money(s.net), cls: pnlClass(s.net), hint: '已扣手續費和稅' },
    { label: '交易筆數', value: s.trades ?? 0, hint: s.trades ? `平均每筆 ${money(s.avg_net)}` : '' },
    { label: '勝率', value: s.trades ? `${Math.round(s.win_rate * 100)}%` : '—', hint: s.trades ? `賺 ${wins}、賠 ${s.trades - wins}` : '' },
    { label: '獲利因子', value: s.profit_factor ?? '—', hint: '賺的 ÷ 賠的，大於 1 才賺' },
    { label: '最大回撤', value: money(s.max_drawdown), cls: pnlClass(s.max_drawdown), hint: '逐筆算，從高點最多回吐' },
    { label: '總成本', value: money(s.costs, false), hint: '手續費＋稅' },
  ]
})

async function load() {
  error.value = ''
  opened.value = ''
  try { data.value = await api(`/api/performance?days=${days.value}`) } catch (e) { error.value = e.message }
}
onMounted(load)
</script>

<style scoped>
.range { width: auto; padding: 6px 10px; }
.intro { margin: -4px 0 10px; }
.grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; }
.stat { margin: 0; padding: 12px; }
.v { font-size: 18px; margin-top: 4px; }
.hint { font-size: 11px; margin-top: 4px; line-height: 1.4; }
.day { border-bottom: 1px solid var(--line); }
.day:last-child { border-bottom: none; }
.dbtn { width: 100%; display: grid; grid-template-columns: 1fr auto 14px; gap: 10px; align-items: center; min-height: 46px;
  text-align: left; background: none; border: none; padding: 6px 0; }
.dbtn:disabled { cursor: default; opacity: .6; }
.trades { padding: 0 0 8px 10px; border-left: 2px solid var(--line); margin-bottom: 10px; }
.trade { padding: 7px 0; }
</style>
