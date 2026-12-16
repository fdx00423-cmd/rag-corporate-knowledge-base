<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ElAlert, ElEmpty, ElMessage } from 'element-plus'
import 'element-plus/es/components/alert/style/css'
import 'element-plus/es/components/empty/style/css'
import { api, ApiError } from './api'
import EnvironmentWorkOrder from './EnvironmentWorkOrder.vue'
import { orderStateLabel, type OrderEventAction, type OrderState } from './environmentWorkOrders'

type Metric = 'temperature' | 'humidity'
interface Notice {
  mine: boolean | number; owner: string
  id: string; device_id: string; device_name: string; location: string
  mode: 'live' | 'demo'; metric: Metric; reading: number; threshold_value: number
  kind: 'opened' | 'reminder'; created_at: number; read_at: number | null
  opened_at: number; recovered_at: number | null; resolved_at: number | null
  resolved_by: string | null; resolution: string | null; state: OrderState
  current_action: OrderEventAction | null
}
interface Guidance {
  general_guidance?: boolean
  answer: string; citation_status: string; truncated: boolean
  citations: { number: number; filename: string; location: string | null }[]
}

const props = defineProps<{ alarmId: string; departmentAdmin: boolean }>()
const emit = defineEmits<{ 'auth-expired': []; 'read': []; 'show-all': [] }>()
const notices = ref<Notice[]>([])
const failure = ref('')
const loading = ref(true)
const reading = ref(new Set<string>())
const workOrder = ref<Notice | null>(null)
const guidanceOpen = ref(false)
const guidance = ref<Guidance>()
const guidanceError = ref('')
const requesting = ref(false)
const path = '/environment/notifications'
const offset = ref(0)
const pageSize = 25
const labels = { temperature: '温度', humidity: '相对湿度' }
const units = { temperature: '℃', humidity: '%RH' }
let mounted = false

let refreshInProgress = false
let readRevision = 0
let openedLinkedOrder = false

const records = computed(() => {
  const grouped = new Map<string, Notice[]>()
  for (const item of notices.value) {
    if (!grouped.has(item.id)) grouped.set(item.id, [])
    grouped.get(item.id)!.push(item)
  }
  return [...grouped.values()]
})

function changePage(step: number) {
  if (refreshInProgress) return
  offset.value += step * pageSize
  void refresh()
}

const time = (seconds: number) => new Date(seconds * 1000).toLocaleString('zh-CN', { hour12: false })
const measure = (reading: number, metric: Metric) =>
  new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 }).format(reading) + ' ' + units[metric]
const alarmPath = (notice: Notice) => '/environment/devices/' + notice.device_id + '/alarms/' + notice.id

function showError(error: unknown) {
  if (error instanceof ApiError && error.status === 401) emit('auth-expired')
  return error instanceof Error ? error.message : '请求失败'
}

async function refresh() {
  if (refreshInProgress) return
  refreshInProgress = true
  const revision = readRevision
  try {
    const filter = props.alarmId ? '?alarm_id=' + encodeURIComponent(props.alarmId) : '?offset=' + offset.value
    const data = await api<Notice[]>(path + filter)
    if (mounted && revision === readRevision) {
      notices.value = data
      failure.value = ''
      if (props.alarmId && !openedLinkedOrder) {
        const linked = data.find(item => item.id === props.alarmId)
        if (linked) {
          openedLinkedOrder = true
          openOrder(linked)
        }
      }
    }
  } catch (error) {
    if (mounted) failure.value = showError(error)
  } finally {
    refreshInProgress = false
    loading.value = false
  }
}

async function markRead(item: Notice) {
  if (reading.value.has(item.id) || !notices.value.some(notice => notice.id === item.id && notice.read_at === null)) return
  reading.value.add(item.id)
  try {
    await api(path + '/' + item.id + '/read', { method: 'POST' })
    readRevision++
    for (const notice of notices.value) {
      if (notice.id === item.id && notice.read_at === null) notice.read_at = Date.now() / 1000
    }
    emit('read')
  } catch (error) {
    if (mounted) ElMessage.error(showError(error))
  } finally {
    reading.value.delete(item.id)
  }
}

function openOrder(item: Notice) {
  workOrder.value = item
  void markRead(item)
}

async function ask(item: Notice) {
  if (requesting.value) return
  void markRead(item)
  requesting.value = true
  guidance.value = undefined
  guidanceError.value = ''
  guidanceOpen.value = true
  try {
    guidance.value = await api<Guidance>(alarmPath(item) + '/guidance', { method: 'POST' })
  } catch (error) {
    if (mounted) guidanceError.value = showError(error)
  } finally {
    requesting.value = false
  }
}

function orderChanged() {
  void refresh()
  emit('read')
}

useLiveRefresh(async () => { if (!reading.value.size) await refresh() }, 3000)
onMounted(() => {
  mounted = true
  void refresh()

})
onUnmounted(() => {
  mounted = false

})
</script>

<template>
  <section class="main-pane" aria-label="环境通知">
    <header class="topbar">
      <div><h1>环境通知</h1><p class="book-description">{{ departmentAdmin ? '查看本人和本部门负责的报警。' : '查看派给你的报警。' }}维修完成后可直接提交原因和处理结果。</p></div>
      <el-button v-if="alarmId" @click="emit('show-all')">查看全部</el-button>
    </header>
    <div class="inbox-list">
      <el-alert v-if="failure" :title="failure" type="error" :closable="false" />
      <p v-else-if="loading" role="status">正在加载通知…</p>
      <el-empty v-else-if="!records.length" :description="alarmId ? '当前账号没有收到这条报警通知' : '暂无可查看的环境通知'" />
      <article v-for="group in records.slice(0, pageSize)" :key="group[0].id" class="inbox-card">
        <header class="inbox-title">
          <h2>{{ group[0].device_name }} · {{ labels[group[0].metric] }}超限</h2>
          <el-tag v-if="group[0].mode === 'demo'" type="warning">模拟报警</el-tag>
          <el-tag :type="group[0].recovered_at === null ? 'danger' : 'success'">
            {{ group[0].recovered_at === null ? '仍在报警' : '环境已恢复' }}
          </el-tag>
          <el-tag :type="group[0].state === 'closed' ? 'success' : 'info'">
            {{ orderStateLabel(group[0].state, group[0].current_action) }}
          </el-tag>
        </header>
        <p>负责人 · {{ group[0].owner }}（{{ group[0].mine ? '本人负责' : '本部门跟进' }}）</p>
        <p>{{ group[0].location }} · {{ measure(group[0].reading, group[0].metric) }}，上限 {{ measure(group[0].threshold_value, group[0].metric) }}</p>
        <p class="notice-meta">报警于 {{ time(group[0].opened_at) }}<template v-if="group[0].recovered_at"> · 恢复于 {{ time(group[0].recovered_at) }}</template></p>
        <ul class="notice-events">
          <li v-for="item in group" :key="item.kind">
            {{ item.kind === 'reminder' ? '未处理提醒' : '派工通知' }} · {{ time(item.created_at) }}
            <el-tag v-if="item.read_at === null" size="small">未读</el-tag>
          </li>
        </ul>
        <p v-if="group[0].resolution" class="notice-meta">{{ group[0].resolved_by }} 的处理记录：{{ group[0].resolution }}</p>
        <div class="inbox-actions">
          <el-button v-if="group.some(item => item.read_at === null)" :disabled="reading.has(group[0].id)" @click="markRead(group[0])">标为已读</el-button>
          <el-button :disabled="requesting" @click="ask(group[0])">查看处理建议</el-button>
          <el-button type="primary" @click="openOrder(group[0])">查看工单</el-button>
        </div>
      </article>
      <nav v-if="!alarmId && (offset || records.length > pageSize)" class="inbox-actions" aria-label="通知分页">
        <el-button :disabled="offset === 0" @click="changePage(-1)">上一页</el-button>
        <el-button :disabled="records.length <= pageSize" @click="changePage(1)">下一页</el-button>
      </nav>
    </div>
    <el-dialog v-model="guidanceOpen" title="知识库处理建议" width="min(640px, 94vw)">
      <p v-if="requesting" role="status">正在查询知识库…</p>
      <el-alert v-else-if="guidanceError" type="error" :title="guidanceError" :closable="false" />
      <template v-else-if="guidance">
        <el-tag :type="guidance.citation_status === 'verified' ? 'success' : 'info'">{{ guidance.citation_status === 'verified' ? '引用已核验' : '暂无已核验引用' }}</el-tag>
        <p v-if="guidance.general_guidance">以下为知识库中可核验的通用处理步骤，本次报警的具体报修条件仍需核对。</p>
        <p class="inbox-guidance">{{ guidance.answer || '知识库未返回处理建议。' }}</p>
        <ul>
          <li v-for="citation in guidance.citations" :key="citation.number">[{{ citation.number }}] {{ citation.filename }} {{ citation.location }}</li>
        </ul>
      </template>
    </el-dialog>
    <EnvironmentWorkOrder :alarm="workOrder" @close="workOrder = null" @changed="orderChanged"
      @auth-expired="emit('auth-expired')" />
  </section>
</template>

<style scoped>
.inbox-list { padding: 8px clamp(16px, 4vw, 50px) 32px; display: grid; gap: 14px; }
.inbox-card { padding: 16px; border: 1px solid #dce8e3; border-radius: 11px; display: grid; gap: 8px; overflow-wrap: anywhere; }
.inbox-title, .inbox-actions { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.inbox-title h2 { font-size: 18px; }
.inbox-actions :deep(.el-button + .el-button) { margin-left: 0; }
.notice-meta, .notice-events { color: #5f7771; font-size: 13px; }
.notice-events { margin: 0; padding-left: 20px; }
.notice-events li { margin-block: 5px; }
.inbox-guidance { white-space: pre-wrap; overflow-wrap: anywhere; margin-top: 10px; line-height: 1.7; }
</style>
