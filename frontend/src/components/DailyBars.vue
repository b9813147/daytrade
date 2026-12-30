<template>
  <div>
    <div class="row read" aria-live="polite">
      <span class="small muted">{{ cur ? `${cur.trade_date}・${cur.trades ? `${cur.trades} 筆` : '沒有交易'}` : '' }}</span>
      <span class="num v" :class="pnlClass(cur?.net)">{{ money(cur?.net) }}</span>
    </div>
    <svg ref="svg" :viewBox="`0 0 ${W} ${H}`" class="chart" role="img" tabindex="0"
         :aria-label="`每日淨損益，${daily.length} 天。左右鍵可逐日查看`"
         @pointerdown="move" @pointermove="move" @pointerleave="at = null"
         @keydown.left.prevent="key(-1)" @keydown.right.prevent="key(1)">
      <g v-for="t in ticks" :key="t">
        <line :x1="L" :x2="W - R" :y1="y(t)" :y2="y(t)" :class="t === 0 ? 'zero' : 'grid'" />
        <text :x="W - R + 6" :y="y(t) + 6" class="axis">{{ moneyLabel(t) }}</text>
      </g>
      <rect v-if="at != null" :x="L + slot * at" :width="slot" :y="T" :height="H - T - B" class="hover" />
      <line v-if="splitX != null" :x1="splitX" :x2="splitX" :y1="T" :y2="H - B" class="split" />
      <g v-for="(d, i) in daily" :key="d.trade_date">
        <rect v-if="d.net" :x="x(i) - bw / 2" :width="bw" :y="Math.min(y(d.net), y(0))" :height="Math.max(2, Math.abs(y(d.net) - y(0)))"
              :rx="Math.min(4, bw / 4)" :class="d.net > 0 ? 'u' : 'd'" />
        <text v-if="showValues" :x="x(i)" :y="d.net < 0 ? y(d.net) + 22 : y(d.net) - 8" class="val" text-anchor="middle">{{ d.trades ? money(d.net) : '沒交易' }}</text>
      </g>
      <text v-for="i in dateIdx" :key="'x' + i" :x="x(i)" :y="H - 6" class="axis" text-anchor="middle">{{ shortDate(daily[i].trade_date) }}</text>
    </svg>
  </div>
</template>

<script setup>
// 每日淨損益長條圖：紅賺綠賠。daily = [{ trade_date, net, trades }]
import { computed, ref, watch } from 'vue'
import { moneyLabel, moneyTicks, pickIndexes, shortDate } from '../chart.js'
import { money, pnlClass } from '../store.js'

const props = defineProps({ daily: { type: Array, default: () => [] }, split: String })
const W = 640, H = 360, L = 26, R = 78, T = 26, B = 34
const svg = ref(null)
const at = ref(null)
watch(() => props.daily, () => { at.value = null })

const cur = computed(() => props.daily[at.value ?? props.daily.length - 1])
const showValues = computed(() => props.daily.length <= 7)              // 天數多時只靠點選，避免數字擠在一起
const ticks = computed(() => moneyTicks(props.daily.map((d) => d.net)))
const y = (v) => {
  const a = ticks.value[0], b = ticks.value[ticks.value.length - 1]
  return T + (H - T - B) * (1 - (v - a) / (b - a || 1))
}
const slot = computed(() => (W - L - R) / Math.max(1, props.daily.length))
const bw = computed(() => Math.max(1.5, Math.min(44, slot.value * 0.7)))
const x = (i) => L + slot.value * (i + 0.5)
const dateIdx = computed(() => pickIndexes(props.daily.length, 7))
const splitX = computed(() => {
  if (!props.split) return null
  const i = props.daily.findIndex((d) => d.trade_date > props.split)
  return i <= 0 ? null : L + slot.value * i
})

function move(e) {
  const r = svg.value.getBoundingClientRect()
  const i = Math.floor((((e.clientX - r.left) / r.width) * W - L) / slot.value)
  at.value = Math.max(0, Math.min(props.daily.length - 1, i))
}
function key(d) {
  at.value = Math.max(0, Math.min(props.daily.length - 1, (at.value ?? props.daily.length - 1) + d))
}
</script>

<style scoped>
.read { min-height: 28px; margin-bottom: 4px; }
.v { font-size: 20px; }
.chart { width: 100%; height: auto; display: block; touch-action: pan-y; outline-offset: 4px; }
.grid { stroke: #1d2127; }
.zero { stroke: #4a525c; }
.axis { fill: #8b939e; font-size: 18px; }
.val { fill: var(--text); font-size: 18px; font-weight: 600; paint-order: stroke; stroke: var(--panel); stroke-width: 5px; }
.hover { fill: #fff; opacity: .06; }
.u { fill: var(--up); }
.d { fill: var(--down); }
.split { stroke: var(--warn); stroke-dasharray: 4 4; opacity: .7; }
</style>
