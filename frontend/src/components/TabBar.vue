<template>
  <nav class="tabs">
    <router-link v-for="t in tabs" :key="t.to" :to="t.to" class="tab" :class="{ active: isActive(t.to) }">
      {{ t.label }}
    </router-link>
  </nav>
</template>

<script setup>
import { useRoute } from 'vue-router'

const tabs = [
  { to: '/', label: '總覽' },
  { to: '/strategies', label: '策略' },
  { to: '/symbols', label: '個股' },
  { to: '/trades', label: '交易' },
  { to: '/journal', label: '日誌' },
  { to: '/performance', label: '績效' },
  { to: '/backtest', label: '回測' },
  { to: '/settings', label: '設定' },
]
const route = useRoute()
const isActive = (to) => (to === '/' ? route.path === '/'
  : route.path.startsWith(to) || (to === '/symbols' && route.path.startsWith('/picker')))
</script>

<style scoped>
.tabs { position: fixed; left: 0; right: 0; bottom: 0; z-index: 30; display: flex; justify-content: space-around;
  padding: 10px 4px calc(10px + env(safe-area-inset-bottom)); background: rgba(0,0,0,.92);
  border-top: 1px solid var(--line); backdrop-filter: blur(8px); }
.tab { color: var(--muted); font-size: 14px; padding: 6px 3px; position: relative; }
.tab.active { color: var(--text); font-weight: 600; }
.tab.active::after { content: ''; position: absolute; left: 20%; right: 20%; bottom: -4px; height: 2px;
  border-radius: 2px; background: linear-gradient(90deg, transparent, #f6ad55, transparent); }
</style>
