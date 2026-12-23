<template>
  <StatusBar v-if="!isLogin" />
  <router-view />
  <template v-if="!isLogin">
    <AlertBanner />
    <EmergencyButton />
    <TabBar />
  </template>
</template>

<script setup>
import { computed, onMounted, watch } from 'vue'
import { useRoute } from 'vue-router'
import { connect, refresh, state } from './store.js'
import StatusBar from './components/StatusBar.vue'
import TabBar from './components/TabBar.vue'
import EmergencyButton from './components/EmergencyButton.vue'
import AlertBanner from './components/AlertBanner.vue'

const route = useRoute()
const isLogin = computed(() => route.path === '/login')

function start() {
  if (state.token) {
    refresh()
    connect()
  }
}
onMounted(start)
watch(() => state.token, start)
</script>
