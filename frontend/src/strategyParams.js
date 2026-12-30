// 策略參數的中文名稱、單位與說明。策略頁和回測頁共用，後端新增參數時在這裡補上。
// help 可以是文字，或依目前全部參數產生文字的函式；unused 回傳 true 代表目前的設定下不會用到。
export const paramInfo = {
  or_start: { label: '開盤區間起點', help: '從這個時間開始記錄最高價和最低價' },
  or_minutes: { label: '開盤區間分鐘', unit: '分鐘', help: '記錄開盤後這幾分鐘的高低點，之後跌破低點（或突破高點）才考慮進場' },
  vol_lookback: { label: '量能比較 K 棒數', unit: '根', help: '拿目前這 1 分鐘的量，跟前面這幾根 K 棒的平均量比' },
  vol_mult: { label: '量能倍數', unit: '倍', help: '這 1 分鐘的量要達到平均量的幾倍，才算有量' },
  stop_pct: { label: '停損 %', unit: '%', help: '虧損到這個幅度就出場；跟「區間停損」比，取離進場價較近的' },
  stop_buffer_pct: { label: '區間停損緩衝 %', unit: '%', help: '區間停損 = 開盤區間另一端再多留這個幅度，避免剛碰到就停損' },
  reward_risk: { label: '報酬風險比', unit: '倍', help: '停利距離 = 停損距離的幾倍', unused: (p) => Number(p.take_profit_pct) > 0, why: '已設定固定停利' },
  take_profit_pct: { label: '固定停利 %', unit: '%', zero: '用報酬風險比', help: '獲利到這個幅度就出場；最多到漲跌停前一檔' },
  min_reward_risk: { label: '最低報酬風險比', unit: '倍', zero: '不檢查', help: '離漲跌停太近、可賺的空間不到停損的幾倍，就不進場' },
  breakeven_trigger_pct: { label: '保本啟動 %', unit: '%', zero: '關閉', help: '獲利到這個幅度後，停損移到成本價，避免賺的變成賠' },
  vwap_exit_buffer_pct: { label: '均價線出場緩衝 %', unit: '%', help: '做空時站回均價線（VWAP）超過這個幅度就出場；做多相反' },
  min_range_ticks: { label: '區間最少檔數', unit: '檔', help: '開盤區間的高低差不到這麼多檔就不做，代表波動太小' },
  last_entry: { label: '最後進場時間', help: '這個時間起不再進場，已有的持倉不受影響' },
  alert_until: { label: '訊號通知到', help: '過了最後進場時間，到這個時間為止仍會顯示訊號並送 Telegram，但不下單；填得比最後進場早就不通知' },
  allow_long: { label: '允許做多', help: '突破開盤區間高點時買進' },
  allow_short: { label: '允許做空', help: '跌破開盤區間低點時放空' },
  max_entries_per_code: { label: '每檔每日進場次數', unit: '次', help: '同一檔股票一天最多進場幾次' },
}

export const paramLabel = (key) => paramInfo[key]?.label || key

// 回測頁的輸入框要提醒 0 代表什麼
export const paramInputLabel = (key) => {
  const i = paramInfo[key]
  return i ? i.label + (i.zero ? `（0 = ${i.zero}）` : '') : key
}

export function paramValue(key, v) {
  if (typeof v === 'boolean') return v ? '是' : '否'
  const i = paramInfo[key]
  if (i?.zero && Number(v) === 0) return i.zero
  return i?.unit ? `${v}${i.unit === '%' ? '' : ' '}${i.unit}` : String(v)
}
