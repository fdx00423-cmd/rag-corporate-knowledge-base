<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { ElDialog, ElMessage, ElMessageBox, ElRadioButton, ElRadioGroup } from 'element-plus'
import 'element-plus/es/components/radio-button/style/css'
import 'element-plus/es/components/radio-group/style/css'
import { ApiError, api, downloadCsv, json } from './api'
import { suggestEvidence } from './gapEvidence'

const props = defineProps<{ globalAdmin: boolean; gapId?: string; assignmentDepartments?: string[] }>()
const emit = defineEmits<{ 'auth-expired': []; close: [] }>()
const statusNames = { pending: '待补充', in_progress: '补充中', in_review: '待复核', resolved: '已关闭', ignored: '已忽略' } as const
const actionNames = { assign: '分派责任部门', start: '开始补充', submit: '提交复核', approve: '复核通过并关闭', return: '退回补充', ignore: '忽略缺口', reopen: '重新打开' } as const
const sourceNames: Record<string, string> = { refused: '拒答', low_confidence: '低置信', downvote: '点踩', reviewed_gap: '反馈复核' }
type Status = keyof typeof statusNames
type Action = keyof typeof actionNames
const revalidationBadges = {
  passed: { label: '复验通过', type: 'success' },
  manual: { label: '人工确认', type: 'info' },
  failed: { label: '复验未通过', type: 'warning' },
} as const
type RevalidationResult = keyof typeof revalidationBadges

interface ReviewFailure { number: number; total: number; kb_name: string; question: string; detail: string; missing: string[] }
interface RegressionReport { at: string; cases: { question: string; state: string; detail: string }[] }
interface Gap {
  regression_count: number; regression_report: RegressionReport | null
  employee_feedback: { status: string; question: string; parts: string[]; note: string }[]
  id: string; domain: string; topic: string; suggested_type: string; status: Status; note: string
  auto_review: { phase: 'indexing' | 'review' | 'retry' | 'exhausted'; retries: number; due: number } | null
  department_only: boolean; asker_count: number; frequency: number; departments: string[]; samples: string[]; latest_at: string; first_at: string
  owner_department: string | null; assigned_username: string | null; responsible_accounts: string[]; revision: number
  document_refs: { id: string; kb_id: string | null; version: number }[]
  submitted_by: string | null; submission_note: string | null
  revalidation_result: RevalidationResult | null; resolved_by: string | null
  revalidation_reason: string | null; can_close_manually: boolean
  revalidation_generation: { document_id: string; version: number }[]
  revalidation_failure?: ReviewFailure | null
  revalidation_failures: ReviewFailure[]
  new_since_closed: number; sources: Record<string, number>; updated_by: string | null; updated_at: string | null
}
interface GapPage { items: Gap[]; total: number; domains: string[]; departments: string[]; owners: string[] }
interface GapDocument { id: string; filename: string; version: number; kb_id: string; department: string | null }
interface GapTarget extends GapDocument { classification: 'shared' | 'restricted' }
interface GapQuestion { requester: string | null; target_ids: string[]; id: number; kb_id: string; label: string; document_id: string | null; status: string | null }
interface EvidenceOptions {
  needs_manager?: boolean
  questions?: GapQuestion[]
  answer_targets?: GapTarget[]
  knowledge_bases: { id: string; name: string; requires_public: boolean }[]
  documents: GapDocument[]; can_supplement?: boolean; assignees?: { department: string; username: string }[]
}

const limit = 30
const items = ref<Gap[]>([])
const total = ref(0)
const offset = ref(0)
const domains = ref<string[]>([])
const departments = ref<string[]>([])
const applied = ref('')
const domain = ref('')
const department = ref('')
const owner = ref('')
const owners = ref<string[]>([])
const status = ref<Status | ''>('')
const fromDate = ref('')
const throughDate = ref('')
const busy = ref(false)
const dialog = ref(false)
const filtersExpanded = ref(false)
const selected = ref<Gap>()
const action = ref<Action | ''>('')
const note = ref('')
const ownerEdit = ref('')
const assigneeEdit = ref('')
const uploadVisibility = ref<'' | 'department' | 'public'>('')
const evidenceEditor = ref<HTMLDetailsElement>()
const documentIds = ref<string[]>([])
const suggestedIds = ref<string[]>([])
const kbId = ref('')
const uploadFile = ref<File>()
const fileInput = ref<HTMLInputElement>()
const entryMode = ref<'file' | 'text'>('file')
const questionId = ref<number | ''>('')
const originalQuestions = computed(() => (evidence.value.questions || []).filter(q => q.kb_id === kbId.value))
const chosenQuestion = computed(() => originalQuestions.value.find(q => q.id === questionId.value))
const directAnswer = computed(() => props.globalAdmin && entryMode.value === 'text' && ['approve', 'submit'].includes(action.value))
const targetChoice = ref('')
const importedDepartment = ref<string | null>(null)
const targetKey = (doc: GapTarget) => JSON.stringify([doc.id, doc.version, doc.classification, doc.department])
const targetScope = (doc: GapTarget) => doc.classification === 'restricted' ? '仅总管理员' : doc.department || '全员公共'
watch(questionId, () => { targetChoice.value = '' })
const answerTargets = computed(() => {
  const allowed = new Set(chosenQuestion.value?.target_ids || [])
  return (evidence.value.answer_targets || []).filter(doc => allowed.has(doc.id) &&
    (!entryBody.value.trim() || !importedDepartment.value || doc.department === importedDepartment.value))
})
const selectedTarget = computed(() => answerTargets.value.find(doc => targetKey(doc) === targetChoice.value))
const entryTitle = ref('')
const entryBody = ref('')
watch(entryBody, value => { if (!value.trim()) importedDepartment.value = null })
const canAddEvidence = computed(() => entryMode.value === 'file' ? !!uploadFile.value :
  !!entryTitle.value.trim() && !!entryBody.value.trim())
const queued = ref('')
const evidence = ref<EvidenceOptions>({ knowledge_bases: [], documents: [] })
const uploadBase = computed(() => evidence.value.knowledge_bases.find(base => base.id === kbId.value))
const documentsById = computed(() => new Map(evidence.value.documents.map(item => [item.id, item])))
const previousAnswers = computed(() => evidence.value.documents.filter(doc => doc.kb_id === kbId.value &&
  (doc.id === chosenQuestion.value?.document_id || doc.filename === selected.value?.topic + '.txt')))
const basesById = computed(() => new Map(evidence.value.knowledge_bases.map(item => [item.id, item.name])))
const missingBases = computed(() => {
  const selectedDocs = documentIds.value.map(id => documentsById.value.get(id))
  return evidence.value.knowledge_bases.filter(base => !selectedDocs.some(doc => doc?.kb_id === base.id))
})
const missingPublic = computed(() => evidence.value.knowledge_bases.filter(base => base.requires_public &&
  !documentIds.value.some(id => {
    const doc = documentsById.value.get(id)
    return doc?.kb_id === base.id && !doc.department
  })))
const localReview = computed(() => !!selected.value?.department_only)
const handlesReview = computed(() => props.globalAdmin || (localReview.value && !evidence.value.needs_manager))
const canReviewUpload = computed(() => handlesReview.value && !directAnswer.value &&
  documentIds.value.every(id => documentsById.value.has(id)) &&
  missingBases.value.every(base => base.id === kbId.value) &&
  missingPublic.value.every(base => base.id === kbId.value && uploadVisibility.value === 'public'))
const submitLabel = computed(() => action.value === 'assign' ? '确认分派' :
  action.value === 'ignore' ? '确认忽略' :
  action.value === 'approve' ? '开始复验' :
  action.value === 'return' ? '确认退回' :
  action.value === 'submit' && handlesReview.value ? '提交并自动复验' :
  action.value === 'submit' && !props.globalAdmin && missingPublic.value.length && !missingBases.value.length
  ? '提交总管理员补齐公共依据' : action.value ? actionNames[action.value] : '保存处理')
const availableActions = computed<Action[]>(() => {
  const gap = selected.value
  if (!gap) return []
  if (gap.status === 'in_review') {
    if (gap.department_only && evidence.value.needs_manager) return []
    if (gap.department_only) return evidence.value.can_supplement ? ['approve', 'submit'] : []
    if (!props.globalAdmin) return []
    const canReturn = evidence.value.assignees?.some(person =>
      person.username === gap.submitted_by && person.department === gap.owner_department)
    return canReturn ? ['approve', 'return', 'assign', 'ignore'] : ['approve', 'assign', 'ignore']
  }
  if (gap.status === 'resolved' || gap.status === 'ignored') return props.globalAdmin ? ['reopen'] : []
  if (props.globalAdmin) return ['submit', 'assign', 'ignore']
  if (evidence.value.can_supplement === false) return []
  return gap.status === 'pending' ? ['start', 'submit'] : ['submit']
})
const canCloseManually = computed(() => handlesReview.value && evidence.value.can_supplement && selected.value?.can_close_manually)
const canUpload = computed(() => !evidence.value.needs_manager && !!selected.value && evidence.value.can_supplement !== false &&
  (props.globalAdmin || (localReview.value && selected.value.status === 'in_review') ? ['submit', 'approve'].includes(action.value) :
    ['pending', 'in_progress'].includes(selected.value.status)))
const unsavedEvidence = computed(() => canUpload.value && (entryMode.value === 'text' ? !!entryBody.value.trim() : !!uploadFile.value))
const eligibleAssignees = computed(() => (evidence.value.assignees || []).filter(person => person.department === ownerEdit.value))
function actionLabel(option: Action) {
  if (option === 'submit' && localReview.value && selected.value?.status === 'in_review') return '重新提交补充资料'
  if (option === 'submit' && props.globalAdmin) return '自行填写补充资料'
  if (option === 'approve') return '复核并发布答案'
  if (option === 'return') return '退回原补充人'
  return option === 'assign' ? '分派给管理员' : actionNames[option]
}
function chooseAction(option: Action) {
  if (action.value === option) return
  action.value = option
  note.value = ''
}
function chooseBase(id: string) {
  kbId.value = id
  targetChoice.value = ''
  const unanswered = originalQuestions.value.filter(q => !q.document_id && q.requester)
  questionId.value = unanswered[0]?.id ?? (originalQuestions.value.length === 1 ? originalQuestions.value[0].id : '')
  uploadVisibility.value = !uploadBase.value?.requires_public && selected.value?.owner_department ? 'department' : ''
}
async function supplementAndRetry() {
  chooseAction('submit')
  await nextTick()
  if (evidenceEditor.value) {
    evidenceEditor.value.open = true
    evidenceEditor.value.scrollIntoView({ block: 'center' })
    evidenceEditor.value.querySelector<HTMLElement>('summary')?.focus({ preventScroll: true })
  }
}
async function addPublicEvidence(id: string) {
  chooseBase(id)
  uploadVisibility.value = 'public'
  await nextTick()
  if (evidenceEditor.value) {
    evidenceEditor.value.open = true
    evidenceEditor.value.scrollIntoView({ block: 'center' })
    evidenceEditor.value.querySelector<HTMLElement>('#gap-visibility')?.focus({ preventScroll: true })
  }
}
const requiresNote = computed(() => ['assign', 'return', 'ignore'].includes(action.value) || (action.value === 'submit' && !props.globalAdmin))
const canSave = computed(() => !!action.value && (!requiresNote.value || !!note.value.trim()) &&
  (!['submit', 'approve'].includes(action.value) || (!unsavedEvidence.value &&
    documentIds.value.length > 0 && !missingBases.value.length && documentIds.value.every(id => documentsById.value.has(id)))) &&
  (!(action.value === 'approve' || (handlesReview.value && action.value === 'submit')) || !missingPublic.value.length) &&
  (action.value !== 'assign' || !!ownerEdit.value && (ownerEdit.value !== selected.value?.owner_department ||
    assigneeEdit.value !== (selected.value?.assigned_username || ''))))

function filterQuery() {
  const query = new URLSearchParams()
  if (domain.value) query.set('domain', domain.value)
  if (department.value) query.set('department', department.value)
  if (owner.value === '_unassigned') query.set('unassigned', 'true')
  else if (owner.value) query.set('owner', owner.value)
  if (status.value) query.set('status', status.value)
  if (fromDate.value) query.set('from_time', new Date(fromDate.value + 'T00:00:00').toISOString())
  if (throughDate.value) {
    const until = new Date(throughDate.value + 'T00:00:00')
    until.setDate(until.getDate() + 1)
    query.set('until_time', until.toISOString())
  }
  return query.toString()
}

let generation = 0
async function load(nextOffset = 0, filters = applied.value): Promise<void> {
  const token = ++generation
  const query = new URLSearchParams(filters)
  query.set('limit', String(limit))
  query.set('offset', String(nextOffset))
  const page = await api<GapPage>('/admin/knowledge-gaps?' + query)
  if (token !== generation) return
  if (nextOffset > 0 && nextOffset >= page.total) return load(Math.max(0, Math.ceil(page.total / limit) - 1) * limit, filters)
  items.value = page.items
  total.value = page.total
  domains.value = page.domains
  departments.value = page.departments
  owners.value = page.owners
  offset.value = nextOffset
  applied.value = filters
}

async function act(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  try {
    await action()
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) emit('auth-expired')
    ElMessage.error(error instanceof Error ? error.message : '操作失败')
  } finally {
    busy.value = false
  }
}

function download() {
  return act(() => downloadCsv('/admin/knowledge-gaps/export?' + applied.value, 'knowledge-gaps.csv'))
}

function gapPath(gap: Gap) {
  return '/admin/knowledge-gaps/' + encodeURIComponent(gap.id)
}

interface PublicationReport {
  id: string; filename: string; version: number; at: string; predicted: number; answers: number
  rows: { question: string; topic: string; predicted: boolean; state: string }[]
}
const publications = ref<PublicationReport[]>([])
const reportsOpen = ref(false)
const impactLabels: Record<string, string> = {
  pending: '等待复测', unavailable: '原题或依据不可见', unresolved: '复测仍未解决',
  changed: '已引用本制度，答案有变化', unexpected: '预览漏列，答案有变化',
  other_change: '答案有变化，引用其他制度', other_source: '复测引用其他制度',
  unchanged: '已引用本制度，答案一致', answered: '本制度已能回答原题',
}
function showPublications() {
  return act(async () => {
    publications.value = await api<PublicationReport[]>('/admin/knowledge-gaps/publication-reports')
    reportsOpen.value = true
  })
}
interface RegressionJob { retrying: number; escalated_cases: number; next_retry: number | null; batch?: string; id: string; topic: string; reason: string; state: string; done: number; total: number; passed: number }
const suiteJobs = ref<RegressionJob[]>([])
const suitePending = computed(() => suiteJobs.value.some(job => ['queued', 'retry'].includes(job.state)))
async function loadJobs() {
  suiteJobs.value = await api<RegressionJob[]>('/admin/knowledge-gaps/regression-jobs')
}
const regressionLabels: Record<string, string> = { passed: '通过', changed: '需核对变更', failed: '未通过', unavailable: '依据不可见', incomplete: '未完成' }

function regressionRequest(id: string) {
  return api<RegressionReport>('/admin/knowledge-gaps/' + encodeURIComponent(id) + '/regression', { method: 'POST' })
}
function runRegression(gap: Gap) {
  return act(async () => {
    const report = await regressionRequest(gap.id)
    if (selected.value?.id === gap.id) selected.value.regression_report = report
  })
}
function runSuite() {
  return act(async () => {
    suiteJobs.value = await api<RegressionJob[]>('/admin/knowledge-gaps/regression-suite', { method: 'POST' })
    if (!suiteJobs.value.length) ElMessage.info('本部门暂无已解决的原题')
    await load(offset.value)
  })
}

async function loadEvidence(gap: Gap) {
  evidence.value = await api<EvidenceOptions>(gapPath(gap) + '/documents')
}

function edit(target: Gap | string) {
  return act(async () => {
    const gap = typeof target === 'string' ? await api<Gap>('/admin/knowledge-gaps/' + encodeURIComponent(target)) : target
    if (props.gapId && (gap.status === 'resolved' || gap.status === 'ignored' || (!props.globalAdmin && !gap.department_only && gap.status === 'in_review'))) {
      ElMessage.info('此缺口已移出当前待办')
      return
    }
    await loadEvidence(gap)
    selected.value = gap
    action.value = props.globalAdmin && ['pending', 'in_progress'].includes(gap.status) ? 'submit' : ''
    if (!props.globalAdmin && gap.status === 'in_progress') action.value = 'submit'
    if (handlesReview.value && evidence.value.can_supplement && gap.status === 'in_review') action.value = 'approve'
    note.value = ''
    ownerEdit.value = gap.owner_department || ''
    assigneeEdit.value = gap.assigned_username || ''
    documentIds.value = gap.status === 'in_review' && gap.revalidation_result === 'failed' && gap.revalidation_generation?.length
      ? gap.revalidation_generation.filter(ref => documentsById.value.get(ref.document_id)?.version === ref.version).map(ref => ref.document_id)
      : gap.status === 'in_review' ? gap.document_refs.map(ref => ref.id) :
      gap.status === 'in_progress' ? gap.document_refs.filter(ref => documentsById.value.get(ref.id)?.version === ref.version).map(ref => ref.id) : []
    chooseBase(evidence.value.knowledge_bases[0]?.id || '')
    uploadFile.value = undefined
    entryMode.value = props.globalAdmin ? 'text' : 'file'
    suggestedIds.value = suggestEvidence(gap, evidence.value)
    if (suggestedIds.value.length && availableActions.value.includes('submit')) {
      documentIds.value = [...suggestedIds.value]
      action.value = 'submit'
      entryMode.value = 'file'
      if (!props.globalAdmin) note.value = '请根据所选资料复验原问题。'
    }
    importedDepartment.value = null
    entryTitle.value = gap.topic
    entryBody.value = ''
    queued.value = ''
    dialog.value = true
  })
}

function reuseAnswer(event: Event) {
  const picker = event.target as HTMLSelectElement
  const doc = documentsById.value.get(picker.value)
  picker.value = ''
  if (!doc || entryBody.value.trim()) return
  return act(async () => {
    const preview = await api<{ text: string }>('/kbs/' + encodeURIComponent(doc.kb_id) + '/documents/' + encodeURIComponent(doc.id) + '/preview')
    const title = doc.filename.replace(/\.txt$/i, '')
    const text = preview.text.replace(/\r\n/g, '\n')
    const body = text.startsWith(title + '\n\n') ? text.slice(title.length + 2) : text
    if (body.length > 20000) throw new Error('正文超过两万字，请填写对应原题的答案段落')
    importedDepartment.value = doc.department
    entryBody.value = body
  })
}

async function publishAnswer(gap: Gap) {
  const question = chosenQuestion.value
  const body = entryBody.value.trim()
  const target = selectedTarget.value
  if (!question || !body || !target) return
  let result: { id: string; auto_review: boolean }
  try {
    result = await api(gapPath(gap) + '/answers', json('POST', {
      revision: gap.revision, question_id: question.id, answer: body, document_id: target.id,
      document_version: target.version, document_department: target.department,
      visibility: target.classification === 'restricted' ? 'restricted' : target.department ? 'department' : 'public',
    }))
  } catch (error) {
    if (error instanceof ApiError && [403, 409].includes(error.status)) {
      targetChoice.value = ''
      selected.value = await api<Gap>(gapPath(gap))
      await loadEvidence(selected.value)
    }
    throw error
  }
  targetChoice.value = ''
  importedDepartment.value = null
  entryBody.value = ''
  if (result.auto_review) {
    closeDetail()
    ElMessage.success('答案已保存，索引完成后后台将复验全部原题，通过后自动关闭缺口。')
    if (!props.gapId) await load(offset.value)
    return
  }
  const current = await api<Gap>(gapPath(gap))
  selected.value = current
  items.value = items.value.map(item => item.id === current.id ? current : item)
  documentIds.value = [...new Set([...documentIds.value, result.id])]
  await loadEvidence(current)
  const next = evidence.value.questions?.find(item => !item.document_id && item.requester)
  if (next) {
    chooseBase(next.kb_id)
    questionId.value = next.id
  }
  ElMessage.info('答案已保存。补齐其余原题后，系统会自动复验。')
}

function reviewProgress(gap: Gap) {
  const job = gap.auto_review
  if (!job) return ''
  if (job.phase === 'retry') return '预计 ' + new Date(job.due * 1000).toLocaleTimeString('zh-CN') + ' 自动重试'
  if (job.phase === 'exhausted') return '已重试 ' + job.retries + ' 次，待' + (gap.department_only ? '本部门' : '总管理员') + '处理'
  return job.phase === 'indexing' ? '索引就绪后自动复验' : '正在复验原题'
}

function uploadEvidence(autoReview = false) {
  const gap = selected.value
  if (!gap || !kbId.value || !canAddEvidence.value || (props.globalAdmin && !uploadVisibility.value)) return
  const title = entryTitle.value.trim()
  const filename = title.replace(/[\\/:*?"<>|]/g, '_') + '.txt'
  const file = entryMode.value === 'text'
    ? new File([title + '\n\n' + entryBody.value.trim()], filename, { type: 'text/plain;charset=utf-8' })
    : uploadFile.value
  if (!file) return
  const form = new FormData()
  form.append('kb_id', kbId.value)
  form.append('file', file)
  form.append('revision', String(gap.revision))
  if (autoReview) {
    form.append('auto_review', 'true')
    for (const id of documentIds.value) form.append('selected_documents', id)
  }
  form.append('visibility', props.globalAdmin ? uploadVisibility.value : 'department')
  return act(async () => {
    const result = await api<{ id: string; reused: boolean; requeued?: boolean }>(gapPath(gap) + '/documents', { method: 'POST', body: form })
    if (autoReview) {
      closeDetail()
      if (!props.gapId) await load(offset.value)
      ElMessage.success('资料已提交，索引就绪后会自动复验全部原题')
      return
    }
    documentIds.value = [...new Set([...documentIds.value, result.id])]
    action.value = gap.status === 'in_review' ? 'approve' : 'submit'
    if (entryMode.value === 'text') entryBody.value = ''
    else {
      uploadFile.value = undefined
      if (fileInput.value) fileInput.value.value = ''
    }
    queued.value = result.id
    await loadEvidence(gap)
    ElMessage.success(result.requeued ? '文档已重新排队' : result.reused ? '已复用已有文档' : '已提交索引')
  })
}

function closeDetail() {
  dialog.value = false
  if (props.gapId) emit('close')
}

function save() {
  const gap = selected.value
  if (!gap || !action.value) return
  if (directAnswer.value) return act(() => publishAnswer(gap))
  if (!canSave.value) return
  return act(async () => {
    try {
      await api(gapPath(gap), json('PATCH', {
        action: action.value, revision: gap.revision, note: note.value,
        request_public_evidence: action.value === 'submit' && missingPublic.value.length > 0,
        department: action.value === 'assign' ? ownerEdit.value : null,
        assigned_username: action.value === 'assign' ? assigneeEdit.value || null : null,
        document_ids: ['submit', 'approve'].includes(action.value) ? documentIds.value : null,
      }))
    } catch (error) {
      if (handlesReview.value && ['submit', 'approve'].includes(action.value)) {
        // A self-submission can already be saved when its automatic replay fails.
        const current = await api<Gap>(gapPath(gap)).catch(() => null)
        if (current) {
          selected.value = current
          items.value = items.value.map(item => item.id === current.id ? current : item)
          if (action.value === 'submit' && current.status === 'in_review') {
            action.value = 'approve'
            documentIds.value = current.document_refs.map(ref => ref.id)
            note.value = ''
          }
          if (current.revalidation_failure && error instanceof Error && error.message === current.revalidation_reason) {
            throw new Error('复验未通过：' + current.revalidation_failure.detail)
          }
        }
      }
      throw error
    }
    if (action.value === 'start') {
      const current = await api<Gap>(gapPath(gap))
      selected.value = current
      action.value = current.status === 'in_progress' ? 'submit' : ''
      note.value = ''
      items.value = items.value.map(item => item.id === current.id ? current : item)
      ElMessage.success('已开始补充，请关联资料并提交复核')
      return
    }
    const submitted = action.value === 'submit'
    closeDetail()
    if (!props.gapId) await load()
    ElMessage.success((submitted && handlesReview.value) || action.value === 'approve' ? '原问题复验通过，缺口已关闭' :
      submitted ? (evidence.value.needs_manager?'已提交部门负责人复核':'已提交总管理员，当前为待复核') : '缺口处理已保存')
  })
}

function closeManually() {
  const gap = selected.value
  if (!gap || !canCloseManually.value) return
  return act(async () => {
    let reason: string
    try {
      const { value } = await ElMessageBox.prompt('请填写人工确认关闭的理由。', '人工确认关闭', {
        inputType: 'textarea',
        confirmButtonText: '确认关闭',
        cancelButtonText: '取消',
        inputValidator: value => {
          const trimmed = value.trim()
          if (!trimmed) return '请填写人工确认理由'
          return trimmed.length <= 500 || '理由最多 500 字'
        },
      })
      reason = value.trim()
    } catch (error) {
      if (error === 'cancel' || error === 'close') return
      throw error
    }
    await api(gapPath(gap), json('PATCH', { action: 'approve-manual', revision: gap.revision, note: reason }))
    closeDetail()
    if (!props.gapId) await load()
    ElMessage.success('缺口处理已保存')
  })
}

function formatTime(value: string) {
  return new Date(value).toLocaleString('zh-CN')
}

useLiveRefresh(async () => {
  if (busy.value) return
  if (reportsOpen.value) {
    const updated = await api<PublicationReport[]>('/admin/knowledge-gaps/publication-reports')
    if (reportsOpen.value) publications.value = updated
  }
  if (!dialog.value) {
    if (!props.gapId) {
      await load(offset.value)
      if (!props.globalAdmin) await loadJobs()
    }
    return
  }
  const gap = selected.value
  if (!gap) return
  if (canUpload.value && (documentIds.value.some(id => !documentsById.value.has(id)) || originalQuestions.value.some(q => q.status === 'queued' || q.status === 'indexing'))) {
    const options = await api<EvidenceOptions>(gapPath(gap) + '/documents')
    if (selected.value === gap && dialog.value) evidence.value = options
  }
  if (busy.value || (action.value && !gap.auto_review)) return
  const latest = await api<Gap>(gapPath(gap))
  if (selected.value !== gap || busy.value || !dialog.value) return
  if (action.value && (unsavedEvidence.value || note.value.trim() || !gap.auto_review)) return
  if (latest.revision !== gap.revision || latest.regression_report?.at !== gap.regression_report?.at ||
      JSON.stringify(latest.auto_review) !== JSON.stringify(gap.auto_review)) {
    if (latest.status !== gap.status) action.value = ''
    selected.value = latest
    items.value = items.value.map(item => item.id === latest.id ? latest : item)
  }
})
onMounted(async () => {
  if (props.gapId) {
    await edit(props.gapId)
    if (!dialog.value) emit('close')
  } else await act(async () => { await load(); if (!props.globalAdmin) await loadJobs() })
})
</script>

<template>
  <section class="admin-content gap-workspace" :class="{ embedded: gapId }" aria-label="知识缺口">
    <template v-if="!gapId">
    <div class="gap-toolbar gap-heading">
      <div>
        <p class="admin-help">{{ globalAdmin ? '可自行补充资料、分派给管理员，或复核已提交的资料。' : '未答问题每分钟自动归集。补充资料后，系统按原提问人的权限复验。' }}</p>
      </div>
      <div class="gap-tools">
        <el-button class="filter-toggle" :aria-expanded="filtersExpanded" @click="filtersExpanded = !filtersExpanded">{{ filtersExpanded ? '收起筛选' : '筛选条件' }}</el-button>
        <el-button v-if="!globalAdmin" :disabled="busy || suiteJobs.some(j => j.batch && ['queued', 'retry'].includes(j.state))" @click="runSuite">运行本部门回归</el-button>
        <el-button v-if="!globalAdmin" :disabled="busy" @click="showPublications">核对发布影响</el-button>
        <el-button :disabled="busy" @click="download">导出 CSV</el-button>
      </div>
    </div>

    <section v-if="reportsOpen" aria-label="发布影响核对">
      <h3>发布影响核对</h3>
      <el-button size="small" :disabled="busy" @click="showPublications">刷新结果</el-button>
      <el-button size="small" @click="reportsOpen = false">收起</el-button>
      <p v-if="!publications.length">暂无涉及本部门原题的发布记录。</p>
      <details v-for="report in publications" :key="report.id">
        <summary>{{ report.filename }} · 版本 {{ report.version }} · {{ formatTime(report.at) }}</summary>
        <p>发布前预计涉及 {{ report.predicted }} 个缺口、{{ report.answers }} 条历史答复。</p>
        <p>预计涉及、复测仍未解决 {{ report.rows.filter(r => r.predicted && r.state === 'unresolved').length }} 题；
          预览漏列、答案有变化 {{ report.rows.filter(r => !r.predicted && ['unexpected', 'other_change'].includes(r.state)).length }} 题。</p>
        <ul><li v-for="(row, i) in report.rows" :key="i">
          {{ row.question }} · {{ row.predicted ? '预计涉及' : '未列入预览' }} · {{ impactLabels[row.state] }}
        </li></ul>
      </details>
    </section>
    <form class="gap-filters" :class="{ expanded: filtersExpanded }" :inert="busy"
      @change="act(() => load(0, filterQuery()))" @submit.prevent="act(() => load(0, filterQuery()))">
      <label>业务域<select v-model="domain" class="admin-select">
        <option value="">全部业务域</option>
        <option v-for="value in domains" :key="value" :value="value">{{ value }}</option>
      </select></label>
      <label v-if="globalAdmin">责任部门<select v-model="owner" class="admin-select">
        <option value="">全部责任部门</option>
        <option value="_unassigned">待总管理员分派</option>
        <option v-for="value in owners" :key="value" :value="value">{{ value }}</option>
      </select></label>
      <label v-if="globalAdmin">提问部门<select v-model="department" class="admin-select">
        <option value="">全部部门</option>
        <option v-for="value in departments" :key="value" :value="value">{{ value }}</option>
      </select></label>
      <label>状态<select v-model="status" class="admin-select">
        <option value="">全部状态</option>
        <option v-for="(label, value) in statusNames" :key="value" :value="value">{{ label }}</option>
      </select></label>
      <label>最近触发起始日期<input v-model="fromDate" class="admin-select" type="date"></label>
      <label>最近触发结束日期<input v-model="throughDate" class="admin-select" type="date"></label>
      <el-button native-type="submit" :disabled="busy">筛选</el-button>
    </form>

    <section v-if="suiteJobs.length" aria-label="后台原题回归">
      <p role="status">{{ suitePending ? '正在后台回归，可以关闭页面' : '最近的后台回归' }}</p>
      <ul><li v-for="job in suiteJobs" :key="job.id">{{ job.topic }} · {{ job.reason }} ·
        {{ job.state === 'retry' ? '等待重试' : job.state === 'queued' ? '后台处理中' : job.state === 'unavailable' ? '原题已不可用' : '已完成' }}
        · 已复测 {{ job.done }} / {{ job.total }} 题，通过 {{ job.passed }} 题
        <span v-if="job.retrying"> · {{ job.retrying }} 题等待自动重试<span v-if="job.next_retry">（预计 {{ new Date(job.next_retry * 1000).toLocaleTimeString('zh-CN') }}）</span></span>
        <strong v-if="job.escalated_cases"> · {{ job.escalated_cases }} 题连续异常，已提醒本部门</strong></li></ul>
    </section>
    <table v-if="items.length" class="gap-results" aria-label="知识缺口列表">
      <thead><tr>
        <th scope="col">主题 / 业务域</th><th scope="col">提问人数 / 次数</th><th scope="col">补充负责人</th>
        <th scope="col">状态</th><th scope="col">复验结果</th><th scope="col">建议补充</th><th scope="col">操作</th>
      </tr></thead>
      <tbody>
        <tr v-for="row in items" :key="row.id">
          <th scope="row" class="gap-topic"><strong>{{ row.topic }}</strong><small>{{ row.domain }}</small></th>
          <td data-label="提问人数 / 次数">{{ row.asker_count }} 人 · {{ row.frequency }} 次</td>
          <td data-label="补充负责人">
            {{ row.owner_department || '待总管理员分派' }}
            <small v-if="row.owner_department">{{ row.responsible_accounts.join('、') || '待开通部门管理员' }}</small>
          </td>
          <td data-label="状态">
            <el-tag :type="row.status === 'resolved' ? 'success' : row.status === 'ignored' ? 'info' : 'warning'" effect="plain">{{ statusNames[row.status] }}</el-tag>
            <small v-if="row.new_since_closed" class="gap-new">关闭后 +{{ row.new_since_closed }}</small>
          </td>
          <td data-label="复验结果">
            <small v-if="row.auto_review">{{ reviewProgress(row) }}</small>
            <el-tag v-if="row.revalidation_result" :type="revalidationBadges[row.revalidation_result].type" effect="plain">{{ row.resolved_by && row.status !== 'resolved' ? '上次' : '' }}{{ revalidationBadges[row.revalidation_result].label }}</el-tag>
            <span v-else-if="row.status === 'resolved'">无复验记录</span>
            <small v-if="row.resolved_by">{{ row.status === 'resolved' ? '关闭人' : '上次关闭人' }} {{ row.resolved_by }}</small>
            <span v-if="!row.auto_review && !row.revalidation_result && row.status !== 'resolved' && !row.resolved_by">—</span>
          </td>
          <td data-label="建议补充">{{ row.suggested_type || '—' }}</td>
          <td class="gap-detail"><el-button link type="primary" @click="edit(row)">{{ !globalAdmin && row.status === 'in_progress' ? '继续提交' : '详情' }}</el-button></td>
        </tr>
      </tbody>
    </table>
    <p v-else class="gap-empty">当前没有符合条件的缺口</p>

    <div class="confidence-pager">
      <span>共 {{ total }} 组</span>
      <el-button :disabled="busy || offset === 0" @click="act(() => load(offset - limit))">上一页</el-button>
      <span>第 {{ offset / limit + 1 }} 页</span>
      <el-button :disabled="busy || offset + limit >= total" @click="act(() => load(offset + limit))">下一页</el-button>
    </div>

    </template>
    <p v-if="gapId && !selected" role="status">正在加载督办事项…</p>
    <component :is="gapId ? 'div' : ElDialog"
      v-bind="gapId ? {} : { appendToBody: true, modelValue: dialog, title: '知识缺口详情', width: 'min(620px, 94vw)', closeOnClickModal: !busy }"
      @update:model-value="dialog = $event">
      <form v-if="selected" class="editor" @submit.prevent="save">
        <h3 class="gap-title">{{ selected.domain }} · {{ selected.topic }}</h3>
        <p class="admin-help">{{ statusNames[selected.status] }} · {{ selected.asker_count }} 人 · {{ selected.frequency }} 次提问 · 最近 {{ formatTime(selected.latest_at) }}</p>
        <p class="admin-help">责任部门 {{ selected.owner_department || '待总管理员分派' }}<template v-if="selected.responsible_accounts.length"> · {{ selected.responsible_accounts.join('、') }}</template></p>
        <p v-if="globalAdmin && selected.departments.length" class="admin-help">提问部门 {{ selected.departments.join('、') }}</p>
        <p class="admin-help" v-if="selected.updated_by && selected.updated_at">
          上次处理 {{ selected.updated_by }} · {{ formatTime(selected.updated_at) }}
        </p>
        <div class="gap-signals">
          <el-tag v-if="selected.revalidation_result" :type="revalidationBadges[selected.revalidation_result].type" effect="plain">
            {{ selected.resolved_by && selected.status !== 'resolved' ? '上次' : '' }}{{ revalidationBadges[selected.revalidation_result].label }}
          </el-tag>
          <span v-else-if="selected.status === 'resolved'" class="admin-help">无复验记录</span>
          <span v-if="selected.resolved_by" class="admin-help">{{ selected.status === 'resolved' ? '关闭人' : '上次关闭人' }} {{ selected.resolved_by }}</span>
          <el-tag v-for="(count, key) in selected.sources" :key="key" effect="plain">{{ sourceNames[key] }} {{ count }}</el-tag>
        </div>
        <div v-if="selected.samples.length" class="gap-samples">
          <strong>脱敏问题样例</strong>
          <ul><li v-for="sample in selected.samples" :key="sample">{{ sample }}</li></ul>
        </div>
        <section v-if="selected.employee_feedback?.length" class="gap-samples">
          <strong>员工对回传答复的反馈</strong>
          <ul><li v-for="(item, index) in selected.employee_feedback" :key="index">
            {{ item.question }} · {{ item.status === 'solved' ? '已解决' : '仍未解决' }}
            <p v-if="item.parts.length">{{ item.parts.join('、') }}</p><p v-if="item.note">{{ item.note }}</p>
          </li></ul>
        </section>
        <section v-if="selected.regression_count" class="gap-samples">
          <el-button native-type="button" :disabled="busy" @click="runRegression(selected)">复测已解决的原题（{{ selected.regression_count }}）</el-button>
          <template v-if="selected.regression_report">
            <p>最近回归 {{ formatTime(selected.regression_report.at) }}</p>
            <ul><li v-for="(row, i) in selected.regression_report.cases" :key="i">
              {{ row.question }} · {{ regressionLabels[row.state] }} · {{ row.detail }}
            </li></ul>
          </template>
        </section>
        <p>建议补充 {{ selected.suggested_type }}</p>
        <p v-if="selected.auto_review" role="status">{{ reviewProgress(selected) }}</p>
        <p v-if="!globalAdmin && canUpload && selected.status === 'in_progress'" class="admin-help">下一步：关联已有文档，或添加资料并等待索引完成。填写说明后提交复核。</p>
        <div v-if="handlesReview && selected.revalidation_result === 'failed' && selected.revalidation_failure" class="gap-samples" role="status">
          <strong>待补依据的原问题</strong>
          <p>{{ selected.revalidation_reason }}</p>
          <ol>
            <li v-for="failure in selected.revalidation_failures" :key="failure.number">
              <p>{{ failure.kb_name }} · {{ failure.question }}</p>
              <p>{{ failure.detail }}</p>
              <ul v-if="failure.missing.length" aria-label="缺少原文依据的部分">
                <li v-for="part in failure.missing" :key="part">{{ part }}</li>
              </ul>
            </li>
          </ol>
          <el-button v-if="localReview && availableActions.includes('submit')" native-type="button"
            :disabled="busy" @click="supplementAndRetry">补充资料后重试</el-button>
        </div>
        <p v-else-if="selected.revalidation_result === 'failed'" role="status">{{ selected.revalidation_reason }}</p>
        <p v-if="!handlesReview && selected.status === 'in_review'" class="admin-help">已交{{evidence.needs_manager?'部门负责人':'总管理员'}}复核，当前无需再次补充。</p>
        <p v-if="evidence.needs_manager && ['pending','in_progress'].includes(selected.status)" class="admin-help">新资料请从部门自治工作台送审。资料入库后，关联文档并提交负责人复核。</p>
        <div v-if="selected.submitted_by" class="gap-samples">
          <strong>上次提交的资料</strong>
          <p>补充人 {{ selected.submitted_by }}</p>
          <ul v-if="selected.document_refs.length">
            <li v-for="ref in selected.document_refs" :key="ref.id">
              {{ basesById.get(ref.kb_id || documentsById.get(ref.id)?.kb_id || '') || '历史知识库' }} ·
              {{ documentsById.get(ref.id)?.filename || '文档当前不可检索' }} · 版本 {{ ref.version }}
            </li>
          </ul>
          <p v-if="selected.submission_note">{{ selected.submission_note }}</p>
        </div>
        <p v-if="selected.note && selected.note !== selected.submission_note" class="gap-samples">{{ selected.note }}</p>

        <fieldset v-if="availableActions.length" class="gap-action-choices" :disabled="busy">
          <legend>处理方式</legend>
          <div class="gap-action-options">
            <button v-for="option in availableActions" :key="option" type="button"
              :class="{ 'gap-secondary': option === 'ignore' }" :aria-pressed="action === option"
              @click="chooseAction(option)">{{ actionLabel(option) }}</button>
          </div>
        </fieldset>
        <p v-if="action === 'return'" class="admin-help">退回给 {{ selected.owner_department }} · {{ selected.submitted_by }}。请写明需要补充的内容。</p>
        <p v-if="action === 'ignore'" class="admin-help">忽略后会移出待办，处理原因将保留在记录中。</p>
        <details ref="evidenceEditor" v-if="canUpload && evidence.knowledge_bases.length"
          :open="globalAdmin && !suggestedIds.length" class="gap-samples">
          <summary>补充知识资料</summary>
          <p v-if="!globalAdmin" class="admin-help">文档将以{{ selected.owner_department }}专属范围入库。索引完成后可关联文档。</p>
          <label for="gap-kb">资料所属知识库</label>
          <select id="gap-kb" :value="kbId" class="admin-select" :disabled="busy"
            @change="chooseBase(($event.target as HTMLSelectElement).value)">
            <option v-for="base in evidence.knowledge_bases" :key="base.id" :value="base.id">{{ base.name }}</option>
          </select>
          <template v-if="globalAdmin && !directAnswer">
            <label for="gap-visibility">资料可见范围</label>
            <p v-if="uploadBase?.requires_public" class="admin-help">原问题涉及其他部门。请确认正文可以在此知识库内共享，再保存为公共资料。</p>
            <select id="gap-visibility" v-model="uploadVisibility" class="admin-select" :disabled="busy">
              <option disabled value="">请选择可见范围</option>
              <option v-if="selected.owner_department && !uploadBase?.requires_public" value="department">{{ selected.owner_department }}专属</option>
              <option value="public">全员公共（受知识库权限限制）</option>
            </select>
          </template>
          <div class="gap-toolbar">
            <el-radio-group v-model="entryMode" aria-label="补充方式" :disabled="busy">
              <el-radio-button value="file">上传文件</el-radio-button>
              <el-radio-button value="text">直接填写</el-radio-button>
            </el-radio-group>
            <template v-if="entryMode === 'text'">
              <template v-if="directAnswer">
                <label for="gap-answer-question">这段答案对应的原问题</label>
                <select id="gap-answer-question" v-model="questionId" class="admin-select" :disabled="busy">
                  <option disabled value="">请选择一道原问题</option>
                  <option v-for="q in originalQuestions" :key="q.id" :value="q.id">{{ q.label }} · {{ q.requester || '账号已不可用' }}{{ q.status === 'ready' ? '（已发布）' : '' }}</option>
                </select>
                <template v-if="previousAnswers.length">
                  <label for="gap-answer-reuse">带入已保存的正文</label>
                  <select id="gap-answer-reuse" value="" class="admin-select" :disabled="busy || !!entryBody.trim()" @change="reuseAnswer">
                    <option value="" disabled>选择已有正文，或在下方直接填写</option>
                    <option v-for="doc in previousAnswers" :key="doc.id" :value="doc.id">{{ doc.filename }} · {{ doc.department || '全员公共' }} · {{ doc.id.slice(-6) }}</option>
                  </select>
                </template>
                <p v-if="chosenQuestion?.document_id" class="admin-help">{{ chosenQuestion.status === 'ready' ? '已有已发布答案，再次发布会更新这道题的答案。' : chosenQuestion.status === 'failed' ? '上次索引失败，请在文档列表重建索引。' : '答案已保存，正在建立索引。' }}</p>
              </template>
              <el-input v-else v-model="entryTitle" aria-label="资料标题" placeholder="资料标题" maxlength="80" :disabled="busy" />
              <el-input v-model="entryBody" type="textarea" aria-label="补充正文" :placeholder="directAnswer ? '填写用户再问这道题时应收到的完整答案' : '填写可供查询的具体内容，如处理步骤、时限和联系渠道'" :rows="5" maxlength="20000" show-word-limit :disabled="busy" />
              <template v-if="directAnswer">
                <label for="gap-answer-target">追加到哪份文档<span v-if="chosenQuestion?.requester">（{{ chosenQuestion.requester }} 可见）</span></label>
                <select id="gap-answer-target" v-model="targetChoice" class="admin-select" :disabled="busy || !chosenQuestion || !answerTargets.length">
                  <option disabled value="">请选择目标文档</option>
                  <option v-for="doc in answerTargets" :key="doc.id" :value="targetKey(doc)">{{ doc.filename }} · {{ targetScope(doc) }} · 版本 {{ doc.version }} · {{ doc.id.slice(-6) }}</option>
                </select>
                <p v-if="chosenQuestion && !answerTargets.length" class="admin-help">当前知识库没有该提问账号可见且可追加的文档。</p>
                <p v-if="selectedTarget" class="admin-help">答案将追加到《{{ selectedTarget.filename }}》末尾，沿用{{ targetScope(selectedTarget) }}的访问范围。</p>
              </template>
            </template>
            <input v-show="entryMode === 'file'" ref="fileInput" type="file" aria-label="补充文档" accept=".pdf,.docx,.md,.markdown,.txt,.xlsx"
              :disabled="busy" @change="uploadFile = ($event.target as HTMLInputElement).files?.[0]">
            <el-button v-if="canReviewUpload" type="primary" native-type="button" :disabled="busy || !kbId || !canAddEvidence || (globalAdmin && !uploadVisibility)" @click="uploadEvidence(true)">{{ entryMode === 'text' ? '保存并复验' : '上传并复验' }}</el-button>
            <el-button v-if="!directAnswer" native-type="button" :disabled="busy || !kbId || !canAddEvidence || (globalAdmin && !uploadVisibility)" @click="uploadEvidence()">{{ canReviewUpload ? '仅保存并索引' : entryMode === 'text' ? '保存正文并索引' : '上传并索引' }}</el-button>
          </div>
          <p v-if="queued && documentsById.has(queued)" class="admin-help">{{ documentIds.includes(queued) ? '索引已完成，补充资料已选中。' : '索引已完成，可在下方选择这份资料。' }}</p>
          <p v-else-if="queued" class="admin-help">索引完成后，文档会出现在补充资料列表。可在知识库文档列表查看索引状态。</p>
        </details>

        <template v-if="availableActions.length">
          <template v-if="action === 'assign'">
            <label for="gap-owner">责任部门</label>
            <select id="gap-owner" v-model="ownerEdit" class="admin-select" @change="assigneeEdit = ''">
              <option value="" disabled>选择负责补充的部门</option>
              <option v-for="value in assignmentDepartments ?? owners" :key="value" :value="value" :disabled="value === '未登记'">{{ value }}</option>
            </select>
            <label for="gap-assignee">接手管理员</label>
            <select id="gap-assignee" v-model="assigneeEdit" class="admin-select" :disabled="!ownerEdit || busy">
              <option value="">按责任部门分派</option>
              <option v-for="person in eligibleAssignees" :key="person.username" :value="person.username">{{ person.username }}</option>
            </select>
          </template>
          <p v-if="directAnswer" class="admin-help">发布后，能查看这份资料的用户在同一知识库复问所选原题，会收到你填写的答案。全部原题补齐后，后台将按原提问人的当前权限复验，通过后自动关闭缺口。</p>
          <template v-else-if="action === 'submit' || action === 'approve'">
            <label for="gap-document">{{ globalAdmin ? '本次复验使用的资料' : '已完成索引的补充文档' }}</label>
            <p v-if="suggestedIds.some(id => documentIds.includes(id))" class="admin-help">
              已按标题自动选入可见资料，可更换。请核对正文，提交后再复验原问题。
            </p>
            <el-select id="gap-document" v-model="documentIds" multiple filterable clearable placeholder="为每个受影响知识库选择文档">
              <el-option v-for="document in evidence.documents" :key="document.id" :value="document.id"
                :label="(basesById.get(document.kb_id) || '') + ' · ' + document.filename + ' · ' + (document.department || '全员公共')" />
            </el-select>
            <p v-if="missingBases.length" class="admin-help">
              还需为以下知识库各关联至少一份已完成索引的资料：{{ missingBases.map(base => base.name).join('、') }}。
            </p>
            <div v-for="base in missingPublic" :key="base.id" class="gap-scope-hint">
              <p v-if="globalAdmin">「{{ base.name }}」缺少公共资料。请选择一份能回答原问题的公共文档，或在此库补充公共资料后复验。</p>
              <p v-else-if="localReview">请为「{{ base.name }}」关联原提问人可读取的公共文档。</p>
              <p v-else>「{{ base.name }}」涉及其他部门，可关联公共资料，或交给总管理员补齐。</p>
              <el-button v-if="globalAdmin" native-type="button" :disabled="busy || (unsavedEvidence && kbId !== base.id)" @click="addPublicEvidence(base.id)">在此库补充公共资料</el-button>
            </div>
            <p v-if="handlesReview" class="admin-help">系统会按原提问人的权限复验，能从所选资料回答原问题后自动关闭。</p>
            <p v-if="unsavedEvidence" role="status">请先保存上方填写的正文或上传文件，再提交所选资料。</p>
          </template>
          <label v-if="!directAnswer && action && action !== 'approve'" for="gap-note">{{ action === 'assign' ? '移交说明' : action === 'return' ? '退回原因' : action === 'ignore' ? '忽略原因' : '处理说明' }}{{ requiresNote ? '（必填）' : '（可选）' }}</label>
          <el-input v-if="!directAnswer && action && action !== 'approve'" id="gap-note" v-model="note" type="textarea" maxlength="500" :rows="2" />
        </template>
        <div class="editor-actions">
          <el-button v-if="!gapId" native-type="button" :disabled="busy" @click="closeDetail">关闭详情</el-button>
          <el-button v-if="canCloseManually" native-type="button" :disabled="busy" @click="closeManually">人工确认关闭</el-button>
          <el-button v-if="availableActions.length" type="primary" native-type="submit" :disabled="directAnswer ? !chosenQuestion || !entryBody.trim() || !selectedTarget : !canSave" :loading="busy">{{ directAnswer ? '确认追加并发布答案' : submitLabel }}</el-button>
        </div>
      </form>
    </component>
  </section>
</template>

<style scoped>
.gap-action-choices { min-width: 0; margin: 0; padding: 0; border: 0; }
.gap-action-choices legend { padding: 0; margin-bottom: 8px; font-weight: 600; }
.gap-action-options { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; }
.gap-action-options button { padding: 7px 12px; background: white; border: 1px solid #cbd7d4; border-radius: 6px; font: inherit; color: #28453f; cursor: pointer; }
.gap-action-options .gap-secondary { margin-inline-start: auto; border-color: transparent; color: #596760; }
.gap-action-options button[aria-pressed="true"] { border-color: #087b6e; background: #edf7f4; color: #075e54; font-weight: 600; }
.gap-action-options button:focus-visible { outline: 2px solid #087b6e; outline-offset: 2px; }
.gap-scope-hint { padding: 10px 12px; border-radius: 6px; background: #fcf6e9; color: #644915; }
.gap-scope-hint p { margin: 0; }
.gap-scope-hint .el-button { margin-top: 8px; }
.gap-workspace { container-type: inline-size; min-width: 0; }
.gap-workspace.embedded { overflow-y: auto; overscroll-behavior: contain; padding: 2px 4px 4px; }
.gap-heading h3 { margin: 0 0 2px; font-size: 18px; color: #243e37; }
.gap-heading p { margin: 0; }
.gap-tools { display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }
.gap-tools .el-button { margin: 0; }
.filter-toggle { display: none; }
.gap-filters { display: grid; grid-template-columns: repeat(4,minmax(0,1fr)); align-items: end; gap: 10px 14px; padding: 12px; margin-bottom: 14px; border-radius: 8px; background: #f4f8f6; }
.gap-filters label { display: grid; min-width: 0; gap: 4px; color: #415b52; font-size: 13px; }
.gap-filters .admin-select { width: 100%; min-width: 0; box-sizing: border-box; }
.gap-filters button { justify-self: start; }
.gap-results { width: 100%; border-collapse: collapse; table-layout: fixed; line-height: 1.45; }
.gap-results :is(th,td) { padding: 10px 8px; text-align: left; overflow-wrap: anywhere; border-bottom: 1px solid #e0e9e5; }
.gap-results thead th { background: #f0f5f2; color: #405c53; font-weight: 600; }
.gap-results thead th:first-child { width: 22%; }
.gap-results thead th:nth-child(2) { width: 6%; }
.gap-results thead th:last-child { width: 7%; }
.gap-results small { display: block; color: #5c7269; font-weight: 400; }
.gap-results .gap-new { color: #934b0f; }
.gap-topic { color: #233f35; }
.gap-empty { padding: 18px 8px; text-align: center; color: #596d64; }
@container (max-width: 720px) {
  .filter-toggle { display: inline-flex; }
  .gap-filters { display: none; grid-template-columns: repeat(2,minmax(0,1fr)); }
  .gap-filters.expanded { display: grid; }
  .gap-results, .gap-results tbody { display: block; }
  .gap-results thead { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
  .gap-results tr { display: grid; grid-template-columns: repeat(2,minmax(0,1fr)); gap: 10px 14px; border: 1px solid #dce6e1; border-radius: 8px; padding: 12px; margin-bottom: 8px; }
  .gap-results tbody :is(th,td) { padding: 0; border: 0; }
  .gap-results td[data-label]::before { content: attr(data-label); display: block; font-size: 12px; color: #5c7269; }
  .gap-topic { grid-column: 1; grid-row: 1; }
  .gap-detail { grid-column: 2; grid-row: 1; justify-self: end; }
}
</style>
