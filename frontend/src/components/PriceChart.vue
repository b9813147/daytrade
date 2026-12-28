<template>
  <svg v-if="bars.length" :viewBox="`0 0 ${W} ${H}`" class="chart" role="img" :aria-label="label || `${code} 今日走勢`">
    <line v-for="t in yTicks" :key="'g' + t" :x1="L" :x2="W - R" :y1="y(t)" :y2="y(t)" class="grid" />
    <text v-for="t in yTicks" :key="'t' + t" :x="W - R + 6" :y="y(t) + 6" class="axis">{{ t }}</text>
    <g v-for="t in xTicks" :key="'x' + t.text">
      <line :x1="t.x" :x2="t.x" :y1="T" :y2="H - B" class="grid" />
      <text :x="t.x" :y="H - 6" class="axis" :text-anchor="t.anchor">{{ t.text }}</text>
    </g>
    <template v-if="orHigh != null">
      <line :x1="L" :x2="W - R" :y1="y(orHigh)" :y2="y(orHigh)" class="or" />
      <line :x1="L" :x2="W - R" :y1="y(orLow)" :y2="y(orLow)" class="or" />
      <text :x="W - R - 4" :y="y(orHigh) - 6" class="axis" text-anchor="end">開盤區間 {{ orLow }}–{{ orHigh }}</text>
    </template>
    <text :x="L" :y="VT - 4" class="axis">量（張）最高 {{ maxVol.toLocaleString() }}</text>
    <rect v-for="(b, i) in bars" :key="'v' + b.start" :x="x(i) - bw / 2" :width="bw" :y="H - B - volH(b.volume)"
          :height="volH(b.volume)" class="vol" :class="b.close >= b.open ? 'u' : 'd'" />
    <g v-for="(b, i) in bars" :key="b.start">
      <line :x1="x(i)" :x2="x(i)" :y1="y(b.high)" :y2="y(b.low)" :class="b.close >= b.open ? 'u' : 'd'" />
      <rect :x="x(i) - bw / 2" :width="bw" :y="y(Math.max(b.open, b.close))"
            :height="Math.max(1, Math.abs(y(b.open) - y(b.close)))" :class="b.close >= b.open ? 'u' : 'd'" />
    </g>
    <polyline v-if="vwapPts" :points="vwapPts" class="vwap" />
    <g v-for="s in markers" :key="s.id">
      <path :d="s.side === 'long' ? tri(s.i, s.price, -1) : tri(s.i, s.price, 1)" :class="s.side === 'long' ? 'mu' : 'md'" />
    </g>
    <g v-if="fill">
      <line :x1="x(fill.a)" :y1="y(trade.entry_price)" :x2="x(fill.b)" :y2="y(trade.exit_price)" class="hold" />
      <g v-for="m in fill.marks" :key="m.text">
        <circle :cx="m.x" :cy="m.y" r="6" class="fillmark" :class="m.cls" />
        <text :x="m.tx" :y="m.ty" class="filltext" :text-anchor="m.anchor">{{ m.text }}</text>
      </g>
    </g>
  </svg>
  <div v-else class="empty">{{ emptyText }}</div>
</template>

<script setup>
// 1 分 K 蠟燭圖 + VWAP（虛線為開盤區間），三角形是訊號位置。紅漲綠跌。
import { computed } from 'vue'

const props = defineProps({
  code: String, bars: { type: Array, default: () => [] }, orHigh: Number, orLow: Number,
  signals: { type: Array, default: () => [] },
  label: String, emptyText: { type: String, default: '今天還沒有 K 棒' },
  trade: Object,                        // 回測的一筆交易：標出進場、出場
  fullDay: Boolean,                     // 橫軸固定 09:00～13:30，沒成交的分鐘留空
})
const W = 640, H = 520, L = 26, R = 72, T = 14, B = 30
const VT = 410, PB = 385                // 成交量區的上緣、價格區的下緣

const lo = computed(() => Math.min(...props.bars.map((b) => b.low), props.orLow ?? Infinity))
const hi = computed(() => Math.max(...props.bars.map((b) => b.high), props.orHigh ?? -Infinity))
const pad = computed(() => (hi.value - lo.value) * 0.08 || 1)
const y = (v) => T + (PB - T) * (1 - (v - (lo.value - pad.value)) / (hi.value - lo.value + 2 * pad.value))
const OPEN = 9 * 60, MINUTES = 271       // 09:00～13:30
const minute = (b) => Number(b.start.slice(11, 13)) * 60 + Number(b.start.slice(14, 16))
const slots = computed(() => (props.fullDay ? MINUTES : Math.max(1, props.bars.length)))
const step = computed(() => (W - L - R) / slots.value)
const at = (slot) => L + step.value * (slot + 0.5)
const x = (i) => at(props.fullDay ? minute(props.bars[i]) - OPEN : i)
const maxVol = computed(() => Math.max(1, ...props.bars.map((b) => b.volume)))
const volH = (v) => ((H - B - VT) * v) / maxVol.value

const hm = (m) => `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`
const xTicks = computed(() => {
  if (props.fullDay) {
    const out = []
    for (let m = OPEN; m <= OPEN + 270; m += 30) out.push({ x: at(m - OPEN), text: hm(m), anchor: 'middle' })
    return out
  }
  const n = props.bars.length                        // 盤中：平均標 4 個時間，重複的不標
  const idx = [...new Set([0, Math.round((n - 1) / 3), Math.round(((n - 1) * 2) / 3), n - 1])]
  return idx.map((i, k) => ({ x: x(i), text: props.bars[i].start.slice(11, 16), anchor: k === 0 ? 'start' : i === n - 1 ? 'end' : 'middle' }))
})
const bw = computed(() => Math.max(1, step.value * 0.6))

const yTicks = computed(() => {
  const n = 4
  const out = []
  const digits = hi.value < 50 ? 2 : hi.value < 1000 ? 1 : 0          // 低價股一檔不到 0.1 元，要多顯示一位
  for (let k = 0; k <= n; k++) out.push(+(lo.value + ((hi.value - lo.value) * k) / n).toFixed(digits))
  return out
})

const vwapPts = computed(() => {
  // 從 09:00 起依典型價累積
  let pv = 0
  let v = 0
  const pts = []
  props.bars.forEach((b, i) => {
    if (b.start.slice(11, 16) < '09:00') return
    pv += ((b.high + b.low + b.close) / 3) * b.volume
    v += b.volume
    if (v > 0) pts.push(`${x(i).toFixed(1)},${y(pv / v).toFixed(1)}`)
  })
  return pts.length > 1 ? pts.join(' ') : ''
})

const markers = computed(() => props.signals.map((s) => {
  const t = s.ts.slice(0, 16)
  let i = props.bars.findIndex((b) => b.start.slice(0, 16) >= t)
  if (i < 0) i = props.bars.length - 1
  return { id: s.id, i, price: s.price, side: s.side }
}))

const barAt = (ts) => {
  const i = props.bars.findIndex((b) => b.start.slice(0, 16) >= ts.slice(0, 16))
  return i < 0 ? props.bars.length - 1 : i
}
const fill = computed(() => {
  const t = props.trade
  if (!t || !props.bars.length) return null
  const a = barAt(t.entry_ts), b = barAt(t.exit_ts)
  const above = t.entry_price >= t.exit_price          // 價位高的標在上面、低的標在下面，文字不會疊在一起
  const mark = (i, price, text, cls, up) => {
    const right = x(i) > W * 0.6
    return { x: x(i), y: y(price), text, cls, anchor: right ? 'end' : 'start', tx: x(i) + (right ? -10 : 10),
      ty: Math.max(T + 18, Math.min(PB - 4, y(price) + (up ? -12 : 24))) }
  }
  return { a, b, marks: [mark(a, t.entry_price, `${t.side === 'long' ? '買進' : '放空'} ${t.entry_price}`, 'in', above),
    mark(b, t.exit_price, `${t.side === 'long' ? '賣出' : '回補'} ${t.exit_price}`, 'out', !above)] }
})

function tri(i, price, dir) {
  const cx = x(i)
  const cy = y(price) + dir * 10
  return `M${cx},${cy} l-5,${dir * 8} l10,0 z`
}
</script>

<style scoped>
.chart { width: 100%; height: auto; display: block; }
.grid { stroke: #1d2127; stroke-width: 1; }
.axis { fill: #8b939e; font-size: 17px; }
.vol { opacity: .55; }
.u { stroke: var(--up); fill: var(--up); }
.d { stroke: var(--down); fill: var(--down); }
.vwap { fill: none; stroke: #f6ad55; stroke-width: 1.5; }
.or { stroke: #8b939e; stroke-dasharray: 4 4; }
.mu { fill: var(--up); }
.md { fill: var(--down); }
.hold { stroke: var(--text); stroke-width: 1.5; stroke-dasharray: 5 4; }
.fillmark { stroke: #000; stroke-width: 2; }
.fillmark.in { fill: var(--text); }
.fillmark.out { fill: var(--accent); }
.filltext { fill: var(--text); font-size: 21px; font-weight: 600; paint-order: stroke; stroke: #0d0f12; stroke-width: 5px; }
</style>
