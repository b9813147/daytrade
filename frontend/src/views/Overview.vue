<template>
  <ParticleField :pnl="pnl.total" :energy="energy" />
  <div class="page over">
    <section class="hero">
      <div class="muted small">今日損益　元</div>
      <div class="big num" :class="pnlClass(pnl.total)">{{ money(pnl.total) }}</div>
      <div class="small">
        <span class="muted">已實現</span> <span class="num" :class="pnlClass(pnl.realized)">{{ money(pnl.realized) }}</span>
        　<span class="muted">未實現</span> <span class="num" :class="pnlClass(pnl.unrealized)">{{ money(pnl.unrealized) }}</span>
        　<span class="muted">成本</span> <span class="num">{{ money(pnl.costs, false) }}</span>
      </div>
      <div class="state small">
        <span class="badge">{{ s?.phase_label || '—' }}</span>
        <span class="badge" :class="stateBadge">{{ stateText }}</span>
        <span v-if="s?.risk?.state_reason" class="muted">{{ s.risk.state_reason }}</span>
      </div>
      <div v-if="blocks.length" class="small warn-text">只出不進：{{ blocks.join('、') }}</div>
    </section>

    <section class="funnel">
      <div v-for="f in funnelRows" :key="f.label" class="frow">
        <span>{{ f.label }}</span><span class="num">{{ f.value }}</span>
      </div>
      <div v-if="near.length" class="small muted near">
        接近條件：<span v-for="n in near" :key="n.code">{{ n.code }} {{ Math.round(n.progress * 100) }}%　</span>
      </div>
    </section>

    <section class="positions">
      <div v-for="p in positions" :key="p.code" class="pos">
        <router-link :to="`/symbols/${p.code}`">{{ p.code }}</router-link>
        <span :class="p.side === 'long' ? 'up' : 'down'">{{ p.side === 'long' ? '多' : '空' }}</span>
        <span class="num muted">{{ p.qty }} 張 @ {{ p.avg_price }}</span>
        <span class="num" :class="pnlClass(p.unrealized)">{{ money(p.unrealized) }}</span>
      </div>
    </section>

    <section class="events">
      <div v-for="e in events" :key="e.seq" class="ev small" :class="e.level">
        <span class="num muted">{{ hhmm(e.ts) }}</span>
        <span>{{ e.message || e.kind }}</span>
      </div>
      <div v-if="!events.length" class="empty">還沒有事件</div>
    </section>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import ParticleField from '../components/ParticleField.vue'
import { hhmm, money, pnlClass, state } from '../store.js'

const s = computed(() => state.status)
const pnl = computed(() => s.value?.pnl || { total: 0, realized: 0, unrealized: 0, costs: 0 })
const f = computed(() => s.value?.funnel || {})
const funnelRows = computed(() => [
  { label: '監控', value: f.value.monitored ?? 0 },
  { label: '接近條件', value: f.value.near ?? 0 },
  { label: '訊號', value: f.value.signals ?? 0 },
  { label: '持倉', value: f.value.positions ?? 0 },
])
const near = computed(() => f.value.near_codes || [])
const positions = computed(() => s.value?.positions || [])
const events = computed(() => state.events.slice(0, 8))
const energy = computed(() => Math.min(1, ((f.value.signals || 0) + 2 * (f.value.positions || 0)) / 12 + 0.2))
const blocks = computed(() => Object.values(s.value?.risk?.blocks || {}))
const stateText = computed(() => ({ normal: '正常', exit_only: '只出不進', flatten: '平倉中', halted: '已停止' })[s.value?.risk?.state] || '—')
const stateBadge = computed(() => ({ normal: 'ok', exit_only: 'warn', flatten: 'warn', halted: 'bad' })[s.value?.risk?.state] || '')
</script>

<style scoped>
.over { position: relative; z-index: 1; }
.hero { padding: 10px 0 18px; }
.big { font-size: 46px; font-weight: 300; letter-spacing: .5px; margin: 4px 0; color: var(--text); }
.state { display: flex; gap: 8px; align-items: center; margin-top: 10px; flex-wrap: wrap; }
.warn-text { color: var(--warn); margin-top: 6px; }
.funnel { margin: 18px 0; }
.frow { display: flex; gap: 12px; align-items: baseline; padding: 22px 0 8px; font-size: 16px;
  border-bottom: 1px solid rgba(255,255,255,.12); }
.frow .num { font-size: 17px; }
.near { margin-top: 8px; }
.positions { margin: 18px 0; }
.pos { display: grid; grid-template-columns: 1fr auto auto auto; gap: 10px; padding: 8px 0; font-size: 15px;
  font-weight: 600; text-shadow: 0 1px 4px #000; }
.events { margin-top: 12px; background: rgba(0,0,0,.55); border-radius: 12px; padding: 4px 0; }
.ev { display: flex; gap: 10px; padding: 6px 4px; line-height: 1.45; }
.ev.warning { color: var(--warn); }
.ev.urgent { color: var(--danger); }
</style>
