<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { ElAlert, ElEmpty, ElInputNumber, ElRadio, ElRadioGroup } from 'element-plus'
import 'element-plus/es/components/alert/style/css'
import 'element-plus/es/components/empty/style/css'
import 'element-plus/es/components/input-number/style/css'
import 'element-plus/es/components/radio/style/css'
import 'element-plus/es/components/radio-group/style/css'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ApiError, api, json, type Knowledge } from './api'
import EnvironmentAnalysis from './EnvironmentAnalysis.vue'
import EnvironmentDispatch from './EnvironmentDispatch.vue'
import EnvironmentWorkOrder from './EnvironmentWorkOrder.vue'
import { orderStates, type AlarmTarget, type OrderState } from './environmentWorkOrders'

type Mode = 'live' | 'demo'
type Metric = 'temperature' | 'humidity'
interface TemperatureRule {
  id: string; document_id: string; name: string; filename: string; location: string; version: number
  threshold: number; hold_seconds: number; excerpt: string; demo_only: boolean; stale?: boolean
}
interface Settings {
  name: string; location: string; kb_id: string | null
  temperature_limit: number; humidity_limit: number; hold_seconds: number
}
interface Device extends Settings {
  id: string; mode: Mode; online: boolean; last_seen: number | null
  temperature_rule: TemperatureRule | null
  enabled: boolean; key_expires_at: number | null; credential_account_id: number | null
}
interface Reading { received_at: number; temperature: number; humidity: number }
interface Owner { id: number; username: string; department: string | null }
interface NoticeSettings {
  owner_id: number | null; owner_username: string | null; recipient_email: string | null
  reminder_seconds: number | null; smtp_ready: boolean
}
interface Alarm extends AlarmTarget {
  state: OrderState
  notification?: { owner: string | null; events: Record<string, string> } | null
  metric: Metric; opened_at: number; recovered_at: number | null; reading: number
  threshold_value: number; temperature_rule: TemperatureRule | null; resolved_at: number | null; resolved_by: string | null; resolution: string | null
}
interface Snapshot { device: Device; readings: Reading[]; alarms: Alarm[] }
interface Guidance {
  general_guidance?: boolean
  answer: string; citation_status: string; truncated: boolean
  citations: { number: number; filename: string; location: string | null }[]
}
const props = defineProps<{ books: Knowledge[] }>()
const emit = defineEmits<{ 'auth-expired': [] }>()
const root = '/environment/devices'
const units: Record<Metric, string> = { temperature: '℃', humidity: '%RH' }
const metrics: Record<Metric, string> = { temperature: '温度', humidity: '相对湿度' }
const metricKeys: Metric[] = ['temperature', 'humidity']
const devices = ref<Device[]>([])
const monitorDeviceId = import.meta.env.VITE_MONITOR_DEVICE_ID?.trim()
function refreshDeviceChoices(open: boolean) {
  if (open) void act(() => loadDevices())
}

function deviceLabel(listed: Device) {
  const device = snapshot.value?.device.id === listed.id ? snapshot.value.device : listed
  const modeLabel = device.mode === 'demo' ? '模拟' : device.online ? '真实 · 在线' : '真实 · 离线'
  const duplicate = devices.value.some(item => item.id !== device.id && item.name === device.name && item.mode === device.mode)
  return monitorDeviceId || duplicate
    ? `${device.name}（${modeLabel}） · ${device.location} · ${device.id.slice(-8)}`
    : `${device.name}（${modeLabel}）`
}
const selectedId = ref('')
const page = ref<'monitor' | 'dispatch' | 'analysis'>('monitor')
const snapshot = ref<Snapshot>()
const pending = ref(false)
const refreshError = ref('')
const settingsOpen = ref(false)
const editing = ref(false)
const noticeOpen = ref(false)
const owners = ref<Owner[]>([])
const noticeForm = ref<NoticeSettings>()
const emailValue = ref('')
const reminderEnabled = ref(true)
const reminderSeconds = ref(900)
const mode = ref<Mode>('demo')
const settings = ref<Settings>(defaultSettings())
const temperatureSource = ref<'manual' | 'knowledge'>('manual')
const appliedRule = ref<TemperatureRule | null>(null)
const ruleOptions = ref<TemperatureRule[]>([])
const selectedRuleId = ref('')
const loadingRules = ref(false)
const rulesError = ref('')
const settingsDeviceId = ref('')
const availableRules = computed(() => ruleOptions.value.filter(rule => mode.value === 'demo' || !rule.demo_only))
const ruleChoices = computed(() => {
  const current = appliedRule.value
  return current && !availableRules.value.some(rule => rule.id === current.id)
    ? [...availableRules.value, current]
    : availableRules.value
})
const selectedRule = computed(() => ruleChoices.value.find(rule => rule.id === selectedRuleId.value))
const secret = ref<{ id: string; key: string }>()
const simulating = ref(false)
const simulation = ref({ temperature: 24, humidity: 55 })
const advice = ref<Guidance>()
const advising = ref(false)
const adviceError = ref('')
const adviceOpen = ref(false)
const workOrder = ref<AlarmTarget | null>(null)
const activeDevice = computed(() => snapshot.value?.device ?? devices.value.find(device => device.id === selectedId.value))
const temperatureLimit = computed(() => activeDevice.value?.temperature_rule?.threshold ?? activeDevice.value?.temperature_limit ?? 30)
const temperatureHold = computed(() => activeDevice.value?.temperature_rule?.hold_seconds ?? activeDevice.value?.hold_seconds ?? 10)
const readings = computed(() => snapshot.value?.readings ?? [])
const latest = computed(() => readings.value.at(-1))
const overLimit = computed(() => ({
  temperature: latest.value !== undefined && latest.value.temperature > temperatureLimit.value,
  humidity: latest.value !== undefined && activeDevice.value !== undefined && latest.value.humidity > activeDevice.value.humidity_limit,
}))
const currentAlarms = computed(() => snapshot.value?.alarms.filter(alarm => alarm.recovered_at === null) ?? [])
const books = computed(() => props.books.filter(book => !book.deleting))
let interval: number | undefined
let refreshing = false
let lastFullRefresh = 0
let mounted = false
let generation = 0
let simulationBusy = false
let simulateAfter = 0
let rulesRequest = 0

function defaultSettings(): Settings {
  return { name: '办公室环境监测', location: '演示桌面', kb_id: null, temperature_limit: 30, humidity_limit: 70, hold_seconds: 10 }
}

function formatTime(value: number | null | undefined) {
  return value == null ? '—' : new Date(value * 1000).toLocaleString('zh-CN', { hour12: false })
}

function formatNumber(value: number) {
  return new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 }).format(value)
}

function formatLatest(value: number) {
  // The designated USB board prints both sensor values with one decimal place.
  return activeDevice.value?.mode === 'live' ? value.toFixed(1) : formatNumber(value)
}

function chartPath(metric: Metric) {
  const rows = readings.value
  if (!rows.length) return ''
  const values = rows.map(row => row[metric])
  const low = Math.min(...values) - 0.5
  const high = Math.max(...values) + 0.5
  return rows.map((row, index) => {
    const x = rows.length === 1 ? 160 : 4 + 312 * index / (rows.length - 1)
    const y = 62 - 56 * (row[metric] - low) / (high - low)
    const gap = index > 0 && activeDevice.value?.mode === 'live' && row.received_at - rows[index - 1].received_at > 15
    // A zero-length stroke with a round cap keeps an isolated sample visible.
    return index === 0 || gap ? `M${x},${y}h0` : `L${x},${y}`
  }).join(' ')
}

function errorText(error: unknown) {
  if (error instanceof ApiError && error.status === 401) emit('auth-expired')
  return error instanceof Error ? error.message : '操作失败，请重试'
}

async function refresh(checkSample = false) {
  const id = selectedId.value
  if (!id || refreshing) return
  refreshing = true
  try {
    const device = snapshot.value?.device
    const since = checkSample && device?.id === id && performance.now() - lastFullRefresh < 3000
      ? device.last_seen : null
    const query = since == null ? '' : '?since_sample=' + encodeURIComponent(since)
    const result = await api<Snapshot | undefined>(root + '/' + id + query, { cache: 'no-store' })
    if (mounted && selectedId.value === id) {
      if (result) {
        snapshot.value = result
        lastFullRefresh = performance.now()
      }
      refreshError.value = ''
    }
  } catch (error) {
    if (mounted && selectedId.value === id) refreshError.value = errorText(error)
  } finally {
    refreshing = false
    if (mounted && id !== selectedId.value && selectedId.value) void refresh()
  }
}

async function loadDevices(preferred = '') {
  const available = await api<Device[]>(root)
  devices.value = monitorDeviceId
    ? available.filter(device => device.id === monitorDeviceId && device.mode === 'live')
    : available
  const next = devices.value.find(device => device.id === preferred)
    ?? devices.value.find(device => device.id === selectedId.value) ?? devices.value[0]
  selectedId.value = next?.id ?? ''
  refreshError.value = ''
  await refresh()
}

async function act(action: () => Promise<void>) {
  if (pending.value) return
  pending.value = true
  try {
    await action()
  } catch (error) {
    if (mounted && error !== 'cancel' && error !== 'close') ElMessage.error(errorText(error))
  } finally {
    pending.value = false
  }
}

watch(selectedId, () => {
  simulating.value = false
  simulateAfter = 0
  snapshot.value = undefined
  refreshError.value = ''
  secret.value = undefined
  adviceOpen.value = false
  workOrder.value = null
  noticeOpen.value = false
  generation++
  void refresh()
}, { flush: 'sync' })

function openSettings(device?: Device) {
  editing.value = !!device
  mode.value = device?.mode ?? 'demo'
  settings.value = device ? {
    name: device.name, location: device.location, kb_id: device.kb_id,
    temperature_limit: device.temperature_limit, humidity_limit: device.humidity_limit, hold_seconds: device.hold_seconds,
  } : defaultSettings()
  settingsDeviceId.value = device?.id ?? ''
  ruleOptions.value = []
  rulesError.value = ''
  appliedRule.value = device?.temperature_rule ?? null
  selectedRuleId.value = appliedRule.value?.id ?? ''
  temperatureSource.value = appliedRule.value ? 'knowledge' : 'manual'
  settingsOpen.value = true
}

async function loadTemperatureRules() {
  const request = ++rulesRequest
  const id = settings.value.kb_id
  ruleOptions.value = []
  rulesError.value = ''
  loadingRules.value = !!id
  if (!id) return
  try {
    const options = await api<TemperatureRule[]>('/environment/temperature-rules?kb_id=' + encodeURIComponent(id))
    if (request === rulesRequest) ruleOptions.value = options
  } catch (error) {
    if (request === rulesRequest) rulesError.value = errorText(error)
  } finally {
    if (request === rulesRequest) loadingRules.value = false
  }
}

watch(() => snapshot.value?.device.temperature_rule, (rule) => {
  const previous = appliedRule.value
  if (!settingsOpen.value || !editing.value || !previous || !rule ||
      settings.value.kb_id !== snapshot.value?.device.kb_id ||
      (rule.id === previous.id && rule.stale === previous.stale)) return
  appliedRule.value = rule
  if (selectedRuleId.value === previous.id) selectedRuleId.value = rule.id
  if (temperatureSource.value === 'knowledge') void loadTemperatureRules()
})

function changeRuleBook() {
  appliedRule.value = null
  selectedRuleId.value = ''
}

watch([settingsOpen, temperatureSource, () => settings.value.kb_id], ([open, source]) => {
  if (open && source === 'knowledge') void loadTemperatureRules()
  else {
    rulesRequest++
    loadingRules.value = false
  }
})

function importTemperatureExample() {
  void act(async () => {
    const kbId = settings.value.kb_id
    if (!kbId) return
    const result = await api<{ id: string }>('/environment/temperature-rules/example', json('POST', { kb_id: kbId }))
    if (!settingsOpen.value || settings.value.kb_id !== kbId || temperatureSource.value !== 'knowledge') return
    await loadTemperatureRules()
    if (settings.value.kb_id !== kbId || temperatureSource.value !== 'knowledge') return
    const example = availableRules.value.find(rule => rule.document_id === result.id && rule.demo_only === (mode.value === 'demo'))
    selectedRuleId.value = example?.id ?? ''
    ElMessage.success('示例资料已加入知识库，请核对后保存')
  })
}

function saveSettings() {
  void act(async () => {
    const data = { ...settings.value, name: settings.value.name.trim(), location: settings.value.location.trim() }
    if (!data.name || !data.location) throw new Error('请填写场景名称和设备位置')
    if ([data.temperature_limit, data.humidity_limit, data.hold_seconds].some(value => typeof value !== 'number')) {
      throw new Error('请填写报警阈值和持续时间')
    }
    const rule = selectedRule.value
    if (temperatureSource.value === 'knowledge' && !rule) throw new Error('请选择一条知识库温度规则')
    const payload = {
      ...data, temperature_rule: temperatureSource.value === 'knowledge' && rule
        ? { id: rule.id, document_id: rule.document_id } : null,
    }
    const result = await api<Device & { device_key?: string }>(
      editing.value ? root + '/' + settingsDeviceId.value : root,
      editing.value ? json('PUT', payload) : json('POST', { ...payload, mode: mode.value }),
    )
    settingsOpen.value = false
    await loadDevices(result.id)
    if (result.device_key) secret.value = { id: result.id, key: result.device_key }
    ElMessage.success('设备配置已保存')
  })
}

function openNoticeSettings() {
  const id = selectedId.value
  void act(async () => {
    const [policy, directory] = await Promise.all([
      api<NoticeSettings>(root + '/' + id + '/notification-settings'),
      api<Owner[]>('/environment/notification-owners'),
    ])
    if (id !== selectedId.value) return
    owners.value = directory
    noticeForm.value = policy
    emailValue.value = policy.recipient_email ?? ''
    reminderEnabled.value = policy.reminder_seconds !== null
    reminderSeconds.value = policy.reminder_seconds ?? 900
    noticeOpen.value = true
  })
}

function saveNoticeSettings() {
  if (!noticeForm.value) return
  const id = selectedId.value
  const email = activeDevice.value?.mode === 'live' && noticeForm.value.owner_id ? emailValue.value.trim() : ''
  const reminder = reminderEnabled.value ? reminderSeconds.value : null
  if (noticeForm.value.owner_id && reminderEnabled.value && typeof reminder !== 'number') {
    ElMessage.error('请填写提醒等待时间')
    return
  }
  void act(async () => {
    await api(root + '/' + id + '/notification-settings', json('PUT', {
      owner_id: noticeForm.value?.owner_id ?? null,
      recipient_email: email || null,
      reminder_seconds: reminder,
    }))
    noticeOpen.value = false
    ElMessage.success('通知配置已保存')
  })
}

const emailStatus: Record<string, string> = {
  pending: '邮件待发送', sent: '邮件已提交', failed: '邮件发送失败', cancelled: '邮件已取消',
}

function rotateKey() {
  void act(async () => {
    await ElMessageBox.confirm('更换后，板子需要使用新密钥才能继续上报。', '更换设备密钥', { type: 'warning' })
    const id = selectedId.value
    const result = await api<{ device_key: string }>(root + '/' + id + '/key', { method: 'POST' })
    secret.value = { id, key: result.device_key }
  })
}

function changeDeviceStatus() {
  const device = activeDevice.value
  if (!device) return
  void act(async () => {
    await api(root + '/' + device.id + '/status', json('PATCH', { enabled: !device.enabled }))
    await refresh()
  })
}

function revokeDeviceKey() {
  const device = activeDevice.value
  if (!device) return
  void act(async () => {
    await ElMessageBox.confirm('撤销后须重新签发密钥，设备才能恢复采集和问答。', '撤销设备密钥', { type: 'warning' })
    await api(root + '/' + device.id + '/key', { method: 'DELETE' })
    secret.value = undefined
    await refresh()
  })
}

function applyPreset(kind: 'normal' | Metric) {
  const device = activeDevice.value
  if (!device) return
  simulation.value = {
    temperature: kind === 'temperature'
      ? Math.min(85, temperatureLimit.value + 3)
      : Math.max(-40, Math.min(24, Math.floor(temperatureLimit.value * 10) / 10)),
    humidity: kind === 'humidity' ? Math.min(100, device.humidity_limit + 5) : Math.min(55, device.humidity_limit),
  }
}

async function sendSimulation() {
  if (simulationBusy || activeDevice.value?.mode !== 'demo' || Date.now() < simulateAfter) return
  const { temperature, humidity } = simulation.value
  if (typeof temperature !== 'number' || typeof humidity !== 'number') return
  const id = selectedId.value
  simulationBusy = true
  simulateAfter = Date.now() + 1000
  try {
    await api(root + '/' + id + '/simulate', json('POST', { temperature, humidity }))
    if (mounted && id === selectedId.value) await refresh()
  } catch (error) {
    if (mounted && id === selectedId.value) {
      simulating.value = false
      ElMessage.error(errorText(error))
    }
  } finally {
    simulationBusy = false
  }
}

function toggleSimulation() {
  simulating.value = !simulating.value
  if (simulating.value) void sendSimulation()
}

async function showAdvice(alarm: Alarm) {
  if (advising.value) return
  const run = ++generation
  adviceOpen.value = true
  advising.value = true
  advice.value = undefined
  adviceError.value = ''
  try {
    const result = await api<Guidance>(root + '/' + selectedId.value + '/alarms/' + alarm.id + '/guidance', { method: 'POST' })
    if (mounted && run === generation) advice.value = result
  } catch (error) {
    if (mounted && run === generation) adviceError.value = errorText(error)
  } finally {
    advising.value = false
  }
}

useLiveRefresh(async () => {
  if (page.value !== 'monitor' || simulating.value) return
  const live = activeDevice.value?.mode === 'live'
  if (live || performance.now() - lastFullRefresh >= 2000) await refresh(live)
}, 500)
onMounted(async () => {
  mounted = true
  try { await loadDevices() } catch (error) { if (mounted) refreshError.value = errorText(error) }
  if (mounted) interval = window.setInterval(() => {
    if (simulating.value) void sendSimulation()
  }, 2000)
})
onUnmounted(() => {
  mounted = false
  window.clearInterval(interval)
})
</script>

<template>
  <section class="main-pane" aria-label="环境监测">
    <header class="topbar">
      <div><h1>环境监测</h1><p class="book-description">查看现场温湿度、处理报警，并从知识库查询处理流程。</p></div>
      <el-button v-if="page === 'monitor' && !monitorDeviceId" type="primary" :disabled="pending" @click="openSettings()">新建设备</el-button>
    </header>
    <nav class="pane-tabs" aria-label="环境监测页面">
      <button type="button" :class="{ current: page === 'monitor' }"
        :aria-current="page === 'monitor' ? 'page' : undefined" @click="page = 'monitor'">点位监测</button>
      <button type="button" :class="{ current: page === 'dispatch' }"
        :aria-current="page === 'dispatch' ? 'page' : undefined" @click="page = 'dispatch'">报警工单</button>
      <button type="button" :class="{ current: page === 'analysis' }"
        :aria-current="page === 'analysis' ? 'page' : undefined" @click="page = 'analysis'">重复异常分析</button>
    </nav>
    <EnvironmentAnalysis v-if="page === 'analysis'" :initial-mode="activeDevice?.mode ?? 'live'"
      @auth-expired="emit('auth-expired')" />
    <EnvironmentDispatch v-else-if="page === 'dispatch'" :initial-mode="activeDevice?.mode ?? 'live'"
      @auth-expired="emit('auth-expired')" />
    <div v-else class="monitor">
      <el-alert v-if="refreshError" type="error" :title="refreshError" :closable="false" />
      <div v-if="devices.length" class="monitor-toolbar">
        <el-select v-model="selectedId" aria-label="选择监测设备" @visible-change="refreshDeviceChoices">
          <el-option v-for="device in devices" :key="device.id" :value="device.id"
            :label="deviceLabel(device)" />
        </el-select>
        <el-button v-if="activeDevice" :disabled="pending" @click="openSettings(activeDevice)">配置</el-button>
        <el-button v-if="activeDevice" :disabled="pending" @click="openNoticeSettings">通知配置</el-button>
        <el-button v-if="activeDevice?.mode === 'live'" :disabled="pending" @click="rotateKey">更换密钥</el-button>
        <el-button v-if="activeDevice?.mode === 'live'" :disabled="pending" @click="revokeDeviceKey">撤销密钥</el-button>
        <el-button v-if="activeDevice?.mode === 'live'" :disabled="pending" @click="changeDeviceStatus">{{ activeDevice.enabled ? '停用设备' : '启用设备' }}</el-button>
      </div>
      <el-empty v-else-if="monitorDeviceId" description="当前未找到指定的监测设备。">
        <el-button :disabled="pending" @click="act(() => loadDevices())">重新加载</el-button>
      </el-empty>
      <el-empty v-else-if="!refreshError" description="暂无监测设备，可先新建模拟设备演示。" />
      <template v-if="activeDevice">
        <div class="monitor-status">
          <strong>{{ activeDevice.name }} · {{ activeDevice.location }}</strong>
          <el-tag v-if="activeDevice.mode === 'demo'" type="warning">模拟数据</el-tag>
          <el-tag v-else :type="activeDevice.online ? 'success' : 'info'">{{ activeDevice.online ? '设备在线' : '设备离线' }}</el-tag>
          <el-tag v-if="latest" :type="currentAlarms.length ? 'danger' : 'success'">{{ currentAlarms.length ? currentAlarms.length + ' 项报警中' : '无活动报警' }}</el-tag>
          <small>最近采样 {{ formatTime(latest?.received_at) }}</small>
          <small v-if="activeDevice.mode === 'live'">{{ activeDevice.enabled ? '已启用' : '已停用' }} · 密钥有效期至 {{ formatTime(activeDevice.key_expires_at) }}</small>
        </div>
        <div v-if="secret" class="monitor-card secret">
          <strong>设备密钥只在此处显示</strong>
          <label>设备编号 <input :value="secret.id" readonly @focus="($event.target as HTMLInputElement).select()" /></label>
          <label>设备密钥 <input :value="secret.key" readonly @focus="($event.target as HTMLInputElement).select()" /></label>
          <el-button size="small" @click="secret = undefined">已记录</el-button>
        </div>
        <div class="monitor-metrics">
          <article v-for="metric in metricKeys" :key="metric" class="monitor-card"
            :class="{ 'over-limit': overLimit[metric] }">
            <h2>{{ metrics[metric] }}</h2>
            <p class="monitor-reading">{{ latest ? formatLatest(latest[metric]) : '—' }} <small>{{ units[metric] }}</small>
              <small v-if="overLimit[metric]"> {{ metric === 'temperature' ? '超温' : '湿度超限' }}</small>
            </p>
            <p class="monitor-help">高于 {{ metric === 'temperature' ? temperatureLimit : activeDevice.humidity_limit }} {{ units[metric] }}，持续 {{ metric === 'temperature' ? temperatureHold : activeDevice.hold_seconds }} 秒触发报警</p>
            <template v-if="metric === 'temperature'">
              <p class="monitor-help" v-if="activeDevice.temperature_rule">
                知识库 · {{ activeDevice.temperature_rule.name }} · {{ activeDevice.temperature_rule.filename }}
              </p>
              <p v-else class="monitor-help">手动设置</p>
              <p v-if="activeDevice.temperature_rule?.stale" class="monitor-help rule-warning">
                来源资料中无法确认原规则，当前沿用上一次有效值。请检查资料或重新选择规则。
              </p>
            </template>
            <svg v-if="readings.length" class="monitor-trend" role="img" :aria-label="'最近 ' + readings.length + ' 个样本的' + metrics[metric] + '走势'"
                 viewBox="0 0 320 68" preserveAspectRatio="none">
              <path d="M4 16H316 M4 39H316 M4 62H316" fill="none" stroke="#dce8e3" />
              <path :d="chartPath(metric)" fill="none" stroke="#08796c" stroke-width="2"
                        stroke-linejoin="round" stroke-linecap="round" vector-effect="non-scaling-stroke" />
            </svg>
            <small v-if="readings.length" class="monitor-help">最近 {{ readings.length }} 条样本 · 按采样顺序排列</small>
          </article>
        </div>
        <section v-if="activeDevice.mode === 'demo'" class="monitor-card simulator">
          <h2>模拟采集</h2>
          <p class="monitor-help">每 2 秒发送一次设定读数，可在运行中改变读数来演示超限与恢复。</p>
          <div class="monitor-toolbar">
            <label>温度（℃）<el-input-number v-model="simulation.temperature" :min="-40" :max="85" :precision="1" /></label>
            <label>相对湿度（%RH）<el-input-number v-model="simulation.humidity" :min="0" :max="100" :precision="1" /></label>
          </div>
          <div class="monitor-actions">
            <el-button @click="applyPreset('normal')">正常读数</el-button>
            <el-button :disabled="temperatureLimit >= 85" @click="applyPreset('temperature')">温度超限</el-button>
            <el-button :disabled="activeDevice.humidity_limit >= 100" @click="applyPreset('humidity')">湿度超限</el-button>
            <el-button :type="simulating ? 'warning' : 'primary'" @click="toggleSimulation">{{ simulating ? '停止模拟' : '开始模拟' }}</el-button>
          </div>
        </section>
        <section class="monitor-card">
          <h2>报警记录</h2>
          <el-table :data="snapshot?.alarms ?? []" empty-text="暂无报警">
            <el-table-column label="报警项目" min-width="160">
              <template #default="{ row }">
                {{ metrics[row.metric as Metric] }} · {{ formatNumber(row.reading) }} {{ units[row.metric as Metric] }}
                <div class="monitor-help">{{ formatTime(row.opened_at) }} · 上限 {{ formatNumber(row.threshold_value) }}</div>
                <div v-if="row.temperature_rule" class="monitor-help"
                  :title="row.temperature_rule.filename + ' · ' + row.temperature_rule.location">
                  知识库 · {{ row.temperature_rule.name }}
                </div>
                <div v-else-if="row.metric === 'temperature'" class="monitor-help">手动设置</div>
              </template>
            </el-table-column>
            <el-table-column label="环境状态" min-width="150">
              <template #default="{ row }">
                <el-tag :type="row.recovered_at === null ? 'danger' : 'success'">{{ row.recovered_at === null ? '仍在报警' : '已恢复' }}</el-tag>
                <div v-if="row.recovered_at !== null" class="monitor-help">{{ formatTime(row.recovered_at) }}</div>
              </template>
            </el-table-column>
            <el-table-column label="处理记录" min-width="155">
              <template #default="{ row }">
                <el-tag>{{ orderStates[row.state as OrderState] }}</el-tag>
                <div v-if="row.resolved_at !== null">{{ row.resolution }}</div>
                <div v-if="row.resolved_at !== null" class="monitor-help">{{ row.resolved_by }} · {{ formatTime(row.resolved_at) }}</div>
              </template>
            </el-table-column>
            <el-table-column label="通知" min-width="135">
              <template #default="{ row }">
                <div v-if="row.notification">
                  {{ row.notification.owner ?? '负责人账号不可用' }}
                  <div v-for="(state, kind) in row.notification.events" :key="kind" class="monitor-help">
                    {{ kind === 'opened' ? '新报警' : '未处理提醒' }} · 站内{{ emailStatus[String(state)] ? ' / ' + emailStatus[String(state)] : '' }}
                  </div>
                </div>
                <span v-else class="monitor-help">未分配</span>
              </template>
            </el-table-column>
            <el-table-column label="操作" min-width="190">
              <template #default="{ row }">
                <el-button link type="primary" :disabled="advising || !activeDevice?.kb_id" @click="showAdvice(row)">查看处理建议</el-button>
                <el-button link @click="workOrder = row">查看工单</el-button>
              </template>
            </el-table-column>
          </el-table>
          <p v-if="!activeDevice.kb_id" class="monitor-help">在设备配置中关联知识库后，可查询对应的处理流程。</p>
        </section>
      </template>
    </div>
    <el-dialog v-model="settingsOpen" :title="editing ? '设备配置' : '新建设备'" width="min(520px, 94vw)">
      <form class="monitor-form" @submit.prevent="saveSettings">
        <label v-if="!editing">数据来源
          <el-radio-group v-model="mode"><el-radio value="demo">模拟数据</el-radio><el-radio value="live">真实采集</el-radio></el-radio-group>
        </label>
        <label>场景名称 <el-input v-model="settings.name" maxlength="80" /></label>
        <label>设备位置 <el-input v-model="settings.location" maxlength="120" /></label>
        <label>关联知识库
          <el-select v-model="settings.kb_id" clearable :value-on-clear="null" placeholder="可稍后配置" @change="changeRuleBook">
            <el-option v-for="book in books" :key="book.id" :value="book.id" :label="book.name" />
          </el-select>
        </label>
        <fieldset class="rule-settings">
          <legend>温度报警来源</legend>
          <el-radio-group v-model="temperatureSource">
            <el-radio value="manual">手动设置</el-radio>
            <el-radio value="knowledge">知识库规则</el-radio>
          </el-radio-group>
          <label v-if="temperatureSource === 'manual'">温度上限（℃）
            <el-input-number v-model="settings.temperature_limit" :min="-40" :max="85" :precision="1" />
          </label>
          <template v-else>
            <p v-if="!settings.kb_id" class="monitor-help">先选择一个关联知识库。</p>
            <p v-else-if="loadingRules" class="monitor-help" role="status">正在读取知识库规则…</p>
            <template v-else-if="rulesError">
              <el-alert type="error" :title="rulesError" :closable="false" />
              <el-button class="rule-action" @click="loadTemperatureRules">重新读取</el-button>
            </template>
            <template v-else>
              <label v-if="ruleChoices.length">选择温度规则
                <el-select v-model="selectedRuleId" aria-label="选择温度规则" placeholder="请选择温度规则">
                  <el-option v-for="rule in ruleChoices" :key="rule.id" :value="rule.id"
                    :label="rule.name + ' · ' + rule.threshold + ' ℃ / ' + rule.hold_seconds + ' 秒' + (rule.stale ? '（已保存版本）' : '')" />
                </el-select>
              </label>
              <template v-if="!availableRules.length">
                <p class="monitor-help">这个知识库中没有找到适用的温度报警规则。</p>
                <el-button class="rule-action" :disabled="pending" @click="importTemperatureExample">生成并加入规则示例</el-button>
              </template>
            </template>
            <div v-if="selectedRule" class="rule-source">
              <strong>高于 {{ selectedRule.threshold }} ℃，持续 {{ selectedRule.hold_seconds }} 秒报警</strong>
              <span class="monitor-help">{{ selectedRule.filename }} · {{ selectedRule.location }} · 版本 {{ selectedRule.version }}</span>
              <blockquote>{{ selectedRule.excerpt }}</blockquote>
              <p v-if="selectedRule.stale" class="monitor-help rule-warning">来源资料中无法确认原规则，当前沿用上一次有效值。请检查资料或重新选择规则。</p>
              <p v-if="!selectedRule.stale" class="monitor-help">上限和持续时间随来源文档中的同名规则自动更新。</p>
              <p v-if="selectedRule.demo_only" class="monitor-help">此规则仅供模拟设备使用。</p>
            </div>
          </template>
        </fieldset>
        <label>相对湿度上限（%RH）<el-input-number v-model="settings.humidity_limit" :min="0" :max="100" :precision="1" /></label>
        <label>{{ temperatureSource === 'manual' ? '手动报警持续超限（秒）' : '湿度持续超限（秒）' }}
          <el-input-number v-model="settings.hold_seconds" :min="0" :max="600" :precision="0" />
        </label>
        <el-button type="primary" native-type="submit" :loading="pending"
          :disabled="temperatureSource === 'knowledge' && (!selectedRule || loadingRules || (mode === 'live' && selectedRule.demo_only))">保存</el-button>
      </form>
    </el-dialog>
    <el-dialog v-model="noticeOpen" title="通知配置" width="min(520px, 94vw)">
      <form v-if="noticeForm" class="monitor-form" @submit.prevent="saveNoticeSettings">
        <label>负责人
          <el-select v-model="noticeForm.owner_id" clearable :value-on-clear="null" placeholder="选择系统账号" @change="emailValue = ''">
            <el-option v-for="user in owners" :key="user.id" :value="user.id"
              :label="user.department ? user.username + ' · ' + user.department : user.username" />
          </el-select>
        </label>
        <template v-if="noticeForm.owner_id">
          <label v-if="activeDevice?.mode === 'live'">负责人邮箱（选填）
            <el-input v-model="emailValue" type="email" maxlength="254" placeholder="例如 duty@company.com" />
          </label>
          <p v-if="activeDevice?.mode === 'live' && emailValue && !noticeForm.smtp_ready" class="monitor-help">
            后端尚未配置邮件服务，负责人可以先在站内查看通知。
          </p>
          <label class="reminder-check"><input v-model="reminderEnabled" type="checkbox" /> 异常持续且未记录处理时，再提醒一次</label>
          <label v-if="reminderEnabled">提醒等待时间（秒）
            <el-input-number v-model="reminderSeconds" :min="15" :max="86400" :precision="0" />
          </label>
        </template>
        <p class="monitor-help">新报警和待派工工单会自动派给此人。原负责人停用后，尚未接单的系统派单会转给同部门的新负责人。模拟设备只发站内通知。</p>
        <el-button type="primary" native-type="submit" :loading="pending">保存通知配置</el-button>
      </form>
    </el-dialog>
    <el-dialog v-model="adviceOpen" title="知识库处理建议" width="min(660px, 94vw)">
      <p v-if="advising" role="status">正在查询关联知识库…</p>
      <el-alert v-else-if="adviceError" type="error" :title="adviceError" :closable="false" />
      <template v-else-if="advice">
        <el-tag :type="advice.citation_status === 'verified' ? 'success' : 'info'">{{ advice.citation_status === 'verified' ? '引用已核验' : '暂无已核验引用' }}</el-tag>
        <p v-if="advice.general_guidance" class="monitor-help">以下为知识库中可核验的通用处理步骤，本次报警的具体报修条件仍需核对。</p>
        <p class="guidance-answer">{{ advice.answer || '知识库没有返回处理建议。' }}</p>
        <p v-if="advice.truncated" class="monitor-help">此处显示摘要，可在关联知识库的会话记录查看全文。</p>
        <ul v-if="advice.citations.length">
          <li v-for="citation in advice.citations" :key="citation.number">[{{ citation.number }}] {{ citation.filename }} {{ citation.location }}</li>
        </ul>
      </template>
    </el-dialog>
    <EnvironmentWorkOrder :alarm="workOrder" @close="workOrder = null" @changed="refresh()"
      @auth-expired="emit('auth-expired')" />
  </section>
</template>

<style scoped>
.monitor { display: grid; gap: 16px; padding: 8px clamp(16px, 4vw, 50px) 32px; }
.monitor-toolbar, .monitor-status, .monitor-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.monitor-toolbar :deep(.el-select) { width: min(320px, 100%); }
.monitor-status small, .monitor-help { color: #5f7771; font-size: 13px; line-height: 1.55; }
.monitor-actions :deep(.el-button + .el-button), .monitor-toolbar :deep(.el-button + .el-button) { margin-left: 0; }
.monitor-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr)); gap: 14px; }
.monitor-card { min-width: 0; padding: 16px; border: 1px solid #dce8e3; border-radius: 11px; background: #fff; }
.monitor-card h2 { font-size: 17px; margin-bottom: 10px; }
.monitor-reading { font-size: 34px; font-weight: 700; font-variant-numeric: tabular-nums; }
.monitor-reading small { font-size: 15px; }
.monitor-card.over-limit { border-color: #b42318; }
.over-limit .monitor-reading { color: #b42318; }
.monitor-trend { display: block; width: 100%; height: 68px; margin-top: 8px; }
.simulator { background: #fffaf0; }
.simulator .monitor-toolbar, .simulator .monitor-actions { margin-top: 10px; }
.monitor-toolbar label, .monitor-form label, .secret label { display: grid; gap: 6px; }
.monitor-form, .secret { display: grid; gap: 12px; }
.rule-settings { display: grid; min-width: 0; gap: 8px; margin: 0; padding: 10px; border: 1px solid #dce8e3; border-radius: 8px; }
.rule-settings legend { padding: 0 4px; }
.rule-settings p, .rule-source blockquote { margin: 0; }
.rule-source { display: grid; gap: 5px; padding: 9px 10px; background: #f4f8f6; border-radius: 6px; overflow-wrap: anywhere; }
.rule-source blockquote { white-space: pre-wrap; font-size: 0.875rem; }
.rule-warning { color: #925214; }
.rule-action { justify-self: start; }
.monitor-form .reminder-check { display: flex; align-items: center; }
.secret input { min-width: 0; width: min(100%, 420px); padding: 6px 8px; }
.guidance-answer { margin-top: 12px; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.7; }
</style>
