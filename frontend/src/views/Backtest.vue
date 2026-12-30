<template>
  <div class="page">
    <template v-if="source === 'file'">
    <h2>下載 K 棒</h2>
    <div class="card">
      <p v-if="opt && !opt.can_fetch" class="small muted">目前沒有連 Shioaji（例如重播模式），不能下載。</p>
      <div class="form">
        <label>股票代號
          <input v-model.trim="fetchForm.code" list="bt-codes" placeholder="例如 2330" inputmode="numeric" />
          <datalist id="bt-codes">
            <option v-for="w in opt?.watchlist || []" :key="w.code" :value="w.code">{{ w.note }}</option>
          </datalist>
        </label>
        <div class="two">
          <label>開始<input v-model="fetchForm.start" type="date" /></label>
          <label>結束<input v-model="fetchForm.end" type="date" /></label>
        </div>
      </div>
      <p v-if="fetchMsg" :class="fetchErr ? 'error' : 'small ok'">{{ fetchMsg }}</p>
      <button class="btn wide" :disabled="!opt?.can_fetch || fetching || !fetchForm.code" @click="doFetch">
        {{ fetching ? '下載中…' : '下載 1 分 K' }}
      </button>
      <p class="small muted">只保留一般交易時段（09:00–13:30）。</p>
    </div>
    </template>

    <h2>回測設定</h2>
    <div class="card">
      <div v-if="!opt" class="empty">載入中…</div>
      <div v-else class="form">
        <div class="seg">
          <button :class="{ on: source === 'screened' }" @click="setSource('screened')">系統選股</button>
          <button :class="{ on: source === 'watchlist' }" @click="setSource('watchlist')">監控清單</button>
          <button :class="{ on: source === 'file' }" @click="setSource('file')">單一 K 棒檔</button>
        </div>
        <template v-if="source === 'file'">
          <div v-if="!opt.files.length" class="empty">還沒有 K 棒檔，請先在上面下載</div>
          <template v-else>
            <label>K 棒檔
              <select v-model="form.file" @change="onFile">
                <option v-for="f in opt.files" :key="f.name" :value="f.name">
                  {{ f.name }}（{{ f.trading_days }} 天）
                </option>
              </select>
            </label>
            <div v-if="file" class="small muted">
              {{ file.codes.join('、') }}　{{ file.first_day }} ～ {{ file.last_day }}　{{ file.rows.toLocaleString() }} 根
            </div>
          </template>
        </template>
        <p v-else-if="source === 'watchlist'" class="small muted">
          每天都回測監控清單的 {{ opt.watchlist.length }} 檔：{{ opt.watchlist.map((w) => w.code).join('、') || '（清單是空的）' }}。
          需要的 1 分 K 會自動從永豐下載並存在本機。
        </p>
        <template v-else>
          <p class="small muted">
            每個交易日只用<strong>前一個交易日（含）以前</strong>的資料跑選股（不偷看未來），當天只交易選出來的股票。
            條件用「個股 → 選股 → 條件」的設定。需要的 1 分 K 會自動下載並存在本機，第一次會比較久。
          </p>
          <div class="kinds">
            <label v-for="(label, k) in opt.screener_kinds" :key="k" class="check">
              <input v-model="kinds" type="checkbox" :value="k" /> {{ label }}
            </label>
          </div>
          <label class="check"><input v-model="volumeFilters" type="checkbox" /> 弱勢型／摸頭型加上量能條件</label>
        </template>
        <div class="two">
          <label>開始{{ source === 'file' ? '（可空白）' : '' }}<input v-model="form.start" type="date" :min="source === 'file' ? file?.first_day : null" :max="source === 'file' ? file?.last_day : null" /></label>
          <label>結束{{ source === 'file' ? '（可空白）' : '' }}<input v-model="form.end" type="date" :min="source === 'file' ? file?.first_day : null" :max="source === 'file' ? file?.last_day : null" /></label>
        </div>
        <div class="two">
          <label>調參／驗證切分日<input v-model="form.split" type="date" :min="file?.first_day" :max="file?.last_day" /></label>
          <label>每張股數<input v-model.number="form.multiplier" inputmode="numeric" /></label>
        </div>
        <p class="small muted">
          切分日（含）以前的資料拿來調參數，之後的只拿來驗證；兩段都賺才比較可信。
          一律整張下單（1000 股）；監控清單有另外填股數的以清單為準。
        </p>

        <div v-for="s in strategies" :key="s.name" class="strategy">
          <div class="row">
            <strong>{{ s.label }}</strong>
            <span class="row gap">
              <button class="btn small" @click="resetParams(s)">還原</button>
              <label class="check"><input v-model="s.on" type="checkbox" /> 啟用</label>
            </span>
          </div>
          <div class="params">
            <label v-for="(v, k) in s.values" :key="k" :class="{ changed: String(v) !== String(s.base[k]) }">
              <span>{{ paramInputLabel(k) }}</span>
              <select v-if="typeof s.base[k] === 'boolean'" v-model="s.values[k]">
                <option :value="true">是</option>
                <option :value="false">否</option>
              </select>
              <input v-else v-model="s.values[k]" :inputmode="typeof s.base[k] === 'number' ? 'decimal' : 'text'" />
            </label>
          </div>
        </div>
        <div class="strategy">
          <div class="row">
            <strong>資金／風控／成本／時間</strong>
            <button class="btn small" @click="resetEnv">還原</button>
          </div>
          <template v-for="(fields, sec) in env" :key="sec">
            <div class="small muted sec">{{ envSections[sec] }}</div>
            <div class="params">
              <label v-for="(v, k) in fields" :key="k" :class="{ changed: String(v) !== String(opt.env[sec][k]) }">
                <span>{{ envLabels[k] || k }}</span>
                <input v-model="fields[k]" :inputmode="typeof opt.env[sec][k] === 'number' ? 'decimal' : 'text'" />
              </label>
            </div>
          </template>
        </div>
        <p class="small muted">
          這裡改的參數只影響回測，不會改到實盤；會記住上次回測用的值，按「還原」回到設定檔／設定頁目前的值。
        </p>
      </div>
      <p v-if="runErr" class="error">{{ runErr }}</p>
      <button class="btn primary wide" :disabled="!canRun || running" @click="run">
        {{ running ? `${progress || '回測中…'}（${elapsed} 秒）` : '開始回測' }}
      </button>
    </div>

    <template v-if="result">
      <div class="row">
        <h2>回測結果</h2>
        <select v-if="result.summary.train" v-model="part" class="range">
          <option value="all">全部</option>
          <option value="train">調參期</option>
          <option value="validation">驗證期</option>
        </select>
      </div>
      <div class="small muted meta">
        {{ result.meta.file }}　{{ result.meta.start }} ～ {{ result.meta.end }}　共 {{ result.days }} 天
        <span v-if="result.meta.split">　切分 {{ result.meta.split }}</span>
      </div>
      <p v-if="result.meta.data_note" class="small note">{{ result.meta.data_note }}</p>
      <div class="grid">
        <div v-for="c in cards" :key="c.label" class="card stat">
          <div class="muted small">{{ c.label }}</div>
          <div class="num v" :class="c.cls">{{ c.value }}</div>
        </div>
      </div>
      <div v-if="result.summary.train" class="card small compare">
        <div class="row"><span class="muted">調參期</span>
          <span class="num" :class="pnlClass(result.summary.train.net)">{{ money(result.summary.train.net) }}</span>
          <span class="num muted">{{ result.summary.train.trades }} 筆・勝率 {{ pct(result.summary.train) }}</span></div>
        <div class="row"><span class="muted">驗證期</span>
          <span class="num" :class="pnlClass(result.summary.validation.net)">{{ money(result.summary.validation.net) }}</span>
          <span class="num muted">{{ result.summary.validation.trades }} 筆・勝率 {{ pct(result.summary.validation) }}</span></div>
      </div>

      <h2>累積損益曲線</h2>
      <div class="card">
        <EquityChart v-if="daily.length" :daily="daily" :split="result.meta?.split" />
        <div v-else class="empty">沒有資料</div>
        <div v-if="daily.length" class="small muted">點曲線可以看每一天<span v-if="hasSplit">　虛線：切分日</span></div>
      </div>

      <h2>每日淨損益</h2>
      <div class="card">
        <DailyBars v-if="daily.length" :daily="daily" :split="result.meta?.split" />
        <div v-else class="empty">沒有資料</div>
        <div class="small muted">紅賺綠賠，點長條可以看當天<span v-if="hasSplit">　虛線：切分日</span></div>
      </div>

      <template v-if="result.short_of_funds?.length">
        <h2>資金不足、沒進場（{{ result.short_of_funds.length }} 檔）</h2>
        <div class="card list small">
          <p class="muted">有訊號，但資金 {{ money(result.meta.env.trading.capital_twd, false) }} 元不夠，沒有算進損益</p>
          <div v-for="r in result.short_of_funds" :key="r.code" class="item">
            <span><strong>{{ nameCode(r.code) }}</strong><span class="muted">　{{ r.over_capital ? '一張就超過總資金' : '資金被其他持倉占用' }}</span></span>
            <span class="num muted">{{ money(r.value, false) }} 元・{{ r.days }} 天</span>
          </div>
        </div>
      </template>

      <template v-if="result.rejected">
        <h2>被風控擋下的訊號（{{ result.rejected }} 個）</h2>
        <div class="card list small">
          <div v-for="r in result.rejected_reasons" :key="r.reason" class="item">
            <span>{{ r.reason }}</span><span class="num muted">{{ r.count }}</span>
          </div>
        </div>
      </template>

      <template v-if="pickDays.length">
        <h2>每天選到的股票（{{ pickDays.length }} 天）</h2>
        <div class="card">
          <details>
            <summary class="small muted">展開</summary>
            <div v-for="[d, per] in pickDays" :key="d" class="pickday small">
              <span class="num muted">{{ d.slice(5) }}</span>
              <span v-for="(codes, k) in per" :key="k"><b>{{ opt?.screener_kinds?.[k] || k }}</b> {{ codes.map(nameCode).join('、') || '—' }}　</span>
            </div>
          </details>
        </div>
      </template>

      <template v-if="result.signals">
        <h2>所有訊號（{{ result.signals.length }} 個）</h2>
        <div class="card">
          <div class="chips" role="group" aria-label="篩選訊號">
            <button v-for="k in sigKinds" :key="k.key" class="btn small" :class="{ primary: sigKind === k.key }"
                    :aria-pressed="sigKind === k.key" @click="sigKind = k.key">{{ k.label }} {{ k.count }}</button>
          </div>
          <div v-if="result.late?.trades || result.late?.skipped?.length" class="late">
            <div class="row"><span>過了進場時間的訊號，如果也進場</span><span class="num v" :class="pnlClass(result.late.net)">{{ money(result.late.net) }}</span></div>
            <div class="small muted">{{ result.late.trades }} 筆，賺 {{ result.late.wins }}、賠 {{ result.late.trades - result.late.wins }}<template v-if="result.late.net_without_best3 != null">；扣掉最好 3 天 <span class="num" :class="pnlClass(result.late.net_without_best3)">{{ money(result.late.net_without_best3) }}</span></template></div>
            <div v-if="result.late.skipped.length" class="small muted">沒算：{{ result.late.skipped.map((x) => `${x.reason} ${x.count} 個`).join('、') }}</div>
            <div class="small muted">用同樣的停損停利、出場時間、成本和資金模擬，沒有算進上面的回測成績</div>
          </div>
          <p class="small muted tip">點一個可以看當天走勢</p>
          <div v-for="g in shownSignals" :key="sigKey(g)" class="trade">
            <button class="tbtn" :aria-expanded="opened === sigKey(g)" @click="toggleChart(sigKey(g), g.code, g.ts.slice(0, 10))">
              <span>
                <strong>{{ names[g.code] || g.code }}</strong> <span v-if="names[g.code]" class="small muted">{{ g.code }}</span>
                <span class="small muted num"><br />{{ g.ts.slice(5, 10) }} {{ g.ts.slice(11, 16) }}<template v-if="g.vol_ratio">　量 {{ g.vol_ratio }} 倍</template>　{{ g.status }}<template v-if="g.times > 1">（{{ g.times }} 次）</template>
                  <template v-if="g.sim"><br />模擬 {{ g.sim.entry_ts.slice(11, 16) }}～{{ g.sim.exit_ts.slice(11, 16) }}　{{ g.sim.entry_price }}→{{ g.sim.exit_price }}　{{ g.sim.exit_reason }}</template>
                  <template v-else-if="g.sim_note"><br />沒模擬：{{ g.sim_note }}</template></span>
              </span>
              <span class="num sr"><span :class="g.side === 'long' ? 'up' : 'down'">{{ g.side === 'long' ? '多' : '空' }} {{ g.price }}</span><span v-if="g.sim" :class="pnlClass(g.sim.net)"><br />{{ money(g.sim.net) }}</span></span>
              <span class="muted arrow" aria-hidden="true">{{ opened === sigKey(g) ? '▾' : '▸' }}</span>
            </button>
            <div v-if="opened === sigKey(g)" class="tchart">
              <div v-if="chart.loading" class="empty">載入走勢中…</div>
              <p v-else-if="chart.error" class="error">{{ chart.error }}</p>
              <template v-else>
                <PriceChart :code="g.code" :bars="chart.bars" :or-high="chart.or_high ?? undefined" :or-low="chart.or_low ?? undefined"
                            :signals="g.sim ? [] : [{ ...g, id: sigKey(g) }]" :trade="g.sim" full-day :label="`${names[g.code] || g.code} ${g.ts.slice(0, 10)} 走勢`" empty-text="沒有這天的 K 棒" />
                <div class="small muted">{{ g.sim ? '白點：模擬進場　青點：模擬出場' : '三角形：訊號' }}　橘線：均價線　虛線：開盤區間　下方：成交量</div>
              </template>
            </div>
          </div>
          <div v-if="!sigList.length" class="empty">沒有這類訊號</div>
          <button v-if="sigList.length > shownSignals.length" class="btn wide" @click="sigAll = true">顯示全部 {{ sigList.length }} 個</button>
        </div>
      </template>

      <h2>交易明細（{{ result.trades.length }} 筆）</h2>
      <div class="card">
        <p v-if="result.trades.length" class="small muted tip">點一筆可以看當天走勢和進出場位置</p>
        <div v-for="t in shownTrades" :key="tradeKey(t)" class="trade">
          <button class="tbtn" :aria-expanded="opened === tradeKey(t)" @click="toggleTrade(t)">
            <span>
              <strong>{{ names[t.code] || t.code }}</strong> <span v-if="names[t.code]" class="small muted">{{ t.code }}</span>
              <span :class="t.side === 'long' ? 'up' : 'down'">　{{ t.side === 'long' ? '多' : '空' }}</span>
              <span class="small muted num"><br />{{ t.trade_date.slice(5) }} {{ t.entry_ts.slice(11, 16) }}～{{ t.exit_ts.slice(11, 16) }}　{{ t.entry_price }}→{{ t.exit_price }}　{{ t.exit_reason }}</span>
            </span>
            <span class="num" :class="pnlClass(t.net)">{{ money(t.net) }}</span>
            <span class="muted arrow" aria-hidden="true">{{ opened === tradeKey(t) ? '▾' : '▸' }}</span>
          </button>
          <div v-if="opened === tradeKey(t)" class="tchart">
            <div v-if="chart.loading" class="empty">載入走勢中…</div>
            <p v-else-if="chart.error" class="error">{{ chart.error }}</p>
            <template v-else>
              <PriceChart :code="t.code" :bars="chart.bars" :or-high="chart.or_high ?? undefined" :or-low="chart.or_low ?? undefined" :trade="t" full-day
                          :label="`${names[t.code] || t.code} ${t.trade_date} 走勢`" empty-text="沒有這天的 K 棒" />
              <div class="small muted">白點：進場　青點：出場　橘線：均價線　虛線：開盤區間　下方：成交量</div>
            </template>
          </div>
        </div>
        <div v-if="!result.trades.length" class="empty">這段期間沒有交易</div>
        <button v-if="result.trades.length > shownTrades.length" class="btn wide" @click="showAll = true">
          顯示全部 {{ result.trades.length }} 筆
        </button>
      </div>
    </template>

    <h2>過去的回測</h2>
    <div class="card list">
      <button v-for="r in opt?.reports || []" :key="r.name" class="item report"
              :class="{ active: result?.meta?.report === r.name }" @click="openReport(r.name)">
        <span>
          <span class="num">{{ (r.created || r.name.slice(9)).replace('T', ' ').slice(0, 16) }}</span>
          <span class="small muted"><br />{{ r.file || '命令列' }}<template v-if="r.start">　{{ r.start }} ～ {{ r.end }}</template></span>
        </span>
        <span class="r">
          <span class="num" :class="pnlClass(r.summary?.net)">{{ money(r.summary?.net) }}</span>
          <span class="small muted"><br />{{ r.summary?.trades ?? 0 }} 筆</span>
        </span>
      </button>
      <div v-if="!opt?.reports?.length" class="empty">還沒有回測紀錄</div>
    </div>
  </div>
</template>

<script setup>
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import DailyBars from '../components/DailyBars.vue'
import EquityChart from '../components/EquityChart.vue'
import PriceChart from '../components/PriceChart.vue'
import { api, money, pnlClass } from '../store.js'
import { paramInputLabel } from '../strategyParams.js'

const envSections = { trading: '資金', risk: '風控', costs: '成本', schedule: '時間' }
const envLabels = {
  capital_twd: '投入資金（元）',
  max_open_positions: '同時持倉檔數', max_trades_per_day: '單日最大交易次數', max_stops_per_code: '同標的單日停損次數',
  max_daily_loss_pct: '單日最大虧損 %（0 = 不限）', max_consecutive_losses: '連續虧損次數（0 = 不暫停）',
  pause_minutes: '連續虧損暫停分鐘', min_volume_5m: '近 5 分鐘成交量下限（張）', max_slippage_ticks: '進場最大滑價（檔）',
  fee_discount: '手續費折扣（6 折填 0.6）', fee_min: '每筆最低手續費', slippage_ticks_backtest: '假設滑價（檔）',
  trading_start: '最早進場', exit_only: '停止開新倉', flatten_1: '強制出場',
}

const opt = ref(null)
const strategies = ref([])
const env = ref({})
const form = reactive({ file: '', start: '', end: '', split: '', multiplier: 2000 })
const source = ref('screened')
const kinds = ref(['weak', 'top', 'close'])
const volumeFilters = ref(false)
const progress = ref('')
const canRun = computed(() => (source.value === 'file' ? !!form.file
  : !!form.start && !!form.end && (source.value === 'watchlist' ? !!opt.value?.watchlist.length : kinds.value.length > 0)))

// 監控清單／系統選股：預設回測最近一個月，切分日在三分之二處
function setSource(src) {
  source.value = src
  if (src === 'file') { onFile(); return }
  const end = new Date()
  end.setDate(end.getDate() - 1)
  const start = new Date(end)
  start.setDate(start.getDate() - 30)
  form.end = iso(end)
  form.start = iso(start)
  form.split = iso(new Date(start.getTime() + (end - start) * 2 / 3))
}
const fetchForm = reactive({ code: '', start: '', end: '' })
const fetching = ref(false)
const fetchMsg = ref('')
const fetchErr = ref(false)
const running = ref(false)
const runErr = ref('')
const elapsed = ref(0)
const result = ref(null)
const part = ref('all')
const showAll = ref(false)

const file = computed(() => opt.value?.files.find((f) => f.name === form.file))

function iso(d) { return d.toISOString().slice(0, 10) }

// 預設切分日：資料期間約三分之二處
function autoSplit(f) {
  if (!f?.first_day || !f?.last_day || f.first_day === f.last_day) return ''
  const a = new Date(f.first_day).getTime(), b = new Date(f.last_day).getTime()
  return iso(new Date(a + (b - a) * 2 / 3))
}

function onFile() {
  form.start = ''
  form.end = ''
  form.split = autoSplit(file.value)
}

function resetParams(s) {
  s.values = { ...s.base }
}

function resetEnv() {
  env.value = Object.fromEntries(Object.entries(opt.value.env).map(([sec, f]) => [sec, { ...f }]))
}

// 上次回測存的值，只取現在還有的欄位
function pick(base, saved) {
  return Object.fromEntries(Object.entries(base).map(([k, v]) => [k, saved && k in saved ? saved[k] : v]))
}

async function load(keepForm = false) {
  try {
    const o = await api('/api/backtest/options')
    opt.value = o
    if (!keepForm) {
      form.multiplier = o.default_multiplier
      const last = o.last || {}
      strategies.value = o.strategies.map((s) => ({ ...s, on: last.enabled?.[s.name] ?? s.enabled, base: { ...s.params },
        values: pick(s.params, last.params?.[s.name]) }))
      env.value = Object.fromEntries(Object.entries(o.env).map(([sec, f]) => [sec, pick(f, last.env?.[sec])]))
      if (!fetchForm.code && o.watchlist.length) fetchForm.code = o.watchlist[0].code
      if (!fetchForm.end) {
        const d = new Date()
        fetchForm.end = iso(d)
        d.setFullYear(d.getFullYear() - 1)
        fetchForm.start = iso(d)
      }
    }
    if (!o.files.some((f) => f.name === form.file)) {
      form.file = o.files[0]?.name || ''
      if (source.value === 'file') onFile()
    }
    if (!keepForm && source.value !== 'file') setSource(source.value)      // 預設日期
  } catch (e) { runErr.value = e.message }
}

async function doFetch() {
  fetching.value = true
  fetchMsg.value = ''
  fetchErr.value = false
  try {
    const r = await api('/api/backtest/fetch', { method: 'POST', body: { ...fetchForm } })
    fetchMsg.value = `已下載 ${r.bars.toLocaleString()} 根 K 棒：${r.file}`
    await load(true)
    form.file = r.file
    source.value = 'file'
    onFile()
  } catch (e) {
    fetchMsg.value = e.message
    fetchErr.value = true
  } finally {
    fetching.value = false
  }
}

let tick
async function run() {
  running.value = true
  runErr.value = ''
  elapsed.value = 0
  tick = setInterval(() => elapsed.value++, 1000)
  const params = {}, enabled = {}
  for (const s of strategies.value) {
    enabled[s.name] = s.on
    params[s.name] = Object.fromEntries(Object.entries(s.values).filter(([k, v]) => String(v) !== String(s.base[k])))
  }
  const envBody = Object.fromEntries(Object.entries(env.value).map(([sec, f]) => [sec,
    Object.fromEntries(Object.entries(f).filter(([k, v]) => String(v) !== String(opt.value.env[sec][k])))]))
  try {
    if (source.value === 'file') {
      result.value = await api('/api/backtest/run', {
        method: 'POST',
        body: { file: form.file, start: form.start || null, end: form.end || null, split: form.split || null,
          multiplier: Number(form.multiplier) || null, params, enabled, env: envBody },
      })
    } else {
      result.value = await runJob({ source: source.value, start: form.start, end: form.end, split: form.split || null,
        multiplier: Number(form.multiplier) || null, params, enabled, env: envBody, kinds: kinds.value,
        volume_filters: volumeFilters.value })
    }
    part.value = 'all'
    showAll.value = false
    load(true)
  } catch (e) {
    runErr.value = e.message
  } finally {
    clearInterval(tick)
    running.value = false
  }
}

// 背景回測：送出後每 2 秒查一次進度
async function runJob(body) {
  const { job_id: id } = await api('/api/backtest/jobs', { method: 'POST', body })
  progress.value = '準備中…'
  try {
    for (;;) {
      await new Promise((r) => setTimeout(r, 2000))
      const j = await api(`/api/backtest/jobs/${id}`)
      progress.value = j.progress
      if (j.status === 'done') return j.result
      if (j.status === 'failed') throw new Error(j.error)
    }
  } finally {
    progress.value = ''
  }
}

const pickDays = computed(() => Object.entries(result.value?.meta?.picks || {}).sort(([a], [b]) => b.localeCompare(a)))

async function openReport(name) {
  try {
    result.value = await api(`/api/backtest/reports/${encodeURIComponent(name)}`)
    part.value = 'all'
    showAll.value = false
    window.scrollTo({ top: 0, behavior: 'smooth' })
  } catch (e) { runErr.value = e.message }
}

const pct = (s) => (s?.trades ? `${Math.round(s.win_rate * 100)}%` : '—')
const sm = computed(() => result.value?.summary?.[part.value] || result.value?.summary?.all || {})
const cards = computed(() => [
  { label: '淨損益', value: money(sm.value.net), cls: pnlClass(sm.value.net) },
  { label: '交易筆數', value: sm.value.trades ?? 0 },
  { label: '勝率', value: pct(sm.value) },
  { label: '獲利因子', value: sm.value.profit_factor ?? '—' },
  { label: '平均每筆', value: money(sm.value.avg_net), cls: pnlClass(sm.value.avg_net) },
  { label: '最大回撤', value: money(sm.value.max_drawdown), cls: sm.value.max_drawdown ? 'down' : '' },
  { label: '總成本', value: money(sm.value.costs, false) },
  { label: '成本占比', value: sm.value.cost_ratio != null ? `${Math.round(sm.value.cost_ratio * 100)}%` : '—' },
  { label: '有交易天數', value: sm.value.days ?? 0 },
])

const daily = computed(() => result.value?.daily || [])

// ---- 名稱、單筆走勢 ----
const names = computed(() => result.value?.names || {})
// 切分日前後都有資料，圖上才會有虛線
const hasSplit = computed(() => {
  const s = result.value?.meta?.split
  return !!s && daily.value.some((d) => d.trade_date <= s) && daily.value.some((d) => d.trade_date > s)
})
const nameCode = (c) => (names.value[c] ? `${names.value[c]} ${c}` : c)
const tradeKey = (t) => `${t.code}-${t.entry_ts}`
const opened = ref('')
const chart = ref({ bars: [] })
watch(result, () => { opened.value = ''; sigKind.value = 'all'; sigAll.value = false })
const toggleTrade = (t) => toggleChart(tradeKey(t), t.code, t.trade_date)
async function toggleChart(k, code, day) {
  if (opened.value === k) { opened.value = ''; return }
  opened.value = k
  chart.value = { bars: [], loading: true }
  let next
  try {
    const q = new URLSearchParams({ code, day, report: result.value.meta?.report || '' })
    next = await api(`/api/backtest/chart?${q}`)
  } catch (e) { next = { bars: [], error: e.message } }
  if (opened.value === k) chart.value = next          // 等待時已經點了別筆就不要蓋掉
}

// ---- 所有訊號 ----
const sigKind = ref('all')
const sigAll = ref(false)
const sigKey = (g) => `sig-${g.code}-${g.ts}`
const sigKinds = computed(() => [['all', '全部'], ['entered', '已進場'], ['blocked', '沒進場'], ['late', '過了進場時間']]
  .map(([key, label]) => ({ key, label, count: (result.value?.signals || []).filter((g) => key === 'all' || g.kind === key).length })))
const sigList = computed(() => (result.value?.signals || []).filter((g) => sigKind.value === 'all' || g.kind === sigKind.value).reverse())
const shownSignals = computed(() => (sigAll.value ? sigList.value : sigList.value.slice(0, 30)))

const shownTrades = computed(() => {
  const t = [...(result.value?.trades || [])].reverse()           // 新的在上面
  return showAll.value ? t : t.slice(0, 50)
})

onMounted(() => load())
onBeforeUnmount(() => clearInterval(tick))
</script>

<style scoped>
.form { display: flex; flex-direction: column; gap: 10px; }
.seg { display: flex; border: 1px solid var(--line); border-radius: 10px; overflow: hidden; }
.seg button { flex: 1; background: none; border: none; color: var(--muted); padding: 8px 6px; font-size: 14px; }
.seg button.on { background: #1a2027; color: var(--text); font-weight: 600; }
.kinds { display: flex; gap: 16px; flex-wrap: wrap; }
.note { color: var(--warn); }
.pickday { padding: 6px 0; border-bottom: 1px solid var(--line); line-height: 1.6; }
.pickday:last-child { border-bottom: none; }
.form label { display: flex; flex-direction: column; gap: 4px; font-size: 13px; color: var(--muted); }
.two { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
.wide { width: 100%; margin-top: 10px; }
.ok { color: var(--accent); margin: 8px 0; }
.gap { gap: 8px; }
.strategy { border-top: 1px solid var(--line); padding-top: 12px; margin-top: 4px; }
.params { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 10px; }
.params label.changed span { color: var(--warn); }
.sec { margin-top: 12px; }
.params input, .params select { padding: 8px 10px; }
.form label.check { flex-direction: row; align-items: center; gap: 6px; color: var(--text); font-size: 14px; }
.check input { width: auto; }
.range { width: auto; padding: 6px 10px; }
.meta { margin: -4px 0 10px; }
.grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin-bottom: 10px; }
.stat { margin: 0; }
.v { font-size: 18px; margin-top: 4px; }
.compare .row { padding: 4px 0; }
.compare .row > span:first-child { width: 4em; }
.tip { margin: 0 0 4px; }
.trade { border-bottom: 1px solid var(--line); }
.trade:last-of-type { border-bottom: none; }
.tbtn { width: 100%; display: grid; grid-template-columns: 1fr auto 14px; gap: 10px; align-items: center; text-align: left;
  background: none; border: none; padding: 11px 0; }
.tchart { padding: 0 0 12px; }
.report { width: 100%; background: none; border: none; border-bottom: 1px solid var(--line); text-align: left; }
.report.active { background: #11161c; }
.report .r { text-align: right; }
.late { background: rgba(255,255,255,.04); border-radius: 10px; padding: 10px 12px; margin: 8px 0; line-height: 1.6; }
.late .v { font-size: 18px; }
.sr { text-align: right; }
.chips { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 6px; }
</style>
