<template>
  <div>
    <div class="row read" aria-live="polite">
      <span class="small muted">{{ cur ? `${cur.trade_date}・當日 ${money(cur.net)}（${cur.trades} 筆）` : '' }}</span>
      <span class="num v" :class="pnlClass(cur?.cum)">{{ money(cur?.cum) }}</span>
    </div>
    <svg ref="svg" :viewBox="`0 0 ${W} ${H}`" class="chart" role="img" tabindex="0"
         :aria-label="`累積損益曲線，${pts.length} 天，最後 ${money(pts[pts.length - 1]?.cum)} 元。左右鍵可逐日查看`"
         @pointerdown="move" @pointermove="move" @pointerleave="at = null" @keydown.left.prevent="key(-1)" @keydown.right.prevent="key(1)">
      <g v-for="t in ticks" :key="t">
        <line :x1="L" :x2="W - R" :y1="y(t)" :y2="y(t)" :class="t === 0 ? 'zero' : 'grid'" />
        <text :x="W - R + 6" :y="y(t) + 5" class="axis">{{ label(t) }}</text>
      </g>
      <line v-if="splitX != null" :x1="splitX" :x2="splitX" :y1="T" :y2="H - B" class="split" />
      <polyline :points="line" class="line" />
      <template v-if="cur">
        <line v-if="at != null" :x1="x(idx)" :x2="x(idx)" :y1="T" :y2="H - B" class="cross" />
        <circle :cx="x(idx)" :cy="y(cur.cum)" r="6" class="dot" />
      </template>
      <text v-for="d in dates" :key="d.i" :x="x(d.i)" :y="H - 6" class="axis" :text-anchor="d.anchor">{{ d.text }}</text>
    </svg>
    <div class="facts small">
      <span>期間 <b class="num">{{ pts[0]?.trade_date }}～{{ pts[pts.length - 1]?.trade_date }}</b></span>
      <span>最高 <b class="num" :class="pnlClass(peak.cum)">{{ money(peak.cum) }}</b><span class="muted">（{{ peak.day }}）</span></span>
      <span>最大回撤 <b class="num" :class="pnlClass(dd.value)">{{ money(dd.value) }}</b><span v-if="dd.value" class="muted">（{{ dd.from }}～{{ dd.to }}）</span></span>
    </div>
  </div>
</template>

<script setup>
// 累積淨損益曲線：從 0 開始，點按或滑過可看每一天
import { computed, ref, watch } from 'vue'
import { money, pnlClass } from '../store.js'

const props = defineProps({ daily: { type: Array, default: () => [] }, split: String })
const W = 640, H = 400, L = 8, R = 78, T = 14, B = 32
const svg = ref(null)
const at = ref(null)
watch(() => props.daily, () => { at.value = null })

const pts = computed(() => { let c = 0; return props.daily.map((d) => ({ ...d, cum: (c += d.net) })) })
const idx = computed(() => at.value ?? pts.value.length - 1)
const cur = computed(() => pts.value[idx.value])

// 刻度取整數（1、2、5 × 10 的次方），一定包含 0
const ticks = computed(() => {
  const v = [0, ...pts.value.map((p) => p.cum)]
  const lo = Math.min(...v), hi = Math.max(...v)
  const raw = (hi - lo || 1000) / 4
  const p = 10 ** Math.floor(Math.log10(raw))
  const step = [1, 2, 5, 10].find((k) => k * p >= raw) * p
  const out = []
  for (let t = Math.floor(lo / step) * step; t < hi + step; t += step) out.push(Math.round(t))
  return out
})
const y = (v) => {
  const a = ticks.value[0], b = ticks.value[ticks.value.length - 1]
  return T + (H - T - B) * (1 - (v - a) / (b - a || 1))
}
const x = (i) => (pts.value.length > 1 ? L + ((W - L - R) * (i + 1)) / pts.value.length : (W - R) / 2)
const line = computed(() => [`${L},${y(0).toFixed(1)}`, ...pts.value.map((p, i) => `${x(i).toFixed(1)},${y(p.cum).toFixed(1)}`)].join(' '))
const splitX = computed(() => {
  if (!props.split) return null
  const i = pts.value.findIndex((p) => p.trade_date > props.split)
  return i <= 0 ? null : (x(i - 1) + x(i)) / 2
})
// 橫軸最多標 5 個日期；頭尾靠邊對齊才不會被切掉
const dates = computed(() => {
  const n = pts.value.length
  if (!n) return []
  const k = Math.min(5, n)
  const idx = [...new Set(Array.from({ length: k }, (_, j) => Math.round(((n - 1) * j) / Math.max(1, k - 1))))]
  return idx.map((i, j) => ({ i, text: pts.value[i].trade_date.slice(5).replace('-', '/'),
    anchor: n === 1 ? 'middle' : j === 0 ? 'start' : i === n - 1 ? 'end' : 'middle' }))
})
// 從 0 開始算，一開始就賠也算回撤
const walk = computed(() => {
  let top = { cum: 0, day: '起點' }
  let worst = { value: 0, from: '', to: '' }
  for (const p of pts.value) {
    if (p.cum > top.cum) top = { cum: p.cum, day: p.trade_date.slice(5) }
    if (p.cum - top.cum < worst.value) worst = { value: p.cum - top.cum, from: top.day, to: p.trade_date.slice(5) }
  }
  return { top, worst }
})
const peak = computed(() => walk.value.top)
const dd = computed(() => walk.value.worst)
const label = (v) => (Math.abs(v) >= 10000 ? `${+(v / 10000).toFixed(1)}萬` : v.toLocaleString('zh-TW'))

function move(e) {
  const r = svg.value.getBoundingClientRect()
  const px = ((e.clientX - r.left) / r.width) * W
  const n = pts.value.length
  at.value = Math.max(0, Math.min(n - 1, Math.round(((px - L) / (W - L - R)) * n) - 1))
}
function key(d) { at.value = Math.max(0, Math.min(pts.value.length - 1, idx.value + d)) }
</script>

<style scoped>
.read { min-height: 28px; margin-bottom: 4px; }
.v { font-size: 20px; }
.chart { width: 100%; height: auto; display: block; touch-action: pan-y; outline-offset: 4px; }
.grid { stroke: #1d2127; }
.zero { stroke: #4a525c; }
.axis { fill: #8b939e; font-size: 18px; }
.line { fill: none; stroke: var(--accent); stroke-width: 2.5; stroke-linejoin: round; }
.cross { stroke: #8b939e; }
.dot { fill: var(--accent); stroke: var(--panel); stroke-width: 2; }
.facts { display: flex; flex-wrap: wrap; gap: 4px 16px; margin: 8px 0 4px; }
.facts b { font-weight: 600; }
.split { stroke: var(--warn); stroke-dasharray: 4 4; opacity: .7; }
</style>
