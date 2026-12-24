import { computed, ref } from 'vue'
import { api } from '@/api/client'
import type { Alert } from '@/api/types'

/** 告警的全局状态：侧栏铃铛、告警抽屉、刷新按钮共用一份数据。 */
export const alertList = ref<Alert[]>([])
export const alertsLoading = ref(false)
export const alertsError = ref('')

let loaded = false

export const pendingAlerts = computed(() => alertList.value.filter((a) => a.status === '待处理').length)
export const alertTotal = computed(() => alertList.value.length)

function upsertAlert(a: Alert): void {
  alertList.value = [a, ...alertList.value.filter((x) => x.id !== a.id)]
}

export async function loadAlerts(force = false): Promise<void> {
  if (loaded && !force) return
  alertsLoading.value = true
  alertsError.value = ''
  try {
    alertList.value = await api.alerts()
    loaded = true
  } catch (e) {
    alertsError.value = (e as Error).message
  } finally {
    alertsLoading.value = false
  }
}

export function syncAlerts(list: Alert[]): void {
  alertList.value = list
  loaded = true
}

export function ackAlert(id: string): void {
  const target = alertList.value.find((a) => a.id === id)
  if (target) target.status = '已处理'
  if (api.mode === 'api') {
    api.ackAlert(id).catch(() => { /* ignore network hiccup, UI state already updated */ })
  }
}

export function ackAllAlerts(): void {
  for (const a of alertList.value) a.status = '已处理'
  if (api.mode === 'api') {
    api.ackAllAlerts().catch(() => { /* ignore */ })
  }
}

/** 小区详情「加入扩容清单」：写入告警中心一条待处理告警（同一小区未处理时不重复添加）。 */
export async function addExpandAlert(payload: {
  cellId: string
  cellName: string
  region: string
  util: number
  carriers: number
}): Promise<void> {
  if (api.mode === 'api') {
    const created = await api.expandAlert(payload)
    if (created) upsertAlert(created)
    loaded = true
    return
  }
  const dup = alertList.value.find((a) => a.source === 'expand' && a.status === '待处理' && a.cellId === payload.cellId)
  if (dup) return
  const d = new Date()
  const pad = (n: number) => String(n).padStart(2, '0')
  const plan = payload.carriers >= 1 ? `建议扩容 ${payload.carriers} 个载波` : '纳入扩容评估'
  upsertAlert({
    id: `EX${String(alertList.value.length + 1).padStart(4, '0')}`,
    time: `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`,
    level: '提示',
    region: payload.region,
    cellId: payload.cellId,
    cellName: payload.cellName,
    metric: '忙时利用率',
    value: `${payload.util.toFixed(1)}%`,
    message: `已加入扩容清单：${plan}，请安排扩容实施`,
    status: '待处理',
    source: 'expand'
  })
  loaded = true
}
