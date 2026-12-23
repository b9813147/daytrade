// 全域狀態：登入碼、即時狀態、事件。WebSocket 斷線會自動重連，另外每 10 秒用 REST 補一次。
import { reactive } from 'vue'

function load(key) {
  try { return localStorage.getItem(key) || '' } catch { return '' }
}
function save(key, value) {
  try { value ? localStorage.setItem(key, value) : localStorage.removeItem(key) } catch { /* 無痕模式 */ }
}

export const state = reactive({
  token: load('fdt_token'),
  status: null,
  events: [],
  wsConnected: false,
  lastUpdate: 0,
  error: '',
})

let ws = null
let retry = 0
let pollTimer = null

export function setToken(token) {
  state.token = token
  save('fdt_token', token)
}

export function logout() {
  setToken('')
  disconnect()
}

export async function api(path, { method = 'GET', body, totp } = {}) {
  const headers = { Authorization: `Bearer ${state.token}` }
  if (body !== undefined) headers['Content-Type'] = 'application/json'
  if (totp) headers['X-TOTP'] = totp
  const res = await fetch(path, { method, headers, body: body !== undefined ? JSON.stringify(body) : undefined })
  if (res.status === 401) {
    logout()
    location.assign('/login')
    throw new Error('請重新登入')
  }
  const data = await res.json().catch(() => ({}))
  if (!res.ok) throw new Error(data.detail || `錯誤 ${res.status}`)
  return data
}

function onEvent(evt) {
  if (evt.kind === 'ping') return
  state.lastUpdate = Date.now()
  if (evt.kind === 'status') {
    state.status = evt.data
    return
  }
  if (evt.kind === 'positions' && state.status) {
    state.status.positions = evt.data.positions
  }
  if (evt.kind === 'heartbeat' || evt.kind === 'bar' || evt.kind === 'order' || evt.kind === 'positions') return
  state.events.unshift(evt)
  if (state.events.length > 100) state.events.length = 100
}

export async function refresh() {
  try {
    state.status = await api('/api/status')
    state.lastUpdate = Date.now()
    state.error = ''
  } catch (e) {
    state.error = e.message
  }
}

export async function connect() {
  if (!state.token || ws) return
  try {
    const events = await api('/api/events?limit=50')
    state.events = events.filter((e) => !['heartbeat', 'bar', 'order', 'positions'].includes(e.kind))
  } catch { /* 下面的 WebSocket 會補 */ }
  const proto = location.protocol === 'https:' ? 'wss' : 'ws'
  ws = new WebSocket(`${proto}://${location.host}/ws?token=${encodeURIComponent(state.token)}`)
  ws.onopen = () => { state.wsConnected = true; retry = 0 }
  ws.onmessage = (m) => { try { onEvent(JSON.parse(m.data)) } catch { /* 忽略格式錯誤 */ } }
  ws.onclose = (e) => {
    state.wsConnected = false
    ws = null
    if (e.code === 4401) { logout(); return }
    if (!state.token) return
    retry = Math.min(retry + 1, 6)
    setTimeout(connect, 1000 * 2 ** retry / 2)
  }
  if (!pollTimer) pollTimer = setInterval(refresh, 10000)
}

export function disconnect() {
  if (ws) ws.close()
  ws = null
  clearInterval(pollTimer)
  pollTimer = null
}

// 台灣習慣：紅色漲（賺）、綠色跌（賠）
export function pnlClass(v) {
  if (v > 0) return 'up'
  if (v < 0) return 'down'
  return ''
}

export function money(v, sign = true) {
  if (v === null || v === undefined || Number.isNaN(v)) return '—'
  const n = Math.round(v)
  const s = Math.abs(n).toLocaleString('zh-TW')
  if (!sign) return (n < 0 ? '-' : '') + s
  return (n > 0 ? '+' : n < 0 ? '-' : '') + s
}

export function hhmm(iso) {
  return iso ? iso.slice(11, 19) : ''
}
