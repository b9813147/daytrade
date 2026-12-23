<template>
  <canvas ref="cv" class="field" aria-hidden="true" />
</template>

<script setup>
// 背景粒子：從底部發光點往上流散。賺錢時紅色粒子比例變高、虧損時綠色變多；
// energy（訊號與持倉數）越高，粒子越多。App 切到背景或使用者偏好減少動態時就停止動畫。
import { onBeforeUnmount, onMounted, ref } from 'vue'

const props = defineProps({ pnl: { type: Number, default: 0 }, energy: { type: Number, default: 0.3 } })
const cv = ref(null)
let ctx = null
let raf = 0
let parts = []
let w = 0
let h = 0
let t = 0
let ro = null
const reduce = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches

function resize() {
  const c = cv.value
  if (!c) return
  const dpr = Math.min(window.devicePixelRatio || 1, 2)
  w = c.clientWidth
  h = c.clientHeight
  c.width = w * dpr
  c.height = h * dpr
  ctx = c.getContext('2d')
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
  ctx.fillStyle = '#000'
  ctx.fillRect(0, 0, w, h)
}

function warmShare() {
  // 損益越大，紅色（賺）粒子越多；虧損時改成綠色
  const k = Math.min(1, Math.abs(props.pnl) / 200000)
  return 0.08 + 0.5 * k
}

function spawn() {
  const share = warmShare()
  const warm = Math.random() < share
  const color = warm ? (props.pnl >= 0 ? [245, 101, 101] : [72, 187, 120]) : [79, 209, 197]
  parts.push({
    x: w / 2 + (Math.random() - 0.5) * 24,
    y: h * 0.93,
    vx: (Math.random() - 0.5) * 0.9,
    vy: -(1.2 + Math.random() * 2.2),
    life: 160 + Math.random() * 160,
    max: 0,
    seed: Math.random() * 1000,
    color,
  })
  parts[parts.length - 1].max = parts[parts.length - 1].life
}

function frame() {
  raf = requestAnimationFrame(frame)
  if (!ctx) return
  t += 0.01
  ctx.globalCompositeOperation = 'source-over'
  ctx.fillStyle = 'rgba(0,0,0,0.09)'
  ctx.fillRect(0, 0, w, h)

  const n = Math.round(2 + props.energy * 6)
  for (let i = 0; i < n && parts.length < 700; i++) spawn()

  ctx.globalCompositeOperation = 'lighter'
  ctx.lineWidth = 1
  for (const p of parts) {
    const px = p.x
    const py = p.y
    p.vx += Math.sin(p.y * 0.012 + t * 2 + p.seed) * 0.045
    p.vx *= 0.985
    p.x += p.vx
    p.y += p.vy
    p.life -= 1
    const a = Math.max(0, p.life / p.max) * 0.55
    ctx.strokeStyle = `rgba(${p.color[0]},${p.color[1]},${p.color[2]},${a})`
    ctx.beginPath()
    ctx.moveTo(px, py)
    ctx.lineTo(p.x, p.y)
    ctx.stroke()
  }
  parts = parts.filter((p) => p.life > 0 && p.y > -10 && p.x > -10 && p.x < w + 10)

  const g = ctx.createRadialGradient(w / 2, h * 0.93, 0, w / 2, h * 0.93, 60)
  g.addColorStop(0, 'rgba(246,173,85,0.35)')
  g.addColorStop(1, 'rgba(246,173,85,0)')
  ctx.fillStyle = g
  ctx.fillRect(w / 2 - 60, h * 0.93 - 60, 120, 120)
}

function onVisibility() {
  cancelAnimationFrame(raf)
  if (!document.hidden && !reduce) frame()
}

onMounted(() => {
  resize()
  ro = new ResizeObserver(resize)
  ro.observe(cv.value)
  document.addEventListener('visibilitychange', onVisibility)
  if (!reduce) frame()
})
onBeforeUnmount(() => {
  cancelAnimationFrame(raf)
  ro?.disconnect()
  document.removeEventListener('visibilitychange', onVisibility)
})
</script>

<style scoped>
.field { position: fixed; inset: 0; width: 100%; height: 100%; z-index: 0; pointer-events: none; }
</style>
