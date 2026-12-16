<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { computed, onMounted, ref, watch } from 'vue'
import { ElMessage, ElMessageBox } from 'element-plus'
import { Checked } from '@element-plus/icons-vue'
import { ApiError, api, json, type Citation, type CitationContext, type Knowledge } from './api'

import EvaluationRemediation from './EvaluationRemediation.vue'
import FeedbackAdmin from './FeedbackAdmin.vue'
import ReviewTickets from './ReviewTickets.vue'
import GapAdmin from './GapAdmin.vue'
import EnvironmentWorkOrder from './EnvironmentWorkOrder.vue'
import type { AlarmTarget } from './environmentWorkOrders'
import DeskRecord from './DeskRecord.vue'
import { deskTime, timeMillis, type DeskTime } from './deskTime'
const emit = defineEmits<{room:[string,string,string]}>()
const queue = ref<Deadline>()
const remediationId = ref('')
const alarm = ref<AlarmTarget|null>(null)
const props = defineProps<{ admin: boolean; userId: number; books: Knowledge[]; departments: string[] }>()
type Deadline = { done?: number; total?: number; escalated_cases?: number; next_retry?: number; filename?: string; version?: number; topic?: string; asker_count?: number; frequency?: number; recurring?: boolean; completion_key?: string; can_archive?: boolean; conversation?: string; kb_id?: string; device_id?: string; source_kind?: string; kind: string; id: string; title: string; stage: string; owner: string; started_at: number; due: number | null; overdue: boolean; escalated: boolean; reminder: boolean }
type Review = { source_chunk_id?: string; supplement_draft?: string; closed_at: DeskTime; reviewed_at?: string; requester_role?: string; requester_department?: string; requester_active?: number; requester_blocked?: number; review_state: "review" | "indexing" | "complete"; archive_note?:string; needs_review: boolean; kind: string; id: string; kb_id: string | null; title: string; result: string; suggestion: string | null; outcome: string | null; note: string; department: string | null; reviewer: string; document_status: string | null }
type Alert = {kind: string; source_id: string; stage: string; due: string; created_at: string; recipient: string; level: string}
const names: Record<string,string> = {publish:'发布知识',existing:'已有依据',individual:'仅适用本次',review:'待判断'}
const open = ref(false), busy = ref(false), error = ref('')
const deadlines = ref<Deadline[]>([]), reviews = ref<Review[]>([]), alerts = ref<Alert[]>([])
const docs = ref<{ id: string; filename: string }[]>([]), selected = ref<Review>()
const clauses = ref<Citation[]>([]), chosenClause = ref<Citation>()
type ClauseCandidate = Citation & { changes?: { before: string; after: string; changed: boolean }[] }
type Comparison = { version: number; excerpt: string | null; matches: ClauseCandidate[] }
const comparison = ref<Comparison | null>(null)
const candidates = computed<ClauseCandidate[]>(() => {
  const matches = comparison.value?.matches || []
  return [...matches, ...clauses.value.filter(item => !matches.some(match => match.chunk_id === item.chunk_id))]
})
const sourcesLoading = ref(false), sourcesError = ref(''), sourcesRetry = ref(0)
const viewedClause = ref<Citation>(), original = ref<CitationContext>(), originalError = ref('')
const outcome = ref(''), note = ref(''), body = ref(''), kb = ref(''), doc = ref(''), audience = ref('admin'), department = ref('')
const formError = ref('')
const previousDraft = ref('')
const conflict = ref(false)
const latestReview = computed(() => selected.value && reviews.value.find(
  row => row.kind === selected.value?.kind && row.id === selected.value?.id))
const changed = computed(() => !!selected.value && !!latestReview.value && (
  latestReview.value.reviewed_at !== selected.value.reviewed_at ||
  latestReview.value.outcome !== selected.value.outcome ||
  latestReview.value.review_state !== selected.value.review_state))
const needsReload = computed(() => conflict.value || changed.value)
const invalidBody = computed(() => {
  if (outcome.value !== 'publish' || !body.value.trim()) return false
  const words = body.value.normalize('NFKC').toLowerCase().replace(/[^\p{L}\p{N}]/gu, '')
  return !words || /^(?:已归档|已处理|已完成|已结单|已关闭|已解决|测试|占位符?|待补充|待填写|test|todo)+$/.test(words)
})
const tab = ref('督办'), showDone = ref(false)
function reviewSortTime(row: Review) {
  const latest = timeMillis(row.outcome ? row.reviewed_at : undefined)
  return Number.isFinite(latest) ? latest : timeMillis(row.closed_at) || 0
}
const visible = computed(() => reviews.value.filter(r => showDone.value === (r.review_state === "complete"))
  .sort((a, b) => reviewSortTime(b) - reviewSortTime(a)))
const count = computed(() => deadlines.value.length)
const alertDay = new Intl.DateTimeFormat('zh-CN', { year: 'numeric', month: 'long', day: 'numeric' })
const alertTime = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' })
const alertGroups = computed(() => {
  const days = new Map<string, Alert[]>()
  for (const alert of alerts.value) {
    const day = alertDay.format(new Date(alert.created_at))
    const rows = days.get(day)
    if (rows) rows.push(alert)
    else days.set(day, [alert])
  }
  return days
})
const alertText = (e: unknown) => e instanceof Error ? e.message : '加载失败'

let refreshVersion = 0
async function refresh() {
  const version = ++refreshVersion
  try {
    const rows = await api<Deadline[]>('/closure/deadlines')
    if (version !== refreshVersion) return
    deadlines.value = rows
    if (props.admin && open.value) {
      const [r,a] = await Promise.all([api<Review[]>('/closure/reviews'),api<Alert[]>('/closure/alerts')])
      if (version !== refreshVersion) return
      reviews.value = r
      alerts.value = a
    }
    error.value = ''
  } catch(e) { if (version === refreshVersion) error.value = alertText(e) }
}
useLiveRefresh(async () => { if (!busy.value) await refresh() }, 3000)
onMounted(refresh)
watch([open, selected, outcome, kb, sourcesRetry], async ([opened, review, decision, id], _, onCleanup) => {
  const controller = new AbortController()
  onCleanup(() => controller.abort())
  docs.value = []; doc.value = ''; clauses.value = []; chosenClause.value = undefined
  comparison.value = null; viewedClause.value = undefined; sourcesLoading.value = false; sourcesError.value = ''
  if (!opened || !review || decision !== 'existing' || !id) return
  sourcesLoading.value = true
  try {
    const data = await api<{ documents: typeof docs.value; clauses: Citation[]; comparison: Comparison | null }>(
      '/closure/reviews/' + review.kind + '/' + encodeURIComponent(review.id) + '/sources?kb_id=' + encodeURIComponent(id),
      { signal: controller.signal })
    if (!controller.signal.aborted) { docs.value = data.documents; clauses.value = data.clauses; comparison.value = data.comparison }
  } catch (e) {
    if (!controller.signal.aborted) sourcesError.value = alertText(e)
  } finally {
    if (!controller.signal.aborted) sourcesLoading.value = false
  }
})
async function viewClause(item: Citation) {
  viewedClause.value = item
  original.value = undefined; originalError.value = ''
  try {
    const context = await api<CitationContext>(item.preview_url.replace(/^\/api/, ''))
    if (viewedClause.value === item) original.value = context
  } catch (e) {
    if (viewedClause.value === item) originalError.value = alertText(e)
  }
}
function chooseClause(item: Citation) {
  chosenClause.value = item
  doc.value = item.document_id
}
function initialBody(r: Review) {
  if (r.outcome === 'submitted') return r.note
  return r.kind === 'ticket' ? r.supplement_draft || '' : r.result
}
function edit(r: Review) {
  formError.value = ''; previousDraft.value = ''; conflict.value = false
  selected.value = r; outcome.value = r.outcome === 'submitted' ? 'publish' : r.outcome === 'existing' && r.source_chunk_id ? 'existing' : ''; note.value = ''; body.value = initialBody(r)
  kb.value = r.kb_id || ''; doc.value = ''
  const employee = r.kind === 'ticket' && r.requester_active && r.requester_role !== 'admin'
  department.value = employee ? r.requester_department || '' : r.department || ''
  audience.value = employee ? (department.value ? 'department' : '') : 'admin'
}
async function reloadReview() {
  const current = selected.value
  if (!current || busy.value) return
  busy.value = true
  try {
    const rows = await api<Review[]>('/closure/reviews')
    if (selected.value !== current) return
    reviews.value = rows
    const latest = rows.find(row => row.kind === current.kind && row.id === current.id)
    if (!latest?.needs_review) {
      selected.value = undefined
      ElMessage.info('这张工单已结束当前复核，请查看最新状态。')
      return
    }
    const draft = body.value
    const reviewNote = note.value
    const savedDraft = previousDraft.value
    const edited = draft !== initialBody(current)
    edit(latest)
    note.value = reviewNote
    previousDraft.value = edited && draft !== body.value ? draft : savedDraft
  } catch (e) {
    formError.value = alertText(e)
  } finally {
    busy.value = false
  }
}
async function acknowledgePublication(d: Deadline) {
  busy.value = true
  try {
    await api('/closure/publication-tasks/' + encodeURIComponent(d.id) + '/review', { method: 'POST' })
    queue.value = undefined
    await refresh()
  } catch (e) { error.value = alertText(e) }
  finally { busy.value = false }
}
async function handle(d: Deadline) {
  if (d.kind==='评估整改') { remediationId.value=d.id; tab.value='评估整改' }
  else if (d.device_id) alarm.value = {id:d.id,device_id:d.device_id}
  else if (d.conversation && d.kb_id) { open.value=false; emit('room',d.kb_id,d.conversation,d.id) }
  else if (d.kind==='结单知识复核') {
    busy.value = true
    try {
      const rows = await api<Review[]>('/closure/reviews')
      if (!open.value) return
      reviews.value = rows
      const row = rows.find(item => item.kind === d.source_kind && item.id === d.id)
      if (!row) { ElMessage.info('此事项已移出复核队列'); await refresh(); return }
      tab.value = '结单知识复核'
      showDone.value = row.review_state === 'complete'
      if (row.needs_review) edit(row)
      else selected.value = row
    } catch (e) { error.value = alertText(e) }
    finally { busy.value = false }
  }
  else queue.value=d
}
async function completeCurrentDeadlines() {
  if (busy.value) return
  const keys = deadlines.value.map(row => row.completion_key)
  if (!keys.length || keys.some(key => !key)) return
  busy.value = true
  try {
    await ElMessageBox.confirm(
      '将当前 ' + keys.length + ' 项登记为督办已完成，并从总管理员待办中移出。原工单和知识复核仍按各自流程处理。',
      '完成当前督办', { confirmButtonText: '确认完成', cancelButtonText: '取消' })
    const result = await api<{ completed: number }>('/closure/deadlines/complete', json('POST', { keys }))
    await refresh()
    ElMessage.success('已登记 ' + result.completed + ' 项督办完成，可在操作日志查看')
  } catch (e) {
    if (e !== 'cancel' && e !== 'close') error.value = alertText(e)
  } finally {
    busy.value = false
  }
}
async function archive(d: Deadline) {
  try {
    const { value } = await ElMessageBox.prompt('请记录线下核实的结果和依据。', '代提问人核实归档',
      {inputPattern:/\S/,inputErrorMessage:'请填写核实依据'})
    await api('/closure/tickets/'+d.id+'/archive',json('POST',{note:value}))
    await refresh()
  } catch(e) { if(e!=='cancel' && e!=='close') error.value=alertText(e) }
}
async function save() {
  const r = selected.value
  if (!r || busy.value || needsReload.value || invalidBody.value) return
  formError.value = ''
  busy.value = true
  try {
    await api('/closure/reviews/'+r.kind+'/'+r.id,json('POST',{outcome:outcome.value,note:note.value,reviewed_at:r.reviewed_at,
      kb_id:kb.value || null,body:body.value,document_id:doc.value || null,source_chunk_id:chosenClause.value?.chunk_id,
      source_version:chosenClause.value?.version,audience:audience.value,department:department.value || null}))
    selected.value = undefined
    open.value = false
    ElMessage.success(outcome.value === 'publish' ? '复核已提交，可在列表查看入库进度。' : '复核已提交。')
    await refresh()
  } catch(e) {
    if (e instanceof ApiError && e.status === 409) conflict.value = true
    formError.value = alertText(e)
  } finally { busy.value = false }
}
</script>
<template>
  <button type="button" class="nav-item admin-nav" @click="open=true; refresh()">
    <Checked aria-hidden="true" /> 业务督办
    <span v-if="count" class="nav-count" :title="count + ' 项督办'" :aria-label="count + ' 项督办'">{{ count }}</span>
  </button>
  <el-dialog append-to-body v-model="open" title="业务督办"
    :class="{ 'desk-gap-dialog': queue?.kind === '知识缺口' }"
    width="min(780px, 95vw)"
    @closed="selected=undefined; queue=undefined; alarm=null">
    <div class="desk-nav">
      <div class="desk-switch" role="group" aria-label="督办视图">
        <button v-for="name in (admin ? ['督办','评估整改','结单知识复核','提醒记录'] : ['督办','评估整改'])" :key="name" type="button"
          :aria-pressed="tab === name" :disabled="busy"
          @click="tab=name; remediationId=''; selected=undefined; queue=undefined; alarm=null">{{ name }}</button>
      </div>
      <el-button v-if="queue" @click="queue=undefined; refresh()">返回督办</el-button>
      <el-button v-else-if="admin && tab === '督办' && !alarm && deadlines.length"
        :disabled="busy" @click="completeCurrentDeadlines">完成当前督办</el-button>
    </div>
    <p v-if="error" role="alert">{{ error }}</p>
    <template v-if="queue">
      <FeedbackAdmin v-if="admin && queue.kind==='评估样本'" :key="queue.id" :user-id="userId" :sample-id="queue.id" />
      <section v-else-if="queue.kind==='原题回归'" aria-label="回归服务异常">
        <h3>{{ queue.title }}</h3>
        <p>已复测 {{ queue.done }} / {{ queue.total }} 题，其中待重试的题目有 {{ queue.escalated_cases }} 题连续异常至少三次。</p>
        <p>请检查检索和模型服务。下次自动重试时间为 {{ deskTime(queue.next_retry) }}，已完成的题目无需重跑。</p>
      </section>
      <section v-else-if="queue.kind==='发布影响核对'" aria-label="发布异常核对">
        <h3>{{ queue.title }}</h3>
        <p>{{ queue.filename }} · 版本 {{ queue.version }} · {{ queue.topic }}</p>
        <p>{{ queue.stage }}</p>
        <el-button :disabled="busy" @click="acknowledgePublication(queue)">已核对</el-button>
      </section>
      <GapAdmin v-else-if="queue.kind==='知识缺口'" :key="queue.id" :global-admin="admin" :gap-id="queue.id"
        :assignment-departments="departments" @close="queue=undefined; refresh()"/>
      <ReviewTickets :user-id="userId" v-else :key="queue.id" :global-admin="admin" :ticket-id="queue.id"/>
    </template>
    <EvaluationRemediation v-if="tab==='评估整改' && open" :key="remediationId" :sample="remediationId" :admin="admin" :user-id="userId" @changed="open = false; refresh()"/>
    <EnvironmentWorkOrder v-if="alarm" :alarm="alarm" @changed="refresh" @close="alarm=null; refresh()" />
    <template v-if="tab==='督办' && !queue">
      <p v-if="!deadlines.length">当前没有待办或升级事项。</p>
      <ul v-else class="deadline-list">
        <li v-for="d in deadlines" :key="[d.kind,d.source_kind,d.id].join('/')" class="deadline-row">
          <div class="deadline-copy">
            <strong>{{ d.title }}</strong>
            <div class="deadline-meta">
              <span>{{ d.kind }} · {{ d.stage }}</span>
              <span>{{ d.owner }}</span>
              <span v-if="d.kind === '知识缺口'">{{ d.asker_count }} 人 · {{ d.frequency }} 次提问</span>
              <span v-if="d.recurring" class="deadline-status">关闭后再次出现</span>
              <span>开始时间 {{ deskTime(d.started_at) }}</span>
              <span v-if="d.kind!=='发布影响核对'">到期时间 {{ deskTime(d.due) }}</span>
              <span v-else>{{ d.filename }} · 版本 {{ d.version }}</span>
              <span v-if="d.stage === '缺少独立验收人'" class="deadline-status">请安排另一位总管理员</span>
              <span v-else-if="d.escalated && ['复测服务异常', '首评服务异常'].includes(d.stage)" class="deadline-status">自动重试中 · 已升级总管理员</span>
              <span v-else-if="d.escalated" class="deadline-status">{{ d.overdue ? '已逾期 · 已升级总管理员' : '负责人不可用 · 已升级总管理员' }}</span>
              <span v-else-if="d.overdue" class="deadline-status">已逾期</span>
              <span v-else-if="d.reminder" class="deadline-status">即将到期</span>
            </div>
          </div>
          <div class="deadline-actions">
            <button type="button" class="open-item" :disabled="busy" @click="handle(d)">{{ d.stage==='等待知识入库' || (admin && d.kind==='结单知识补充') ? '查看进度' : '打开处理' }}</button>
            <el-button v-if="d.can_archive" size="small" @click="archive(d)">核实后归档</el-button>
          </div>
        </li>
      </ul>
    </template>
    <template v-if="admin && tab==='提醒记录'">
      <p v-if="!alerts.length" class="alert-empty">暂无提醒记录。</p>
      <div v-else class="alert-feed" role="region" aria-label="提醒记录列表" tabindex="0">
        <section v-for="[day, rows] in alertGroups" :key="day">
          <header class="alert-day">
            <h3>{{ day }}</h3><span>{{ rows.length }} 条</span>
          </header>
          <ol class="alert-list">
            <li v-for="a in rows" :key="JSON.stringify([a.kind,a.source_id,a.stage,a.due,a.recipient,a.level])" class="alert-row">
              <time :datetime="a.created_at">{{ alertTime.format(new Date(a.created_at)) }}</time>
              <div class="alert-entry">
                <div class="alert-heading">
                  <strong>{{ a.kind }}</strong>
                  <span class="alert-stage">{{ a.stage }}</span>
                </div>
                <div class="alert-recipient"><span>接收人</span> {{ a.recipient }}</div>
                <div class="alert-id"><span>编号</span> <code>{{ a.source_id }}</code></div>
              </div>
              <span class="alert-level" :class="{ escalated: a.level === 'escalated' }">
                {{ a.level === 'escalated' ? '已通知总管理员' : a.level === 'overdue' ? '已逾期' : '到期提醒' }}
              </span>
            </li>
          </ol>
        </section>
      </div>
    </template>
    <template v-if="admin && tab==='结单知识复核'">
      <template v-if="!selected">
        <div class="review-list-tools">
          <label><input type="checkbox" v-model="showDone"> 查看已完成</label>
          <span>北京时间</span>
        </div>
        <p v-if="!visible.length">当前列表为空。</p>
        <ul class="review-list">
          <DeskRecord v-for="r in visible" :key="r.kind+r.id" :title="r.title"
            :status="r.review_state==='indexing' ? '等待知识入库' : r.needs_review ? '待复核' : '已完成'" :finished="r.review_state==='complete'">
            <template #meta>
              <span>{{ r.kind==='alarm' ? '环境维修' : '人工答疑' }}</span>
              <span>工单结单时间 {{ deskTime(r.closed_at) }}</span>
              <span v-if="r.outcome">{{ r.outcome==='submitted' ? '部门提交时间' : '复核时间' }} {{ deskTime(r.reviewed_at) }}</span>
            </template>
            <template v-if="r.archive_note || r.outcome" #details>
              <div v-if="r.archive_note">管理员代归档 · {{ r.archive_note }}</div>
              <div v-if="!r.needs_review && r.outcome">{{ names[r.outcome] }} · {{ r.reviewer }} · {{ r.note }}
                <span v-if="r.outcome!=='individual'"> · 资料{{ ({ready:'可检索',queued:'排队中',indexing:'索引中',failed:'索引失败'} as Record<string,string>)[r.document_status || ''] || '不可用' }}</span>
              </div>
              <div v-else-if="r.outcome==='submitted'">{{ r.reviewer }} 已提交补充知识</div>
              <div v-else-if="r.outcome">{{ r.requester_blocked ? '原提问人无法检索关联资料' : '关联资料不可用' }}</div>
            </template>
            <template v-if="r.needs_review" #action><el-button type="primary" plain size="small" @click="edit(r)">复核</el-button></template>
          </DeskRecord>
        </ul>
      </template>
      <section v-else-if="!selected.needs_review" class="review-context">
        <h3>{{ selected.title }}</h3>
        <p>{{ (latestReview || selected).review_state === 'indexing' ? '等待知识入库' : (latestReview || selected).review_state === 'complete' ? '复核已完成' : '待复核' }}</p>
        <p>{{ selected.result }}</p>
        <el-button v-if="latestReview?.needs_review" @click="edit(latestReview)">复核</el-button>
        <el-button @click="selected=undefined">返回</el-button>
      </section>
      <form v-else class="review-form" @submit.prevent="save">
        <header class="review-context">
          <small>{{ selected.kind === 'ticket' ? '原问题' : '报警点位' }}</small>
          <h3>{{ selected.title }}</h3>
          <dl>
            <dt>工单处理结果</dt><dd>{{ selected.result }}</dd>
            <dt>结单建议</dt><dd>{{ names[selected.suggestion || 'review'] }}</dd>
            <template v-if="selected.outcome === 'submitted'">
              <dt>部门补充人</dt><dd>{{ selected.reviewer }}</dd>
            </template>
          </dl>
          <details v-if="selected.outcome === 'submitted'"><summary>查看部门提交的原文</summary><p>{{ selected.note }}</p></details>
        </header>
        <div v-if="needsReload" role="alert" class="review-notice">
          <span>{{ formError || '这张工单有更新，请载入最新内容后再提交。' }}</span>
          <el-button native-type="button" size="small" :loading="busy" @click="reloadReview">载入最新复核内容</el-button>
        </div>
        <div class="review-fields">
          <label>复核结论<select v-model="outcome" required><option disabled value="">请选择</option><option v-for="v in ['publish','existing','individual']" :key="v" :value="v">{{ names[v] }}</option></select></label>
          <label v-if="outcome && outcome!=='individual'">知识库<select v-model="kb" :disabled="!!selected.kb_id" required><option disabled value="">请选择</option><option v-for="b in books.filter(b=>!b.deleting)" :key="b.id" :value="b.id">{{ b.name }}</option></select></label>
          <section v-if="outcome==='existing' && kb" class="full-field" aria-label="制度依据">
            <h4>按原题推荐的条款</h4>
            <p v-if="sourcesLoading" role="status">正在查找可核验的条款…</p>
            <div v-else-if="sourcesError" role="alert">{{ sourcesError }}
              <el-button native-type="button" @click="sourcesRetry++">重新查找</el-button>
            </div>
            <template v-else-if="comparison">
              <h4>新旧条款对照</h4>
              <p v-if="!comparison.matches.length">未找到可核验的对应条款，请核对其他候选或手动选择制度。</p>
              <p v-if="comparison.excerpt && !comparison.matches.length" class="knowledge-preview">上次确认（版本 {{ comparison.version }}） · {{ comparison.excerpt }}</p>
            </template>
            <p v-else-if="!clauses.length">未找到匹配条款，可手动选择制度。</p>
            <article v-for="item in candidates" :key="item.chunk_id" class="review-context">
              <strong>{{ item.filename }} · 版本 {{ item.version }} · {{ item.location }}</strong>
              <template v-if="item.changes">
                <p class="knowledge-preview">上次确认（版本 {{ comparison?.version }}） · <span v-for="(part,i) in item.changes" :key="i"><del v-if="part.changed">{{ part.before }}</del><template v-else>{{ part.before }}</template></span></p>
                <p class="knowledge-preview">当前原文 · <span v-for="(part,i) in item.changes" :key="i"><mark v-if="part.changed">{{ part.after }}</mark><template v-else>{{ part.after }}</template></span></p>
              </template>
              <p v-else class="knowledge-preview">{{ item.excerpt }}</p>
              <el-button native-type="button" @click="viewClause(item)">查看原文</el-button>
              <el-button native-type="button" :disabled="busy || chosenClause?.chunk_id===item.chunk_id" @click="chooseClause(item)">
                {{ chosenClause?.chunk_id===item.chunk_id ? '已选此条款' : '选择此条款' }}</el-button>
              <div v-if="viewedClause===item" role="status">
                <p v-if="originalError">{{ originalError }}</p>
                <p v-else-if="original" class="knowledge-preview">{{ original.before }}<mark>{{ original.match }}</mark>{{ original.after }}</p>
                <p v-else>正在读取原文…</p>
              </div>
            </article>
            <label>手动选择制度文档<select :value="chosenClause ? '' : doc" :required="!chosenClause" :disabled="busy"
                @change="chosenClause=undefined; doc=($event.target as HTMLSelectElement).value">
              <option disabled value="">请选择可检索文档</option>
              <option v-for="d in docs" :key="d.id" :value="d.id">{{ d.filename }}</option>
            </select></label>
          </section>
          <template v-if="outcome==='publish'">
            <label class="full-field">{{ selected.kind === 'ticket' ? '原问题的正式答复' : '审核后的知识正文' }}
              <textarea v-model="body" required maxlength="20000" rows="5" :aria-invalid="invalidBody" :aria-describedby="invalidBody ? 'review-body-hint' : undefined"/>
            </label>
            <p v-if="invalidBody" id="review-body-hint" class="full-field field-error">请填写能回答原问题的结论、处理方法或依据。「测试」等占位文字无法发布。</p>
            <details v-if="previousDraft" class="full-field"><summary>查看更新前的编辑稿</summary><p class="knowledge-preview">{{ previousDraft }}</p></details>
            <label>适用范围<select v-model="audience" required><option disabled value="">请选择原提问人可读取的范围</option><option value="admin">仅总管理员</option><option value="department">指定部门</option><option value="public">库内全员</option></select></label>
            <label v-if="audience==='department'">部门
              <select v-model="department" required>
                <option disabled value="">请选择部门</option>
                <option v-if="department && !departments.includes(department)" :value="department">{{ department }}</option>
                <option v-for="name in departments" :key="name" :value="name">{{ name }}</option>
              </select>
            </label>
            <details v-if="body.trim()" class="full-field"><summary>预览员工可查到的正文</summary><p class="knowledge-preview">{{ body.trim() }}</p></details>
          </template>
          <label class="full-field">复核说明<input v-model="note" required maxlength="1000"></label>
        </div>
        <p v-if="formError && !needsReload" role="alert" class="field-error">{{ formError }}</p>
        <div class="review-actions"><el-button native-type="button" :disabled="busy" @click="selected=undefined">返回</el-button><el-button type="primary" native-type="submit" :loading="busy" :disabled="needsReload || invalidBody">提交复核</el-button></div>
      </form>
    </template>
  </el-dialog>
</template>

<style scoped>
.review-list-tools { display: flex; justify-content: space-between; align-items: center; gap: 12px; color: #536b64; font-size: 13px; }
.review-list { list-style: none; padding: 0; margin: 6px 0 0; }
.desk-nav { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 6px 12px; margin-bottom: 12px; }
.desk-nav .desk-switch { margin-bottom: 0; }
:global(.desk-gap-dialog.el-dialog) { display: flex; flex-direction: column; margin: 3dvh auto; max-height: 94dvh; box-sizing: border-box; }
:global(.desk-gap-dialog > .el-dialog__body) { display: flex; flex-direction: column; min-height: 0; }
.desk-gap-dialog .desk-nav { flex: none; border-bottom: 1px solid #dce6e1; padding-bottom: 10px; }
.review-form { display: grid; gap: 16px; color: #304941; }
.review-context { padding: 14px 18px; background: #f3f7f5; border-radius: 9px; overflow-wrap: anywhere; }
.review-context small, .review-context dt { color: #526960; }
.review-context h3 { margin: 4px 0 10px; color: #203b33; font-size: 18px; }
.review-context dl { display: grid; grid-template-columns: auto minmax(0,1fr); gap: 4px 12px; margin: 0; }
.review-context dd, .review-context p { margin: 0; white-space: pre-wrap; }
.review-form summary { cursor: pointer; color: #166a5e; }
.review-context details { margin-top: 8px; }
.review-fields { display: grid; grid-template-columns: repeat(2,minmax(0,1fr)); gap: 12px 16px; }
.review-fields label { display: grid; align-content: start; gap: 6px; min-width: 0; font-weight: 600; }
.review-fields .full-field { grid-column: 1 / -1; }
.review-fields :is(input,select,textarea) { box-sizing: border-box; width: 100%; min-width: 0; min-height: 36px; padding: 7px 10px; font: inherit; font-weight: 400; color: #213a33; border: 1px solid #b7c9c1; border-radius: 6px; background: white; }
.review-fields select:disabled { background: #f3f6f4; color: #52665f; opacity: 1; }
.review-fields textarea { resize: vertical; line-height: 1.5; }
.review-fields :focus-visible { outline: 2px solid #187769; outline-offset: 1px; }
.review-notice { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 8px; padding: 10px 12px; border-radius: 6px; color: #754b15; background: #fff4dc; }
.review-actions { display: flex; justify-content: flex-end; padding-top: 12px; border-top: 1px solid #dce6e1; }
.field-error { margin: 0; color: #a53327; }
@media (max-width: 580px) { .review-fields { grid-template-columns: minmax(0,1fr); } }
.knowledge-preview { white-space: pre-wrap; overflow-wrap: anywhere; }
.desk-switch {
  display: inline-flex;
  max-width: 100%;
  flex-wrap: wrap;
  gap: 3px;
  padding: 4px;
  margin-bottom: 12px;
  border-radius: 10px;
  background: #edf3f1;
}
.desk-switch button {
  padding: 7px 12px;
  border: 0;
  border-radius: 7px;
  background: transparent;
  color: #415f58;
  font-weight: 600;
  cursor: pointer;
}
.desk-switch button:hover { background: #deebe6; }
.desk-switch button[aria-pressed="true"] { background: #166a5e; color: white; }
.desk-switch button:disabled { cursor: wait; opacity: .65; }
.desk-switch button:focus-visible, .open-item:focus-visible {
  outline: 2px solid #08796c;
  outline-offset: 2px;
}
.deadline-list { list-style: none; margin: 0; padding: 0; }
.deadline-row {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  gap: 8px 16px;
  padding: 12px 0;
  border-bottom: 1px solid #e1ebe7;
}
.deadline-row:last-child { border-bottom: 0; }
.deadline-copy { overflow-wrap: anywhere; }
.deadline-copy strong { color: #243e37; }
.deadline-meta { display: flex; flex-wrap: wrap; gap: 2px 12px; margin: 3px 0; }
.deadline-status { color: #835324; font-weight: 600; }
.deadline-copy small { color: #60726d; }
.deadline-actions { display: flex; flex-direction: column; align-items: flex-end; gap: 6px; }
.open-item {
  display: inline-flex;
  align-items: center;
  gap: 9px;
  min-height: 36px;
  padding: 6px 12px;
  border: 1px solid #a8cfc2;
  border-radius: 7px;
  color: #125f52;
  background: #f2f8f5;
  font-weight: 600;
  white-space: nowrap;
  cursor: pointer;
}
.open-item::after {
  content: "";
  width: 6px;
  height: 6px;
  border: solid currentColor;
  border-width: 1.5px 1.5px 0 0;
  transform: rotate(45deg);
}
.open-item:hover { background: #deefe8; border-color: #6ba58e; }
.alert-feed {
  max-height: 60vh;
  max-height: 60dvh;
  overflow-y: auto;
  overscroll-behavior: contain;
  border: 1px solid #dbe6e1;
  border-radius: 10px;
}
.alert-feed:focus-visible { outline: 2px solid #08796c; outline-offset: 2px; }
.alert-day {
  position: sticky;
  top: 0;
  z-index: 1;
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  padding: 9px 16px;
  border-bottom: 1px solid #dbe6e1;
  background: #f0f5f2;
  color: #37584d;
}
.alert-day h3 { margin: 0; font-size: 14px; }
.alert-day span, .alert-row time { font-size: 12px; font-variant-numeric: tabular-nums; }
.alert-list { padding: 0; margin: 0; list-style: none; }
.alert-row {
  display: grid;
  grid-template-columns: auto minmax(0, 1fr) auto;
  align-items: start;
  gap: 4px 16px;
  margin: 0 16px;
  padding: 12px 0;
}
.alert-row + .alert-row { border-top: 1px solid #e8efeb; }
.alert-row time { line-height: 22px; color: #51685f; }
.alert-entry { min-width: 0; overflow-wrap: anywhere; }
.alert-heading { display: flex; flex-wrap: wrap; align-items: baseline; gap: 2px 8px; line-height: 22px; }
.alert-heading strong { color: #213d33; font-size: 15px; }
.alert-stage, .alert-id, .alert-recipient { font-size: 12px; line-height: 1.6; }
.alert-stage, .alert-id, .alert-recipient span { color: #596d64; }
.alert-recipient { color: #334d41; }
.alert-recipient span, .alert-id span { margin-right: 4px; }
.alert-id code { font-family: ui-monospace, monospace; font-size: 12px; }
.alert-level {
  padding: 2px 9px;
  border-radius: 999px;
  background: #e8f3ee;
  color: #226447;
  font-size: 12px;
  font-weight: 600;
  line-height: 19px;
}
.alert-level.escalated { background: #fff0df; color: #864812; }
.alert-empty { padding: 24px 12px; text-align: center; color: #596d64; }
@media (max-width: 480px) {
  .alert-row { grid-template-columns: minmax(0, 1fr) auto; margin-inline: 12px; }
  .alert-row time { grid-column: 1; grid-row: 1; }
  .alert-level { grid-column: 2; grid-row: 1; }
  .alert-entry { grid-column: 1 / -1; }
  .alert-day { padding-inline: 12px; }
  .desk-switch button { padding-inline: 9px; }
  .deadline-row { gap: 8px; }
}
</style>
