import { createRouter, createWebHistory } from 'vue-router'
import { state } from './store.js'

const routes = [
  { path: '/login', component: () => import('./views/Login.vue'), meta: { public: true } },
  { path: '/', component: () => import('./views/Overview.vue'), meta: { title: '總覽' } },
  { path: '/strategies', component: () => import('./views/Strategies.vue'), meta: { title: '策略' } },
  { path: '/symbols', component: () => import('./views/Symbols.vue'), meta: { title: '個股' } },
  { path: '/symbols/:code', component: () => import('./views/SymbolDetail.vue'), meta: { title: '個股' } },
  { path: '/picker', component: () => import('./views/Picker.vue'), meta: { title: '選股' } },
  { path: '/trades', component: () => import('./views/Trades.vue'), meta: { title: '交易' } },
  { path: '/journal', component: () => import('./views/Journal.vue'), meta: { title: '日誌' } },
  { path: '/performance', component: () => import('./views/Performance.vue'), meta: { title: '績效' } },
  { path: '/backtest', component: () => import('./views/Backtest.vue'), meta: { title: '回測' } },
  { path: '/settings', component: () => import('./views/Settings.vue'), meta: { title: '設定' } },
]

const router = createRouter({ history: createWebHistory(), routes })

router.beforeEach((to) => {
  if (!to.meta.public && !state.token) return '/login'
})

// 系統更新後，還開著的舊頁面會找不到舊版的頁面檔案（畫面整片空白），重新載入一次就會拿到新版。
// 10 秒內只重載一次，後端真的連不上時才不會一直重整。
router.onError((err, to) => {
  if (!/dynamically imported module|Importing a module script failed|preload CSS/i.test(err?.message || '')) return
  let last = 0
  try {
    last = Number(sessionStorage.getItem('reloaded_at')) || 0
    sessionStorage.setItem('reloaded_at', String(Date.now()))
  } catch { return }
  if (Date.now() - last > 10000) location.assign(to.fullPath)
})

export default router
