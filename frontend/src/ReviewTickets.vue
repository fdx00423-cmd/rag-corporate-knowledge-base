<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { computed, onMounted, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ApiError, api, json, resumeTicket, ticketKnowledgeLabels, ticketStatusLabels, type ReviewTicket, type TicketStatus } from './api'

const props = defineProps<{ userId: number; globalAdmin: boolean; ticketId?: string }>()
const emit = defineEmits<{ 'auth-expired': [] }>()

const gapLabels = {
  supplemented: '原题知识已补充',
  indexing: '答案已保存，正在建立索引',
  index_failed: '答案已保存，索引失败',
  in_review: '关联缺口已提交补充，待复核',
  gap_resolved: '关联缺口已补充',
} as const

interface QueueTicket extends ReviewTicket {
  supplement_draft?: string
  queue_status: TicketStatus | 'supplemented'
  gap_progress: keyof typeof gapLabels | null
  graph_pending: number
  department_first: number
  username: string; question: string; created_at: string; can_work: number; reasons: string[]
}
interface Queue { items: QueueTicket[]; has_more: boolean; departments: string[] }

const ticketStatus = ref<QueueTicket['queue_status'] | 'supplement' | ''>('')
const department = ref('')
const departments = ref<string[]>([])
const tickets = ref<QueueTicket[]>([])
const selected = ref<QueueTicket>()
const dialog = ref(false)
const assignedDepartment = ref('')
const result = ref('')
type Draft = { text: string; version: number; initial: string; field: string }
const draft = ref<Draft>()
const storageError = ref(false)
function field(ticket: QueueTicket) {
  if (ticket.knowledge_stage === 'supplement' && !props.globalAdmin) return 'supplement'
  return ticket.can_work && (ticket.status === 'in_progress' || (ticket.department_only && ticket.status === 'pending')) ? 'reply' : ''
}
function initial(ticket: QueueTicket) {
  if (field(ticket) !== 'supplement') return ''
  return (ticket.department_only ? ticket.result : ticket.supplement_draft) || ''
}
function draftKey(ticket: QueueTicket) { return 'kb-ticket-draft:' + props.userId + ':' + ticket.id }
const draftConflict = computed(() => {
  const saved = draft.value, ticket = selected.value
  return !!saved && !!ticket && (saved.version !== ticket.revision || saved.field !== field(ticket) || saved.initial !== initial(ticket))
})
function storeDraft(saved?: Draft) {
  if (!selected.value) return
  draft.value = saved
  try {
    const key = draftKey(selected.value)
    if (saved) localStorage.setItem(key, JSON.stringify(saved))
    else localStorage.removeItem(key)
    storageError.value = false
  } catch { storageError.value = true }
}
function inputResult(text: string) {
  const ticket = selected.value
  if (!ticket || !field(ticket)) return
  result.value = text
  const base = draft.value?.field === field(ticket) ? draft.value : undefined
  storeDraft(text === initial(ticket) && !draftConflict.value ? undefined : {
    text, field: field(ticket), version: base?.version ?? ticket.revision, initial: base?.initial ?? initial(ticket),
  })
}
function applyDraft(keep: boolean) {
  const ticket = selected.value
  if (!ticket) return
  const text = keep && draft.value ? draft.value.text : initial(ticket)
  storeDraft()
  inputResult(text)
}
const busy = ref(false)
const offset = ref(0)
const limit = 30
const hasMore = ref(false)

function statusLabel(ticket: QueueTicket) {
  if (ticket.queue_status === 'supplemented') return '已补充'
  if (ticket.gap_progress && ticket.knowledge_stage === 'supplement') return '结单知识待部门提交'
  return ticket.knowledge_stage ? ticketKnowledgeLabels[ticket.knowledge_stage] : ticketStatusLabels[ticket.status]
}

function gapLabel(ticket: QueueTicket) {
  if (ticket.queue_status === 'supplemented') return null
  return ticket.gap_progress && gapLabels[ticket.gap_progress]
}

async function reviewDepartmentKnowledge(outcome: 'publish' | 'individual') {
  const ticket = selected.value
  if (!ticket) return
  await act(async () => {
    await api('/closure/reviews/ticket/' + ticket.id, json('POST', {
      outcome, revision: ticket.revision, department: ticket.department, audience: 'department',
      body: result.value, note: outcome === 'publish' ? '部门管理员核准部门经验' : '仅适用于本次咨询',
    }))
    storeDraft()
    dialog.value = false
    await load(offset.value)
    ElMessage.success(outcome === 'publish' ? '已提交入库，索引完成后将自动复测原题' : '已登记为个案')
  })
}

async function submitSupplement() {
  const ticket = selected.value
  if (!ticket) return
  await act(async () => {
    await api('/closure/tickets/' + ticket.id + '/supplement', json('POST', { body: result.value.trim(), revision: ticket.revision }))
    storeDraft()
    dialog.value = false
    await load(offset.value)
    ElMessage.success('已提交补充知识，等待总管理员复核')
  })
}

function formatTime(value: string) {
  return new Date(value).toLocaleString('zh-CN')
}

let generation = 0
async function load(nextOffset = 0) {
  const token = ++generation
  const query = new URLSearchParams({ limit: String(limit), offset: String(nextOffset) })
  if (props.ticketId) query.set('ticket_id', props.ticketId)
  if (ticketStatus.value) query.set('status', ticketStatus.value)
  if (department.value) query.set('department', department.value)
  const page = await api<Queue>('/admin/review-tickets?' + query)
  if (token !== generation) return
  tickets.value = page.items
  hasMore.value = page.has_more
  departments.value = page.departments.filter(name => name !== '未登记')
  offset.value = nextOffset
  const detail = selected.value
  if (dialog.value && detail) {
    const fresh = page.items.find(item => item.id === detail.id)
      ?? (await api<Queue>('/admin/review-tickets?ticket_id=' + encodeURIComponent(detail.id))).items[0]
    if (token !== generation || !dialog.value || selected.value !== detail) return
    if (!fresh) { dialog.value = false; selected.value = undefined; return }
    if (draft.value && (fresh.revision !== detail.revision || fresh.knowledge_stage !== detail.knowledge_stage ||
        field(fresh) !== field(detail) || initial(fresh) !== initial(detail))) {
      selected.value = fresh
      result.value = draft.value.field === field(fresh) ? draft.value.text : initial(fresh)
      return
    }
    detail.gap_progress = fresh.gap_progress
    detail.queue_status = fresh.queue_status
    if (!result.value && assignedDepartment.value === (detail.department || '') &&
        (fresh.revision !== detail.revision || fresh.knowledge_stage !== detail.knowledge_stage)) open(fresh)
  }
}

async function act(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  try {
    await action()
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) emit('auth-expired')
    ElMessage.error(error instanceof Error ? error.message : '工单操作失败')
  } finally {
    busy.value = false
  }
}

function open(ticket: QueueTicket) {
  selected.value = ticket
  draft.value = undefined
  storageError.value = false
  try {
    const saved = JSON.parse(localStorage.getItem(draftKey(ticket)) || 'null')
    if (saved && typeof saved.text === 'string' && typeof saved.initial === 'string' &&
        Number.isInteger(saved.version) && ['reply','supplement'].includes(saved.field)) draft.value = saved
  } catch { storageError.value = true }
  result.value = draft.value?.field === field(ticket) ? draft.value!.text : initial(ticket)
  assignedDepartment.value = ticket.department ?? ''
  dialog.value = true
}

async function update(action: 'assign' | 'accept' | 'resolve' | 'escalate') {
  const ticket = selected.value
  if (!ticket) return
  if (action === 'assign' && ticket.status === 'in_progress') {
    try {
      await ElMessageBox.confirm('负责人变更时，工单会回到待接单。', '重新分派工单',
        { confirmButtonText: '重新分派', cancelButtonText: '取消' })
    } catch {
      return
    }
  }
  await act(async () => {
    if (action === 'resolve' && ticket.graph_pending) {
      await resumeTicket(ticket.id, ticket.revision, result.value)
    } else {
      await api('/admin/review-tickets/' + ticket.id, json('PATCH', {
        action, revision: ticket.revision, department: assignedDepartment.value || null, result: result.value,
      }))
    }
    if (action === 'resolve') storeDraft()
    dialog.value = false
    await load()
    ElMessage.success({ assign: '已保存分派', accept: '已接单', resolve: '已提交结果，等待员工确认', escalate: '已转交总管理员接单' }[action])
  })
}

useLiveRefresh(async () => {
  if (busy.value) return
  await load(offset.value)
})
onMounted(() => act(async () => {
  await load()
  if (props.ticketId) {
    const ticket = tickets.value.find(row => row.id === props.ticketId)
    if (ticket) open(ticket)
    else ElMessage.info('这张工单已移出当前可处理范围')
  }
}))
</script>

<template>
  <section class="admin-content" aria-label="人工工单">
    <form v-if="!ticketId" class="confidence-filters" :inert="busy" @change="act(load)" @submit.prevent="act(load)">
      <label>状态<select v-model="ticketStatus" class="admin-select">
        <option value="">全部状态</option>
        <option value="supplemented">已补充</option>
        <option value="supplement">待部门补充知识</option>
        <option v-for="(label, value) in ticketStatusLabels" :key="value" :value="value">{{ value === 'closed' ? '答疑已办结' : label }}</option>
      </select></label>
      <label v-if="globalAdmin">责任部门<select v-model="department" class="admin-select">
        <option value="">全部队列</option>
        <option v-for="name in departments" :key="name" :value="name">{{ name }}</option>
      </select></label>
      <el-button native-type="submit" :loading="busy">刷新工单</el-button>
    </form>

    <el-table :data="tickets" empty-text="暂无人工工单">
      <el-table-column prop="question" label="用户问题" min-width="190" show-overflow-tooltip />
      <el-table-column prop="username" label="提问人" min-width="100" show-overflow-tooltip />
      <el-table-column v-if="globalAdmin" label="责任部门" min-width="120">
        <template #default="{ row }">{{ row.department || (row.department_only ? '待确定责任部门' : '总管理员队列') }}</template>
      </el-table-column>
      <el-table-column label="接单负责人" min-width="125">
        <template #default="{ row }">{{ row.assignee || '—' }}</template>
      </el-table-column>
      <el-table-column label="处理人" min-width="110">
        <template #default="{ row }">{{ row.handler || '—' }}</template>
      </el-table-column>
      <el-table-column label="状态" min-width="115">
        <template #default="{ row }">
          <div>{{ statusLabel(row) }}</div>
          <small v-if="gapLabel(row)">{{ gapLabel(row) }}</small>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="85">
        <template #default="{ row }"><el-button link type="primary" @click="open(row)">{{ !globalAdmin && row.knowledge_stage === 'supplement' ? '补充知识' : '详情' }}</el-button></template>
      </el-table-column>
    </el-table>

    <div v-if="!ticketId" class="confidence-pager">
      <el-button :disabled="busy || offset === 0" @click="act(() => load(offset - limit))">上一页</el-button>
      <span>第 {{ offset / limit + 1 }} 页</span>
      <el-button :disabled="busy || !hasMore" @click="act(() => load(offset + limit))">下一页</el-button>
    </div>

    <el-dialog append-to-body v-model="dialog" title="人工工单详情" width="min(640px, 94vw)" :close-on-click-modal="!busy">
      <div v-if="selected" class="editor">
        <p class="admin-help">{{ selected.id }} · {{ selected.username }} · {{ formatTime(selected.created_at) }}</p>
        <p class="review-result">{{ selected.question }}</p>
        <p>{{ statusLabel(selected) }} · {{ selected.department || (selected.department_only ? '待确定责任部门' : '总管理员队列') }}</p>
        <p v-if="gapLabel(selected)">{{ gapLabel(selected) }}</p>
        <p>接单负责人 {{ selected.assignee || (selected.status === 'closed' ? '未登记' : '待分派') }}</p>
        <p v-if="selected.handler">实际处理人 {{ selected.handler }} · {{ selected.accepted_at ? formatTime(selected.accepted_at) : '' }}</p>
        <p v-if="selected.resolved_at">提交结果 {{ formatTime(selected.resolved_at) }}</p>
        <p v-if="selected.closed_at">答疑办结时间 {{ formatTime(selected.closed_at) }}</p>
        <div v-if="selected.result" class="review-result">
          <strong>{{ selected.status === 'pending' || selected.status === 'in_progress' ? '上次处理结果' : '处理结果' }}</strong>
          <p>{{ selected.result }}</p>
        </div>
        <div v-if="draftConflict && draft" role="status" class="review-result">
          <strong>工单已有更新，请核对最新内容和我的草稿</strong>
          <p>最新内容 · {{ initial(selected) || selected.result || statusLabel(selected) }}</p>
          <p>我的草稿 · {{ draft.text || '（空白）' }}</p>
          <el-button v-if="draft.field === field(selected)" @click="applyDraft(true)">继续使用我的草稿</el-button>
          <el-button @click="applyDraft(false)">采用最新内容</el-button>
        </div>
        <p v-else-if="draft && !storageError" role="status">我的草稿已保存在此浏览器</p>
        <p v-if="storageError" role="alert">浏览器无法读写草稿，关闭前请复制需要保留的内容。</p>
        <form v-if="!globalAdmin && selected.department_only && selected.knowledge_stage === 'supplement'" class="editor" @submit.prevent="reviewDepartmentKnowledge('publish')">
          <p v-if="selected.retest_failed">原题复测未通过。请核对草稿是否回答原问题，以及原提问人能否读取依据。</p>
          <label for="department-draft">核对经验草稿，发布后仅本部门可见</label>
          <el-input id="department-draft" :model-value="result" @update:model-value="inputResult" type="textarea" :rows="4" maxlength="20000" />
          <div class="editor-actions">
            <el-button native-type="button" :loading="busy" @click="reviewDepartmentKnowledge('individual')">仅适用本次</el-button>
            <el-button native-type="submit" type="primary" :loading="busy" :disabled="!result.trim() || draftConflict">确认发布到本部门</el-button>
          </div>
        </form>
        <form v-else-if="!globalAdmin && selected.knowledge_stage === 'supplement'" class="editor" @submit.prevent="submitSupplement">
          <label for="knowledge-supplement">可供同事复用的正式答复</label>
          <p>{{ selected.supplement_draft ? '已从处理结果提取草稿，请核对适用条件并编辑后提交。' : '请根据处理结果填写通用答复，并核对适用条件。' }}</p>
          <el-input id="knowledge-supplement" :model-value="result" @update:model-value="inputResult" type="textarea" :rows="4" maxlength="1000" show-word-limit />
          <el-button native-type="submit" type="primary" :loading="busy" :disabled="!result.trim() || draftConflict">提交总管理员复核</el-button>
        </form>
        <p v-if="globalAdmin && selected.knowledge_stage === 'review'">请在「业务督办 → 结单知识复核」核对并处理。</p>
        <div v-if="selected.return_note" class="review-result"><strong>员工退回原因</strong><p>{{ selected.return_note }}</p></div>

        <div v-if="globalAdmin && !selected.department_only && !selected.department_first && (selected.status === 'pending' || selected.status === 'in_progress')" class="review-assignment">
          <label for="review-assignment">分派到</label>
          <select id="review-assignment" v-model="assignedDepartment" class="admin-select" :disabled="busy">
            <option value="">总管理员队列</option>
            <option v-for="name in departments" :key="name" :value="name">{{ name }}</option>
          </select>
          <el-button :loading="busy" @click="update('assign')">分派</el-button>
        </div>
        <form v-if="selected.can_work && (selected.status === 'in_progress' || (selected.department_only && selected.status === 'pending'))" class="editor" @submit.prevent="update('resolve')">
          <label for="review-result">提交给员工的处理结果</label>
          <el-input id="review-result" :model-value="result" @update:model-value="inputResult" type="textarea" maxlength="4000" :rows="4" :disabled="busy" />
          <div class="editor-actions">
            <el-button v-if="!globalAdmin && !selected.department_only" native-type="button" :loading="busy" @click="update('escalate')">无法解决，转交总管理员</el-button>
            <el-button type="primary" native-type="submit" :loading="busy" :disabled="!result.trim() || draftConflict">提交结果</el-button>
          </div>
        </form>
        <div v-if="selected.can_work && selected.status === 'pending'" class="editor-actions">
          <el-button :type="selected.department_only ? 'default' : 'primary'" :loading="busy" @click="update('accept')">接单</el-button>
          <span v-if="selected.department_only" class="admin-help">需要调查时先接单。已有明确答复时可直接提交结果。</span>
        </div>
      </div>
    </el-dialog>
  </section>
</template>
