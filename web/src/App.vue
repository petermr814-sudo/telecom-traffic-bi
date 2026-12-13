<script setup lang="ts">
import { onMounted, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AppShell from './components/AppShell.vue'
import ToastStack from './components/ToastStack.vue'
import CommandPalette from './components/CommandPalette.vue'
import SettingsModal from './components/SettingsModal.vue'
import AlertsModal from './components/AlertsModal.vue'
import CellDrawer from './components/CellDrawer.vue'
import ShortcutsModal from './components/ShortcutsModal.vue'
import { refresh, setRange, toast, ui } from './stores/ui'

const router = useRouter()
const route = useRoute()
let lastG = 0
let autoTimer = 0

function syncAutoRefresh(sec: number) {
  window.clearInterval(autoTimer)
  autoTimer = 0
  if (sec > 0) {
    autoTimer = window.setInterval(() => {
      if (document.hidden || ui.loadingCount > 0 || route.path === '/realtime') return
      refresh()
    }, sec * 1000)
  }
}

watch(() => ui.settings.autoRefresh, syncAutoRefresh, { immediate: true })

function isTyping(e: KeyboardEvent) {
  const el = e.target as HTMLElement | null
  return Boolean(el && (el.tagName === 'INPUT' || el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable))
}

function onKeydown(e: KeyboardEvent) {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault()
    ui.commandOpen = !ui.commandOpen
    return
  }
  if (isTyping(e)) return

  if (e.key === 'Escape') {
    // 只关最上层浮层：退出告警弹窗时不要把底层的信息栏一起收掉
    if (ui.alertsOpen) { ui.alertsOpen = false; return }
    if (ui.settingsOpen) { ui.settingsOpen = false; return }
    if (ui.shortcutsOpen) { ui.shortcutsOpen = false; return }
    if (ui.cellDetail) { ui.cellDetail = null; return }
    if (ui.commandOpen) { ui.commandOpen = false; return }
    if (ui.infoOpen) { ui.infoOpen = false; return }
    return
  }
  if (e.key === '?') {
    ui.shortcutsOpen = true
    return
  }
  if (e.key === 'r' || e.key === 'R') {
    refresh()
    toast('info', '数据已刷新')
    return
  }
  if (e.key === 'c' || e.key === 'C') {
    ui.compare = !ui.compare
    toast('info', ui.compare ? '已开启对比' : '已关闭对比')
    return
  }
  if (['1', '2', '3'].includes(e.key)) {
    setRange(e.key === '1' ? 'today' : e.key === '2' ? '7d' : '30d')
    return
  }
  if (e.key === 'g' || e.key === 'G') {
    lastG = Date.now()
    return
  }
  if (Date.now() - lastG < 900) {
    const map: Record<string, string> = { o: '/overview', h: '/hourly', r: '/region', c: '/cells', p: '/pipeline' }
    const target = map[e.key.toLowerCase()]
    if (target) {
      router.push(target)
      lastG = 0
    }
  }
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onUnmounted(() => {
  window.clearInterval(autoTimer)
  window.removeEventListener('keydown', onKeydown)
})
</script>

<template>
  <AppShell>
    <RouterView v-slot="{ Component }">
      <transition name="page" mode="out-in">
        <component :is="Component" />
      </transition>
    </RouterView>
  </AppShell>
  <ToastStack />
  <CommandPalette />
  <SettingsModal />
  <AlertsModal />
  <CellDrawer />
  <ShortcutsModal />
</template>
