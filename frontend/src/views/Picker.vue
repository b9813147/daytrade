<template>
  <div class="page">
    <div class="row">
      <router-link to="/symbols" class="small muted back">‹ 監控清單（{{ codes.size }} 檔）</router-link>
      <div class="seg">
        <button :class="{ on: tab === 'screen' }" @click="tab = 'screen'">做空選股</button>
        <button :class="{ on: tab === 'rank' }" @click="tab = 'rank'">每日排行</button>
        <button :class="{ on: tab === 'config' }" @click="tab = 'config'">條件<span v-if="cfg?.changed.length" class="dot" /></button>
      </div>
    </div>
    <p v-if="wlError" class="error">{{ wlError }}</p>
    <p v-if="wlMsg" class="small ok" role="status">{{ wlMsg }}</p>

    <!-- ===== 做空選股 ===== -->
    <template v-if="tab === 'screen'">
      <div class="card form">
        <p class="small muted">
          用盤後證交所資料（上市股、今天可當沖）找做空候選；前三種的條件跟 stocksell 一樣。每天第一次執行要下載約一個月的資料（約 2～5 分鐘），之後很快。
          下午 4 點半前用的是前一個交易日的資料。
        </p>
        <div class="kinds">
          <label v-for="(label, k) in KINDS" :key="k" class="check"><input v-model="kinds" type="checkbox" :value="k" /> {{ label }}</label>
        </div>
        <details class="small muted">
          <summary>各類型的條件</summary>
          <p><b>弱勢型</b>：五項各 1 分，至少 {{ v.min_conditions }} 項——外資連續賣超、反彈無法突破前高、下跌放量反彈量縮、跌破 5 日與 10 日均線、尖點爆量長上影線；只看近 {{ v.amplitude_days }} 日平均振幅 ≥ {{ pct(v.min_avg_amplitude_pct) }}。回測顯示這五項本身沒有預測隔日當沖報酬的能力，請當參考。</p>
          <p><b>摸頭型</b>：五項各 1 分，至少 {{ v.top_min_conditions }} 項——漲多、乖離大（高於 MA10）、近幾日爆量長上影線、從高點回落、最近一日收黑<template v-if="v.top_require_extended">；必須漲多或乖離大</template>。回測中隔日開盤直接空、搭配停損，超過一半被停損，較適合等盤中反轉確認再進場。</p>
          <p><b>尾盤爆量型</b>：不看上面兩型的條件，只看當天成交量 ≥ {{ lots(v.min_volume_lots) }}、13:30 收盤量 > 全天 {{ pct(v.min_closing_volume_ratio) }}、收盤那一盤拉抬 > {{ pct(v.closing_auction_min_gain_pct) }}<template v-if="v.close_require_trust_buy">、當天投信買超</template>；依收盤量占比排序。需要永豐的 1 分 K。</p>
          <p><b>收黑上漲型</b>：全部符合才列出——收黑 K（收盤 &lt; 開盤）但仍高於昨收、上影線（最高比收盤高）{{ pct(v.black_shadow_min_pct) }}～{{ pct(v.black_shadow_max_pct) }}、當天量是前一天的 {{ v.black_volume_ratio_min }}～{{ v.black_volume_ratio_max }} 倍、成交量 > {{ Number(v.black_min_volume_lots || 0).toLocaleString() }} 張；依成交量排序。用預設條件回測，隔日開盤空、收盤補，2024、2025 扣成本後每筆平均都賠約 0.5%，請當觀察用。</p>
          <p>數字都可以在「條件」分頁修改。</p>
        </details>
        <label class="check"><input v-model="volumeFilters" type="checkbox" /> 弱勢型／摸頭型加上量能條件（當天 ≥ {{ lots(v.min_volume_lots) }}＋尾盤爆量）</label>
        <div class="mode">
          <label class="check"><input v-model="mode" type="radio" value="trade" /> 我要做空的交易日</label>
          <label class="check"><input v-model="mode" type="radio" value="data" /> 資料日</label>
        </div>
        <label>日期（空白 = 最新）<input v-model="day" type="date" /></label>
        <p v-if="screenError" class="error">{{ screenError }}</p>
        <button class="btn primary wide" :disabled="running || !kinds.length" @click="runScreen">
          {{ running ? `選股中…（${elapsed} 秒）` : '執行選股' }}
        </button>
      </div>

      <div v-for="(msg, k) in job?.errors || {}" :key="k" class="error">{{ KINDS[k] }}：{{ msg }}</div>
      <button v-if="withPicks.length > 1" class="btn primary wide all" :disabled="bulk || !missing(allPicks).length" @click="addAll(allPicks)">
        {{ missing(allPicks).length ? `全部類型一次加入（${missing(allPicks).length} 檔）` : '✓ 全部類型都已加入' }}
      </button>
      <template v-for="r in job?.results || []" :key="r.kind">
        <div class="row head">
          <h2>{{ r.kind_label }}（{{ r.picks.length }} 檔）
            <span class="small muted">資料日 {{ r.as_of }}<template v-if="r.trade_date">・給 {{ r.trade_date }} 做空</template></span>
          </h2>
          <AddAllButton :list="picksOf(r)" />
        </div>
        <div class="card list">
          <div v-for="p in r.picks" :key="p.symbol" class="pick">
            <div class="row">
              <div>
                <strong>{{ p.symbol }}</strong> {{ p.name }}
                <span class="badge" :class="p.score >= 4 ? 'warn' : ''">{{ p.score }} 分</span>
                <div class="small muted num">
                  收 {{ p.close }}・一張 {{ money(p.lot_value, false) }}
                  ・振幅 {{ (p.avg_amplitude * 100).toFixed(1) }}%
                  <span v-if="p.lot_value > capital" class="warn-text">・超過投入資金</span>
                </div>
              </div>
              <AddButton :code="p.symbol" :name="p.name" />
            </div>
            <details class="small">
              <summary class="muted">條件</summary>
              <div v-for="(ok, key) in p.conditions" :key="key" class="cond">
                <span :class="ok ? 'yes' : 'no'">{{ ok ? '✓' : '✗' }}</span> {{ r.labels[key] || key }}
                <span class="muted">{{ p.details[key] }}</span>
              </div>
            </details>
          </div>
          <div v-if="!r.picks.length" class="empty">這次沒有符合條件的股票</div>
        </div>
      </template>
    </template>

    <!-- ===== 條件設定 ===== -->
    <template v-else-if="tab === 'config'">
      <p class="small muted">只影響選股建議，不影響實盤交易。黃色是跟 settings.yaml 預設值不同的項目。</p>
      <p v-if="cfgError" class="error">{{ cfgError }}</p>
      <p v-if="cfgMsg" class="small ok">{{ cfgMsg }}</p>
      <template v-for="(list, group) in groups" :key="group">
        <h2>{{ group }}</h2>
        <div class="card list">
          <label v-for="f in list" :key="f.key" class="item field" :class="{ changed: isChanged(f) }">
            <span>{{ f.label }}<span class="small muted"><br />預設 {{ show(f, f.default) }}</span></span>
            <select v-if="f.unit === 'bool'" v-model="draft[f.key]">
              <option :value="true">是</option>
              <option :value="false">否</option>
            </select>
            <span v-else class="inp">
              <input v-model="draft[f.key]" inputmode="decimal" />
              <span class="small muted">{{ UNITS[f.unit] }}</span>
            </span>
          </label>
        </div>
      </template>
      <div class="row foot">
        <button class="btn" :disabled="savingCfg" @click="resetCfg">全部還原預設</button>
        <button class="btn primary" :disabled="savingCfg || !dirty" @click="saveCfg">{{ savingCfg ? '儲存中…' : '儲存' }}</button>
      </div>
    </template>

    <!-- ===== 每日排行（stocksell 的 daily_picker）===== -->
    <template v-else>
      <div class="card form">
        <p class="small muted">
          前一交易日的上市、上櫃個股，依流動性 {{ pct(v.rank_liquidity_weight) }}、振幅 {{ pct(v.rank_volatility_weight) }}、漲跌幅 {{ pct(v.rank_momentum_weight) }}（大漲大跌都算，因為多空都做）的百分位加權打分。權重在「條件」分頁修改。
        </p>
        <div class="two">
          <label>最低成交值（億）<input v-model.number="minValueYi" inputmode="decimal" /></label>
          <label>一張金額上限（萬，空白不限）<input v-model.number="maxLotWan" inputmode="numeric" /></label>
        </div>
        <label class="check"><input v-model="eligibleOnly" type="checkbox" /> 只看今天可以當沖的股票</label>
        <p v-if="rankError" class="error">{{ rankError }}</p>
        <button class="btn primary wide" :disabled="ranking" @click="loadRank(false)">{{ ranking ? '載入中…' : '產生排行' }}</button>
      </div>
      <template v-if="rankData">
        <div class="row head">
          <h2>前 {{ rankData.items.length }} 名 <span class="small muted">資料日 {{ rankData.data_date }}・共 {{ rankData.total }} 檔</span></h2>
          <AddAllButton :list="rankData.items" />
        </div>
        <p v-for="e in rankData.errors" :key="e" class="error">{{ e }}</p>
        <div class="card list">
          <div v-for="(c, i) in rankData.items" :key="c.code" class="item">
            <div>
              <span class="muted num">{{ i + 1 }}.</span> <strong>{{ c.code }}</strong> {{ c.name }}
              <span class="small muted">{{ c.market }}</span>
              <span v-if="!c.day_trade" class="badge bad">不可當沖</span>
              <div class="small muted num">
                收 {{ c.close }} <span :class="pnlClass(c.change_pct)">{{ c.change_pct > 0 ? '+' : '' }}{{ c.change_pct }}%</span>
                ・振幅 {{ c.amplitude_pct }}%・{{ (c.value / 1e8).toFixed(1) }} 億・一張 {{ money(c.lot_value, false) }}
              </div>
            </div>
            <span class="num score">{{ c.score }}</span>
            <AddButton :code="c.code" :name="c.name" />
          </div>
          <div v-if="!rankData.items.length" class="empty">沒有符合條件的股票，試試放寬門檻</div>
        </div>
      </template>
    </template>
  </div>
</template>

<script setup>
import { computed, defineComponent, h, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { api, money, pnlClass } from '../store.js'

const KINDS = { weak: '弱勢型', top: '摸頭型', close: '尾盤爆量型', black: '收黑上漲型' }
const UNITS = { pct: '%', lots: '張', twd: '元', days: '天', x: '倍', n: '' }

// ---- 選股條件（存在後端，介面可改）----
const cfg = ref(null)
const draft = reactive({})
const cfgError = ref('')
const cfgMsg = ref('')
const savingCfg = ref(false)
const v = computed(() => Object.fromEntries((cfg.value?.fields || []).map((f) => [f.key, f.value])))
const groups = computed(() => {
  const g = {}
  for (const f of cfg.value?.fields || []) (g[f.group] ||= []).push(f)
  return g
})
const pct = (x) => (x == null ? '—' : `${+(x * 100).toFixed(2)}%`)
const lots = (x) => (x ? `${Number(x).toLocaleString()} 張` : '不限')
// 畫面上 pct 顯示成百分比，存回去要除以 100
const toView = (f, val) => (f.unit === 'pct' ? +(val * 100).toFixed(4) : val)
const fromView = (f, val) => (f.unit === 'pct' ? Number(val) / 100 : f.unit === 'bool' ? val : Number(val))
const show = (f, val) => (f.unit === 'bool' ? (val ? '是' : '否') : f.unit === 'pct' ? pct(val)
  : `${Number(val).toLocaleString()}${UNITS[f.unit] ? ' ' + UNITS[f.unit] : ''}`)
const isChanged = (f) => String(fromView(f, draft[f.key])) !== String(f.default)
const dirty = computed(() => (cfg.value?.fields || []).some((f) => String(fromView(f, draft[f.key])) !== String(f.value)))

function fillDraft() {
  for (const f of cfg.value?.fields || []) draft[f.key] = toView(f, f.value)
}
async function loadCfg() {
  try { cfg.value = await api('/api/screener/config'); fillDraft() } catch (e) { cfgError.value = e.message }
}
async function putCfg(body, msg) {
  savingCfg.value = true
  cfgError.value = ''
  cfgMsg.value = ''
  try {
    cfg.value = await api('/api/screener/config', { method: 'PUT', body })
    fillDraft()
    cfgMsg.value = msg
  } catch (e) { cfgError.value = e.message } finally { savingCfg.value = false }
}
function saveCfg() {
  const values = {}
  for (const f of cfg.value.fields) {
    const val = fromView(f, draft[f.key])
    if (f.unit !== 'bool' && (draft[f.key] === '' || Number.isNaN(val))) { cfgError.value = `「${f.label}」要填數字`; return }
    if (String(val) !== String(f.value)) values[f.key] = val
  }
  putCfg({ values }, '已儲存，下次選股就會用新的條件')
}
function resetCfg() { putCfg({ values: {}, reset: true }, '已全部還原成 settings.yaml 的值') }
const tab = ref('screen')
const capital = ref(Infinity)

// ---- 監控清單（點一下加入／移除）----
const items = ref([])
const wlError = ref('')
const wlMsg = ref('')
const maxItems = ref(30)
const bulk = ref(false)
const busyCode = ref('')
const codes = computed(() => new Set(items.value.map((i) => i.code)))

async function loadWatchlist() {
  try {
    const w = await api('/api/watchlist')
    items.value = w.items
    maxItems.value = w.max || 30
    capital.value = w.capital || Infinity
  } catch (e) { wlError.value = e.message }
}
async function toggle(code, name) {
  busyCode.value = code
  wlError.value = ''
  wlMsg.value = ''
  const next = codes.value.has(code) ? items.value.filter((i) => i.code !== code) : [...items.value, { code, note: name || '' }]
  try { items.value = (await api('/api/watchlist', { method: 'PUT', body: { items: next } })).items } catch (e) { wlError.value = e.message } finally { busyCode.value = '' }
}

// 一次全部加入：已經在清單裡的略過；超過上限就依序加到滿，並說明有幾檔沒加
const missing = (list) => {
  const seen = new Set(codes.value)
  return list.filter((x) => !seen.has(x.code) && seen.add(x.code))
}
async function addAll(list) {
  bulk.value = true
  wlError.value = ''
  wlMsg.value = ''
  try {
    items.value = (await api('/api/watchlist')).items          // 先拿最新清單，避免蓋掉別台裝置的修改
    const todo = missing(list)
    const add = todo.slice(0, Math.max(0, maxItems.value - items.value.length))
    if (add.length) {
      const next = [...items.value, ...add.map((x) => ({ code: x.code, note: x.name || '' }))]
      items.value = (await api('/api/watchlist', { method: 'PUT', body: { items: next } })).items
      wlMsg.value = `已加入 ${add.length} 檔，監控清單共 ${items.value.length} 檔`
    }
    if (add.length < todo.length) wlError.value = `監控清單最多 ${maxItems.value} 檔，還有 ${todo.length - add.length} 檔沒有加入`
  } catch (e) { wlError.value = e.message } finally { bulk.value = false }
  window.scrollTo({ top: 0, behavior: 'smooth' })
}

const AddAllButton = defineComponent({
  props: { list: Array },
  setup(props) {
    return () => {
      if (!props.list.length) return null
      const n = missing(props.list).length
      return h('button', { class: ['btn', 'small', n ? '' : 'added'], disabled: bulk.value || !n, onClick: () => addAll(props.list) },
        n ? `全部加入（${n}）` : '✓ 都已加入')
    }
  },
})

const AddButton = defineComponent({
  props: { code: String, name: String },
  setup(props) {
    return () => {
      const on = codes.value.has(props.code)
      return h('button', {
        class: ['btn', 'small', on ? 'added' : 'primary'], disabled: bulk.value || busyCode.value === props.code,
        onClick: () => toggle(props.code, props.name),
      }, on ? '✓ 已加入' : '＋ 加入')
    }
  },
})

// ---- 做空選股 ----
const kinds = ref(['weak', 'top', 'close'])
const volumeFilters = ref(false)
const mode = ref('trade')
const day = ref('')
const running = ref(false)
const elapsed = ref(0)
const job = ref(null)
const picksOf = (r) => r.picks.map((p) => ({ code: p.symbol, name: p.name }))
const withPicks = computed(() => (job.value?.results || []).filter((r) => r.picks.length))
const allPicks = computed(() => withPicks.value.flatMap(picksOf))
const screenError = ref('')
let poll, tick

async function runScreen() {
  screenError.value = ''
  try {
    const { job_id: id } = await api('/api/screener', {
      method: 'POST', body: { kinds: kinds.value, volume_filters: volumeFilters.value, mode: mode.value, day: day.value || null },
    })
    running.value = true
    elapsed.value = 0
    job.value = null
    tick = setInterval(() => elapsed.value++, 1000)
    poll = setInterval(async () => {
      try {
        const j = await api(`/api/screener/${id}`)
        if (j.status !== 'running') { job.value = j; stop() }
      } catch (e) { screenError.value = e.message; stop() }
    }, 2000)
  } catch (e) { screenError.value = e.message }
}
function stop() { clearInterval(poll); clearInterval(tick); running.value = false }

// ---- 每日排行 ----
const minValueYi = ref(0.5)
const maxLotWan = ref(null)
const eligibleOnly = ref(true)
const ranking = ref(false)
const rankData = ref(null)
const rankError = ref('')

async function loadRank(refresh) {
  ranking.value = true
  rankError.value = ''
  const q = new URLSearchParams({ min_value: String((Number(minValueYi.value) || 0) * 1e8), eligible_only: String(eligibleOnly.value), limit: '50' })
  if (maxLotWan.value) q.set('max_lot_value', String(maxLotWan.value * 1e4))
  if (refresh) q.set('refresh', 'true')
  try {
    rankData.value = await api(`/api/picker?${q}`)
    capital.value = rankData.value.capital || Infinity
  } catch (e) { rankError.value = e.message } finally { ranking.value = false }
}

onMounted(() => { loadWatchlist(); loadCfg() })
onBeforeUnmount(stop)
</script>

<style scoped>
.back { padding: 6px 0; }
.head { margin-top: 22px; }
.head h2 { margin: 0 0 10px; }
.head > button { flex-shrink: 0; margin-bottom: 10px; }
.all { margin-top: 14px; }
.seg { display: flex; border: 1px solid var(--line); border-radius: 10px; overflow: hidden; }
.seg button { background: none; border: none; color: var(--muted); padding: 7px 12px; font-size: 14px; }
.seg button.on { background: #1a2027; color: var(--text); font-weight: 600; }
.form { display: flex; flex-direction: column; gap: 10px; margin-top: 10px; }
.form label { display: flex; flex-direction: column; gap: 4px; font-size: 13px; color: var(--muted); }
.form label.check { flex-direction: row; align-items: center; gap: 8px; color: var(--text); font-size: 14px; }
.check input { width: auto; }
.kinds, .mode { display: flex; gap: 16px; flex-wrap: wrap; }
.two { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.wide { width: 100%; }
details p { line-height: 1.6; margin: 6px 0; }
summary { cursor: pointer; }
.pick { padding: 12px 0; border-bottom: 1px solid var(--line); }
.pick:last-child { border-bottom: none; }
.cond { padding: 3px 0; }
.yes { color: var(--accent); }
.no { color: var(--muted); }
.item { display: grid !important; grid-template-columns: 1fr auto auto; }
.score { color: var(--accent); }
.warn-text { color: var(--warn); }
.dot { display: inline-block; width: 6px; height: 6px; border-radius: 50%; background: var(--warn); margin-left: 4px; vertical-align: middle; }
.field { display: grid !important; grid-template-columns: 1fr 140px; }
.field.changed > span:first-child { color: var(--warn); }
.inp { display: flex; align-items: center; gap: 6px; }
.inp input, .field select { padding: 8px 10px; text-align: right; }
.foot { margin-top: 14px; }
.ok { color: var(--accent); }
.btn.added { color: var(--accent); border-color: var(--accent); background: none; }
h2 .small { font-weight: 400; margin-left: 6px; }
</style>
