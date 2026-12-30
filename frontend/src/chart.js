// 圖表共用：金額刻度與標籤

// 刻度取整數（1、2、5 × 10 的次方），一定包含 0，並涵蓋所有數值
export function moneyTicks(values, count = 4) {
  const lo = Math.min(0, ...values), hi = Math.max(0, ...values)
  const raw = (hi - lo || 1000) / count
  const p = 10 ** Math.floor(Math.log10(raw))
  const step = [1, 2, 5, 10].find((k) => k * p >= raw) * p
  const out = []
  for (let k = Math.floor(lo / step); k <= Math.ceil(hi / step) || out.length < 2; k++) out.push(Math.round(k * step))
  return out
}

export const moneyLabel = (v) => (Math.abs(v) >= 10000 ? `${+(v / 10000).toFixed(1)}萬` : v.toLocaleString('zh-TW'))

export const shortDate = (d) => d.slice(5).replace('-', '/')

// 橫軸最多標幾個日期，平均分布並包含頭尾
export function pickIndexes(n, max = 5) {
  if (n <= 0) return []
  const k = Math.min(max, n)
  return [...new Set(Array.from({ length: k }, (_, j) => Math.round(((n - 1) * j) / Math.max(1, k - 1))))]
}
