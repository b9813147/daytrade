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

export default router
