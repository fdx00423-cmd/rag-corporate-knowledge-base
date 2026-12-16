<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { computed, ref } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { ApiError, api, json, ticketKnowledgeLabels, ticketStatusLabels, type Confidence, type ReviewTicket } from './api'

const props = defineProps<{ conversationId: string; messageId: number; ticket?: ReviewTicket
  canChoose?:boolean; evidenceText?:string; score?:Confidence | null }>()
const emit = defineEmits<{ change: [ticket: ReviewTicket]; 'auth-expired': [] }>()
const busy = ref(false)
const returnOpen = ref(false)
const knowledge = ref('')
const note = ref('')
const choices = ref<{departments:string[];question:string;revision:number}>()
const destination = ref('')
const handoff = computed(() => {
  const t = props.ticket
  if (!t?.department_only) return ''
  if (t.status === 'closed') return '你已确认问题解决，工单已关闭。'
  if (t.status === 'resolved') return '已收到人工答复，请确认是否解决了你的问题。'
  if (t.status === 'in_progress') return t.return_note ? '问题已退回，正在继续处理。' : '已接单，处理结果会发回这里。'
  if (!t.department) return '现有资料不足，已登记工单。暂时无法确定受理部门。'
  if (!t.assignee) return '工单已登记至' + t.department + '，等待可接单的管理员。'
  return '现有资料不足，已转派给' + t.department + '的 ' + t.assignee + '。答复会发回这里。'
})

async function chooseDepartment() {
  const t = props.ticket
  if (!t || busy.value) return
  busy.value = true
  try {
    destination.value = ''
    choices.value = await api('/review-tickets/' + t.id + '/department')
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) emit('auth-expired')
    ElMessage.error(error instanceof Error ? error.message : '无法读取受理部门')
  } finally { busy.value = false }
}

async function route() {
  const t = props.ticket, options = choices.value, department = destination.value
  if (!t || !options || !department || busy.value) return
  await act(() => api<ReviewTicket>('/review-tickets/' + t.id + '/department',
    json('PUT', { revision:options.revision, department })))
  choices.value = undefined
}

async function act(action: () => Promise<ReviewTicket>) {
  if (busy.value) return
  busy.value = true
  try {
    emit('change', await action())
    returnOpen.value = false
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) emit('auth-expired')
    ElMessage.error(error instanceof Error ? error.message : '工单操作失败')
  } finally {
    busy.value = false
  }
}

function submit() {
  return act(() => api<ReviewTicket>(`/conversations/${props.conversationId}/messages/${props.messageId}/review-ticket`, { method: 'POST' }))
}

function refresh() {
  const ticket = props.ticket
  if (ticket) return act(() => api<ReviewTicket>('/review-tickets/' + ticket.id))
}

useLiveRefresh(async () => {
  const ticket = props.ticket
  if (!ticket || (ticket.status === 'closed' && !['supplement', 'review', 'indexing'].includes(ticket.knowledge_stage || '')) || busy.value || returnOpen.value) return
  const latest = await api<ReviewTicket>('/review-tickets/' + ticket.id)
  if (props.ticket === ticket && !busy.value && (latest.revision !== ticket.revision || latest.knowledge_stage !== ticket.knowledge_stage)) emit('change', latest)
})

async function respond(action: 'close' | 'return') {
  const ticket = props.ticket
  if (!ticket) return
  if (action === 'close' && !ticket.department_only) {
    try {
      await ElMessageBox.confirm(knowledge.value === 'publish' ? '确认答复已解决问题，并提交补充知识建议？' : '确认问题已解决？', '关闭人工工单', { confirmButtonText: '确认关闭', cancelButtonText: '取消' })
    } catch {
      return
    }
  }
  await act(() => api<ReviewTicket>('/review-tickets/' + ticket.id,
    json('PATCH', { action, knowledge: knowledge.value || 'review', revision: ticket.revision, note: action === 'return' ? note.value : '' })))
}
</script>

<template>
  <div v-if="ticket" class="review-card">
    <strong v-if="handoff" role="status" class="handoff-status">{{ handoff }}</strong>
    <div class="answer-ticket">
      <strong>人工工单</strong>
      <el-tag effect="plain">{{ ticketStatusLabels[ticket.status] }}</el-tag>
      <el-tag v-if="ticket.knowledge_stage" effect="plain">{{ ticketKnowledgeLabels[ticket.knowledge_stage] }}</el-tag>
      <el-button link type="primary" :disabled="busy" @click="refresh">刷新工单</el-button>
    </div>
    <p class="admin-help">工单号 {{ ticket.id }}</p>
    <div v-if="canChoose && ticket.department_only && ticket.status==='pending' && !ticket.department && !ticket.assignee">
      <el-button v-if="!choices" :loading="busy" @click="chooseDepartment">选择受理部门</el-button>
      <template v-else-if="choices.departments.length">
        <p>确认后，所选部门将收到你的账号名和以下问题。提交前请核对可共享范围。</p>
        <p class="review-result">{{ choices.question }}</p>
        <form class="review-assignment" @submit.prevent="route">
          <select v-model="destination" aria-label="受理部门" class="admin-select" :disabled="busy">
            <option value="" disabled>请选择部门</option>
            <option v-for="name in choices.departments" :key="name" :value="name">{{name}}</option>
          </select>
          <el-button native-type="submit" type="primary" :loading="busy" :disabled="!destination">确认转派</el-button>
          <el-button :disabled="busy" @click="choices=undefined">取消</el-button>
        </form>
      </template>
      <p v-else>暂无可受理的部门。<el-button link @click="chooseDepartment">重新查询</el-button></p>
    </div>
    <p v-if="!ticket.department_only || ticket.status !== 'pending'">责任部门 {{ ticket.department || (ticket.department_only ? '待确定责任部门' : '总管理员队列') }} · 接单负责人 {{ ticket.assignee || (ticket.status === 'closed' ? '未登记' : ticket.department_only ? '等待可接单的部门管理员' : '待分派') }}</p>
    <p v-if="ticket.retest_failed && ticket.knowledge_stage === 'supplement'">原题复测未通过，已退回部门复核。</p>
    <p v-if="ticket.handler">实际处理人 {{ ticket.handler }}</p>
    <div v-if="ticket.result && (ticket.return_note || ticket.result !== evidenceText)" class="review-result">
      <strong>{{ ticket.status === 'in_progress' || ticket.status === 'pending' ? '上次处理结果' : '处理结果' }}</strong>
      <p>{{ ticket.result }}</p>
    </div>
    <details v-if="ticket.department_only && !evidenceText && score">
      <summary>查看原机器评分和转派依据</summary>
      <p>机器回答评分 {{score.score}} 分。{{score.reasons.join('、')}}</p>
    </details>
    <p v-if="ticket.return_note" class="review-result">退回原因 {{ ticket.return_note }}</p>
    <div v-if="ticket.status === 'resolved'" class="editor-actions">
      <el-button size="small" :disabled="busy" @click="note = ''; returnOpen = true">退回继续处理</el-button>
      <select v-if="!ticket.department_only" v-model="knowledge" aria-label="结单知识处理建议"><option disabled value="">选择知识处理建议</option><option value="publish">建议补充知识</option><option value="existing">已有资料覆盖</option><option value="individual">仅适用本次</option></select>
      <el-button size="small" type="primary" :disabled="busy || (!ticket.department_only && !knowledge)" @click="respond('close')">{{ knowledge === 'publish' ? '确认解决并建议补知识' : '确认解决并关闭' }}</el-button>
    </div>
  </div>
  <el-button v-else link type="primary" class="review-request" :loading="busy" @click="submit">转人工</el-button>

  <el-dialog v-model="returnOpen" title="退回人工工单" width="min(500px, 94vw)" :close-on-click-modal="!busy">
    <form class="editor" @submit.prevent="respond('return')">
      <label :for="'review-return-note-' + messageId">还有哪些问题需要处理</label>
      <el-input :id="'review-return-note-' + messageId" v-model="note" type="textarea" :rows="4" maxlength="1000" :disabled="busy" />
      <div class="editor-actions">
        <el-button native-type="button" :disabled="busy" @click="returnOpen = false">取消</el-button>
        <el-button type="primary" native-type="submit" :disabled="!note.trim()" :loading="busy">提交退回</el-button>
      </div>
    </form>
  </el-dialog>
</template>

<style scoped>
.handoff-status { font-size:15px; color:#195949; line-height:1.6 }
.review-card summary { cursor:pointer; color:#526b65 }
.review-assignment { margin-top:8px }
</style>
