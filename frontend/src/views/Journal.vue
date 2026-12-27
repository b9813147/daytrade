<template>
  <div class="page">
    <p class="small sim">模擬日誌：只記錄你的判斷，<strong>不會送出任何委託</strong>。用按下當時的買賣價成交，記錄後不能修改或刪除。</p>
    <p v-if="loadError" class="error">{{ loadError }}</p>

    <h2>記一筆</h2>
    <div class="card form">
      <div class="seg">
        <button v-for="f in quick" :key="f.code" :class="{ on: code === f.code }" @click="pick(f.code)">{{ f.name }}</button>
        <button :class="{ on: isStock }" @click="pick('')">個股</button>
      </div>
      <label v-if="isStock">股票代號
        <input v-model.trim="stockCode" list="jn-codes" inputmode="numeric" placeholder="例如 2330" />
        <datalist id="jn-codes"><option v-for="w in opt?.watchlist || []" :key="w.code" :value="w.code">{{ w.note }}</option></datalist>
      </label>
      <div class="quote" aria-live="polite">
        <template v-if="quote">
          <div class="row"><strong>{{ quote.name }}</strong>
            <span class="small muted num">{{ quote.today ? `成交 ${quote.last}` : '今天還沒有報價' }}</span></div>
          <div class="row num">
            <span>買價 <b>{{ quote.bid ?? '—' }}</b></span><span>賣價 <b>{{ quote.ask ?? '—' }}</b></span>
          </div>
          <div class="small muted">{{ unitText }}<template v-if="!quote.can_enter">・現在不能進場（{{ hoursText }}）</template></div>
          <div v-if="quote.day_trade !== 'Yes'" class="small warn-text">{{ quote.day_trade === 'No' ? '今天不能當沖' : '只能做多，不能放空' }}</div>
        </template>
        <span v-else class="small" :class="'muted'">{{ quoteError || (active ? '查詢報價中…' : '輸入股票代號後會顯示報價') }}</span>
      </div>
      <div class="two">
        <label>數量（{{ isStock ? '張' : '口' }}）<input v-model.number="qty" inputmode="numeric" /></label>
        <label>停損 %（可空白）<input v-model="stopPct" inputmode="decimal" placeholder="例如 1" /></label>
      </div>
      <div class="seg side">
        <button :class="{ on: side === 'short' }" class="down" @click="setSide('short')">做空</button>
        <button :class="{ on: side === 'long' }" class="up" @click="setSide('long')">做多</button>
      </div>
      <div>
        <div class="small muted lab">進場理由（必選）</div>
        <div class="chips">
          <button v-for="r in opt?.reasons[side] || []" :key="r" class="chip" :class="{ on: reason === r }"
                  :aria-pressed="reason === r" @click="reason = r">{{ r }}</button>
        </div>
      </div>
      <label>備註（可空白）<input v-model="note" maxlength="200" placeholder="當下看到什麼、為什麼進場" /></label>
      <p v-if="openError" class="error">{{ openError }}</p>
      <button class="btn primary wide" :disabled="!canSubmit" @click="submit">
        {{ busy ? '記錄中…' : `記錄${side === 'short' ? '做空' : '做多'}` }}
      </button>
    </div>

    <h2>還沒平倉（{{ open.length }}）</h2>
    <div class="card list">
      <div v-for="t in open" :key="t.id" class="item pos">
        <div>
          <strong>{{ t.name }}</strong> <span class="small muted">{{ t.code }}</span>
          <span :class="t.side === 'long' ? 'up' : 'down'">　{{ sideText(t) }} {{ t.qty }} {{ t.kind === 'stock' ? '張' : '口' }}</span>
          <div class="small muted num">{{ hhmm(t.entry_ts) }} 進 {{ t.entry_price }}→{{ t.now ?? '—' }}<template v-if="t.stop">・停損 {{ t.stop }}</template></div>
          <div class="small muted">{{ t.reason }}<template v-if="t.note">・{{ t.note }}</template></div>
        </div>
        <span class="num" :class="pnlClass(t.net_now)">{{ money(t.net_now) }}</span>
        <button class="btn" :disabled="closing === t.id" @click="closeTrade(t)">平倉</button>
      </div>
      <div v-if="!open.length" class="empty">目前沒有</div>
      <p v-if="closeError" class="error">{{ closeError }}</p>
    </div>
    <p class="small muted">損益已經扣掉手續費、稅和買賣價差。沒平倉的，個股 13:23、期貨 13:28 會自動平倉。</p>

    <h2>成績</h2>
    <div class="card">
      <div class="row"><span>累積筆數</span><span class="num">{{ st.trades || 0 }} / {{ st.target || 100 }}</span></div>
      <div class="bar" role="progressbar" :aria-valuenow="st.trades || 0" aria-valuemin="0" :aria-valuemax="st.target || 100"><i :style="{ width: progress }" /></div>
      <p class="verdict" :class="V.cls"><strong>{{ V.title }}</strong><br /><span class="small">{{ V.text }}</span></p>
    </div>
    <template v-if="st.trades">
      <div class="grid">
        <div v-for="c in cards" :key="c.label" class="card stat"><div class="muted small">{{ c.label }}</div><div class="num v" :class="c.cls">{{ c.value }}</div></div>
      </div>
      <div class="card">
        <div class="seg small tabs2">
          <button v-for="(l, k) in GROUPS" :key="k" :class="{ on: group === k }" @click="group = k">{{ l }}</button>
        </div>
        <table>
          <thead><tr><th>{{ GROUPS[group] }}</th><th class="r">筆數</th><th class="r">勝率</th><th class="r">每筆</th><th class="r">淨損益</th></tr></thead>
          <tbody>
            <tr v-for="r in st[group]" :key="r.key" :class="{ few: r.trades < 20 }">
              <td>{{ r.key }}</td><td class="r num">{{ r.trades }}</td><td class="r num">{{ Math.round(r.win_rate * 100) }}%</td>
              <td class="r num">{{ pct(r.avg_pct) }}</td><td class="r num" :class="pnlClass(r.net)">{{ money(r.net) }}</td>
            </tr>
          </tbody>
        </table>
        <p class="small muted">淡色的不到 20 筆，好壞多半是運氣，先不要當真。</p>
      </div>
    </template>

    <h2>紀錄</h2>
    <div class="card list">
      <div v-for="t in shown" :key="t.id" class="item">
        <div>
          <strong>{{ t.name }}</strong><span :class="t.side === 'long' ? 'up' : 'down'">　{{ sideText(t) }} {{ t.qty }}</span>
          <div class="small muted num">{{ t.trade_date.slice(5) }} {{ hhmm(t.entry_ts) }}　{{ t.entry_price }}→{{ t.exit_price }}</div>
          <div class="small muted">{{ t.reason }}・{{ t.exit_reason }}<template v-if="t.note">・{{ t.note }}</template></div>
        </div>
        <span class="num" :class="pnlClass(t.net)">{{ money(t.net) }}</span>
      </div>
      <div v-if="!history.length" class="empty">還沒有紀錄。盤中有想進場的想法時，在上面記一筆</div>
      <button v-if="history.length > shown.length" class="btn wide" @click="limit += 30">顯示更多</button>
    </div>

    <details class="card">
      <summary>手續費設定</summary>
      <p class="small muted">填你實際的費用，成績才會準。只影響之後平倉的紀錄。個股手續費折扣目前是 {{ opt ? +(opt.fee_discount * 10).toFixed(2) : '—' }} 折，在 settings.yaml 的 fee_discount 修改。</p>
      <div class="two form">
        <label v-for="(f, k) in opt?.futures || {}" :key="k">{{ f.name }} 單邊（元／口）<input v-model="fees[k]" inputmode="decimal" /></label>
      </div>
      <p v-if="feeMsg" class="small" :class="feeErr ? 'error' : 'ok'">{{ feeMsg }}</p>
      <button class="btn wide" @click="saveFees">儲存手續費</button>
    </details>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api, hhmm, money, pnlClass } from '../store.js'

const GROUPS = { by_reason: '理由', by_hour: '時段', by_side: '方向', by_kind: '商品', by_exit: '出場' }
const VERDICTS = {
  start: { title: '還沒開始', text: '至少記 100 筆，才看得出你的判斷有沒有優勢。' },
  collecting: { title: '還在累積', text: '現在的賺賠多半是運氣，滿 100 筆再下結論。' },
  promising: { title: '看起來有優勢', cls: 'good', text: '扣成本後有賺、拿掉最好的 3 天還是賺，而且不太像運氣。可以考慮用最小部位試，但仍可能賠錢。' },
  unclear: { title: '有賺，但還不能確定', cls: 'mid', text: '可能只靠少數幾天，或還在運氣範圍內。繼續記錄，先不要用真錢。' },
  losing: { title: '目前是賠的', cls: 'bad', text: '扣成本後賠錢，不要用真錢做。看看下面哪個理由或時段賠最多，先停掉它。' },
}

const opt = ref(null)
const open = ref([])
const history = ref([])
const st = ref({})
const loadError = ref('')

async function load() {
  try {
    const d = await api('/api/journal')
    open.value = d.open
    history.value = d.history
    st.value = d.stats
    loadError.value = ''
  } catch (e) { loadError.value = e.message }
}

// ---- 記一筆 ----
const code = ref('TMF')                 // 空字串 = 個股
const stockCode = ref('')
const isStock = computed(() => code.value === '')
const active = computed(() => (isStock.value ? (/^[0-9A-Za-z]{4,6}$/.test(stockCode.value) ? stockCode.value.toUpperCase() : '') : code.value))
const quick = computed(() => Object.entries(opt.value?.futures || {}).map(([k, f]) => ({ code: k, name: f.name })))
const side = ref('short')
const reason = ref('')
const note = ref('')
const qty = ref(1)
const stopPct = ref('')
const busy = ref(false)
const openError = ref('')
const quote = ref(null)
const quoteError = ref('')

function pick(c) { code.value = c; openError.value = '' }
function setSide(s) { if (side.value !== s) { side.value = s; reason.value = '' } }

const hoursText = computed(() => { const h = opt.value?.hours?.[quote.value?.kind]; return h ? `交易日 ${h[0]}～${h[1]}` : '' })
const unitText = computed(() => {
  const q = quote.value
  if (!q?.last) return ''
  return `${q.kind === 'stock' ? '1 張' : '1 口'}約 ${money(q.last * q.multiplier, false)} 元，跳 1 ${q.kind === 'stock' ? '元' : '點'} = ${money(q.multiplier, false)} 元`
})
const canSubmit = computed(() => !busy.value && !!active.value && !!reason.value && Number.isInteger(qty.value)
  && qty.value >= 1 && qty.value <= (opt.value?.max_qty || 10) && !!quote.value?.can_enter)

async function loadQuote() {
  const c = active.value
  if (!c || document.hidden) return
  try {
    const q = await api(`/api/journal/quote/${encodeURIComponent(c)}`)
    if (c === active.value) { quote.value = q; quoteError.value = '' }
  } catch (e) {
    if (c === active.value) { quote.value = null; quoteError.value = e.message }
  }
}
let debounce
watch(active, () => {
  quote.value = null
  quoteError.value = ''
  clearTimeout(debounce)
  debounce = setTimeout(loadQuote, 300)
})

async function submit() {
  busy.value = true
  openError.value = ''
  try {
    const s = String(stopPct.value).trim()
    if (s && Number.isNaN(Number(s))) throw new Error('停損要填數字')
    await api('/api/journal', { method: 'POST', body: { code: active.value, side: side.value, qty: qty.value,
      reason: reason.value, note: note.value, stop_pct: s ? Number(s) : null } })
    reason.value = ''
    note.value = ''
    await load()
  } catch (e) { openError.value = e.message } finally { busy.value = false }
}

// ---- 平倉 ----
const closing = ref(null)
const closeError = ref('')
async function closeTrade(t) {
  closing.value = t.id
  closeError.value = ''
  try {
    await api(`/api/journal/${t.id}/close`, { method: 'POST' })
    await load()
  } catch (e) { closeError.value = e.message } finally { closing.value = null }
}
const sideText = (t) => (t.side === 'long' ? '多' : '空')

// ---- 成績 ----
const group = ref('by_reason')
const limit = ref(30)
const shown = computed(() => history.value.slice(0, limit.value))
const pct = (x) => (x == null ? '—' : `${x > 0 ? '+' : ''}${x.toFixed(2)}%`)
const V = computed(() => ({ cls: '', ...(VERDICTS[st.value.verdict] || VERDICTS.start) }))
const progress = computed(() => `${Math.min(100, ((st.value.trades || 0) / (st.value.target || 100)) * 100)}%`)
const cards = computed(() => {
  const s = st.value
  return [
    { label: '淨損益', value: money(s.net), cls: pnlClass(s.net) },
    { label: '扣成本前', value: money(s.gross), cls: pnlClass(s.gross) },
    { label: '總成本', value: money(s.costs, false) },
    { label: '勝率', value: `${Math.round(s.win_rate * 100)}%` },
    { label: '每筆平均', value: pct(s.avg_pct), cls: pnlClass(s.avg_pct) },
    { label: '每筆可能範圍', value: s.range90 ? `${pct(s.range90[0])}～${pct(s.range90[1])}` : '滿 5 天才算', cls: 'sm' },
    { label: '拿掉最好 3 天', value: money(s.without_best3), cls: pnlClass(s.without_best3) },
    { label: '最慘一筆', value: money(s.worst), cls: pnlClass(s.worst) },
    { label: '獲利因子', value: s.profit_factor ?? '—' },
  ]
})

// ---- 手續費 ----
const fees = reactive({})
const feeMsg = ref('')
const feeErr = ref(false)
async function saveFees() {
  try {
    Object.assign(fees, await api('/api/journal/fees', { method: 'PUT', body: { values: { ...fees } } }))
    feeMsg.value = '已儲存'
    feeErr.value = false
  } catch (e) { feeMsg.value = e.message; feeErr.value = true }
}

let t1, t2
onMounted(async () => {
  load()
  try { opt.value = await api('/api/journal/options'); Object.assign(fees, opt.value.fees) } catch (e) { loadError.value = e.message }
  loadQuote()
  t1 = setInterval(() => { if (open.value.length && !document.hidden) load() }, 5000)
  t2 = setInterval(loadQuote, 3000)
})
onBeforeUnmount(() => { clearInterval(t1); clearInterval(t2); clearTimeout(debounce) })
</script>

<style scoped>
.sim { border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px; color: var(--muted); line-height: 1.6; margin: 4px 0 0; }
.sim strong { color: var(--text); }
.form { display: flex; flex-direction: column; gap: 12px; }
.form label { display: flex; flex-direction: column; gap: 4px; font-size: 13px; color: var(--muted); }
.two { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.seg { display: flex; border: 1px solid var(--line); border-radius: 10px; overflow: hidden; }
.seg button { flex: 1; min-height: 44px; background: none; border: none; color: var(--muted); padding: 8px 6px; font-size: 14px; }
.seg button.on { background: #1a2027; color: var(--text); font-weight: 600; }
.side button { font-size: 16px; }
.side button.on.up { color: var(--up); }
.side button.on.down { color: var(--down); }
.quote { background: #000; border: 1px solid var(--line); border-radius: 10px; padding: 10px 12px; min-height: 88px; display: flex; flex-direction: column; justify-content: center; gap: 4px; }
.quote b { font-size: 20px; }
.lab { margin-bottom: 6px; }
.chips { display: flex; flex-wrap: wrap; gap: 8px; }
.chip { border: 1px solid var(--line); background: none; border-radius: 999px; padding: 9px 13px; font-size: 14px; color: var(--muted); }
.chip.on { border-color: var(--accent); color: var(--accent); }
.wide { width: 100%; min-height: 46px; }
.pos { display: grid !important; grid-template-columns: 1fr auto auto; }
.bar { height: 6px; background: var(--line); border-radius: 3px; margin: 10px 0 12px; overflow: hidden; }
.bar i { display: block; height: 100%; background: var(--accent); }
.verdict { margin: 0; line-height: 1.6; }
.verdict.good strong { color: var(--accent); }
.verdict.mid strong, .warn-text { color: var(--warn); }
.verdict.bad strong { color: var(--danger); }
.grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 10px; }
.stat { margin: 0; padding: 10px; }
.stat .v { font-size: 16px; margin-top: 4px; }
.stat .v.sm { font-size: 12px; }
.tabs2 { margin-bottom: 8px; }
.tabs2 button { font-size: 13px; }
tr.few td { opacity: .5; }
.ok { color: var(--accent); }
summary { cursor: pointer; padding: 4px 0; }
</style>
