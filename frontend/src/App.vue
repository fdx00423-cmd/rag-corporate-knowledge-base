<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { useAutoSearch } from './autoSearch'
import { uploadWithRetry } from './uploadRetry'
import { departmentChangeEvent, readData } from './api'
import { computed, nextTick, onMounted, onUnmounted, ref, watch } from 'vue'
import 'element-plus/es/components/empty/style/css'
import { ElEmpty, ElMessage, ElMessageBox } from 'element-plus'
import { ArrowLeft, Bell, ChatLineSquare, Collection, Document, FolderOpened, Grid, Monitor, Tickets } from '@element-plus/icons-vue'
import { ApiError, api, accessLabel, confidenceLabels, json, streamAnswer, roleNames, type ReviewTicket, type Citation, type CitationContext, type Conversation, type DocumentRow, type Knowledge, type Message } from './api'
import { useAuth } from './store'
import OrganizationDesk from './OrganizationDesk.vue'
import ClosureDesk from './ClosureDesk.vue'
import DecisionDesk from './DecisionDesk.vue'
import OntologyWorkspace from './OntologyWorkspace.vue'
import OntologyAdmin from './OntologyAdmin.vue'
import AdminPanel from './AdminPanel.vue'
import GapAdmin from './GapAdmin.vue'
import ReviewTickets from './ReviewTickets.vue'
import ReviewTicketCard from './ReviewTicketCard.vue'
import AnswerFeedback from './AnswerFeedback.vue'
import ResolutionFeedback from './ResolutionFeedback.vue'
import EnvironmentMonitor from './EnvironmentMonitor.vue'
import EnvironmentInbox from './EnvironmentInbox.vue'
import DocumentSearch from './DocumentSearch.vue'
import DocumentPreview from './DocumentPreview.vue'

const auth = useAuth()
const booting = ref(true)
const busy = ref(false)
const sending = ref(false)
const admin = computed(() => auth.user?.role === 'admin')
const decisionsOpen = ref(false)
const decisionRule = ref('')
const decisionTask = ref('')
const decisionAmount = ref('')
const objectView = ref<InstanceType<typeof OntologyWorkspace>>()
function openDecisions(rule = '', task = '', amount = '') {
  decisionAmount.value = amount
  decisionTask.value = task
  decisionRule.value = rule
  decisionsOpen.value = true
}
const adminPath = '/admin'
const environmentPath = '/admin/environment'
const loginPath = '/login'
const address = ref(new URL(window.location.href))
const path = computed(() => address.value.pathname.replace(/\/+$/, '') || '/')
const adminRequested = computed(() => isAdminPath(path.value))
const adminLogin = computed(() => isAdminPath(address.value.searchParams.get('next')))
const manager = computed(() => auth.user?.role === 'department_manager')
const departmentAdmin = computed(() => auth.user?.role === 'department_admin')
const departmentPage = ref<'gaps' | 'review'>('review')
const departmentPageTitle = computed(() => departmentPage.value === 'review' ? '本部门人工工单' : '本部门知识缺口')
const username = ref('')
const password = ref('')
const loginPasswordInput = ref<{ focus: () => void }>()
const loginRoles = [
  {
    id: 'admin',
    label: '超级管理员',
    accounts: [{ label: '超级管理员', username: 'admin' }],
  },
  {
    id: 'department_manager',
    label: '部门负责人',
    accounts: [
      { label: '人力资源部', username: 'hr_manager' }, { label: '财务部', username: 'finance_manager' },
      { label: '行政部', username: 'office_manager' }, { label: '研发部', username: 'dev_manager' },
      { label: '运维部', username: 'ops_manager' }, { label: '销售部', username: 'sales_manager' },
      { label: '采购部', username: 'procurement_manager' }, { label: '客户服务部', username: 'support_manager' },
    ],
  },
  {
    id: 'department_admin',
    label: '部门管理员',
    accounts: [
      { label: '人力资源部', username: 'hr_admin' },
      { label: '财务部', username: 'finance_admin' },
      { label: '行政部', username: 'office_admin' },
      { label: '研发部', username: 'dev_admin' },
      { label: '运维部', username: 'ops_admin' },
      { label: '销售部', username: 'sales_admin' },
      { label: '采购部', username: 'procurement_admin' },
      { label: '客户服务部', username: 'support_admin' },
    ],
  },
  {
    id: 'employee',
    label: '普通员工',
    accounts: [
      { label: '人力资源部', username: 'hr_demo' },
      { label: '财务部', username: 'finance_demo' },
      { label: '行政部', username: 'office_demo' },
      { label: '研发部', username: 'dev_demo' },
      { label: '运维部', username: 'ops_demo' },
      { label: '销售部', username: 'sales_demo' },
      { label: '采购部', username: 'procurement_demo' },
      { label: '客户服务部', username: 'support_demo' },
      { label: '通用演示账号', username: 'demo' },
    ],
  },
] as const
const selectedLoginRole = ref<(typeof loginRoles)[number]['id']>()
const activeLoginRole = computed(() => loginRoles.find(entry => entry.id === selectedLoginRole.value))
const bookVisibility = ref<Knowledge['visibility']>('admin')
const bookDepartment = ref('')
const bookScopeValid = computed(() => bookVisibility.value !== 'department' || (bookDepartment.value.trim().length > 0 && [...bookDepartment.value.trim()].length <= 80))
const books = ref<Knowledge[]>([])
const selected = ref<Knowledge>()
const files = ref<DocumentRow[]>([])
const previewId = ref('')
const previewFile = computed(() => files.value.find(file => file.id === previewId.value && file.status !== 'deleting'))
const exampleTopics = [
  { documents: ['差旅与费用报销制度.md', '费用报销与票据要求.md'], label: '报销材料', question: '出差回来报销要准备哪些材料？' },
  { documents: ['出差申请与差旅标准.md'], label: '出差申请', question: '出差前如何申请？' },
  { documents: ['采购申请与合同协作流程.md'], label: '采购申请', question: '采购申请如何审批？' },
]
const availableExamples = computed(() => {
  const ready = new Set(files.value.filter(file => file.status === 'ready').map(file => file.filename))
  return exampleTopics.filter(topic => topic.documents.some(name => ready.has(name))).slice(0, 2)
})
const removedDocumentIds = ref(new Set<string>())
const rooms = ref<Conversation[]>([])
const room = ref('')
const messages = ref<Message[]>([])
const reviewUpdates = computed(() => messages.value.filter(m => m.resolution_notice?.answer_changed && !m.resolution_notice.feedback))
function jumpToUpdate() {
  const first = reviewUpdates.value[0]
  if (first) document.getElementById('resolution-' + first.id)?.scrollIntoView({ block: 'center' })
}
const feedbackPending = ref(new Set<number>())
const tab = ref('objects')
const environmentOpen = computed(() => admin.value && path.value === environmentPath)
const environmentInboxOpen = ref(false)
const environmentUnread = ref(0)
const environmentAlarmId = ref('')

const departmentOpen = ref(false)
const adminOpen = computed(() => admin.value ? path.value === adminPath : departmentOpen.value)
const questionHistoryOpen = ref(false)
const historySearch = ref('')
const createEmployeeOnOpen = ref(false)
const passwordOpen = ref(false)
const oldPassword = ref('')
const newPassword = ref('')
const confirmPassword = ref('')
const question = ref('')
interface Lookup {
  multiple?: boolean
  warning?: string
  links: Array<{
    id: string; subject: string; predicate: string; target: string; citation?: Citation; object_type?: string
    automatic?: boolean
    proof?: {subject:string; predicate:string; target:string; citation?:Citation}[]
    comparison?: { actual:string; outcome:string; breach:boolean; unit:string; difference:string; department:string }
    rule_id?: string
  }>
}
const lookup = ref<Lookup>()
watch([question, room, selected, tab, adminOpen, environmentOpen, environmentInboxOpen], () => {
  lookup.value = undefined
}, { flush: 'sync' })
const fileInput = ref<HTMLInputElement>()
const uploadOpen = ref(false)
type Visibility = 'public' | 'department' | 'restricted'
interface UploadRow {
  id: number
  file: File
  visibility: Visibility
  department: string
  error?: string
  previewRetry?: { key: string; count: number; due: number }
  impactError?: { key: string; message: string }
  impact?: { preview_revision?: string; key: string; gaps: number; answers: number; items: { id: string; topic: string; answers: number; questions: string[] }[]; documents: { id: string; filename: string; version: number }[]; reused?: boolean }
}
type UploadResult = { id: string; status: string; reused: boolean; requeued?: boolean } | { error: string }
const maxUploadFiles = 30
const maxUploadBytes = 10 * 1024 * 1024
let nextUploadId = 0
const uploadRows = ref<UploadRow[]>([])
const uploadRetry = ref(0)
function validScope(row: UploadRow) {
  if (row.visibility !== 'department') return true
  const length = [...row.department.trim()].length
  return length > 0 && length <= 80
}
const uploadReady = computed(() => uploadRows.value.length > 0 && uploadRows.value.every(validScope))
const departments = ref<string[]>([])
const documentFilter = ref('')
const scopeFilter = ref('all')
const visibleFiles = computed(() => files.value.filter(file =>
  file.filename.toLowerCase().includes(documentFilter.value.trim().toLowerCase()) &&
  (scopeFilter.value === 'all' || (scopeFilter.value === 'public' ? file.classification === 'shared' && !file.department :
    scopeFilter.value === 'department' ? file.classification === 'shared' && !!file.department : file.classification === 'restricted')),
))
const accessTarget = ref<DocumentRow>()
const accessOpen = ref(false)
const accessVisibility = ref<Visibility>('department')
const accessDepartment = ref('')
const uploadSourceUrl = ref('')
const buildModel = ref(false)
const feed = ref<HTMLElement>()
const editor = ref(false)
const editing = ref(false)
const name = ref('')
const description = ref('')
const evidenceOpen = ref(false)
const evidencePanel = ref<HTMLElement>()
const evidence = ref<Citation>()
const evidenceContext = ref<CitationContext>()
const evidenceError = ref('')
const evidenceLoading = ref(false)
let evidenceRequest: AbortController | undefined
const statusNames: Record<string, string> = {
  queued: '排队中', indexing: '索引中', ready: '可检索', failed: '失败', deleting: '待清理',
}
let localMessageId = 0
let streamController: AbortController | undefined
let refreshTimer: number | undefined

function showError(error: unknown) {
  if (error instanceof DOMException && error.name === 'AbortError') return
  if (error === 'cancel' || error === 'close') return
  if (error instanceof ApiError && error.status === 401 && auth.user) logout()
  ElMessage.error(error instanceof Error ? error.message : '操作失败')
}

async function act(action: () => Promise<void>) {
  if (busy.value || sending.value) return
  busy.value = true
  try { await action() } catch (error) { showError(error) } finally { busy.value = false }
}

function closeEvidence() {
  evidenceRequest?.abort()
  evidenceOpen.value = false
}

async function scrollToCitation() {
  await nextTick()
  evidencePanel.value?.querySelector('[data-citation-target]')?.scrollIntoView({ block: 'nearest' })
}

async function openEvidence(message: Message | null, citation: Citation) {
  if (message && !room.value) return
  evidenceRequest?.abort()
  const request = new AbortController()
  evidenceRequest = request
  evidence.value = citation
  evidenceContext.value = undefined
  evidenceError.value = ''
  evidenceLoading.value = true
  evidenceOpen.value = true
  try {
    const context = await readData<CitationContext>(
      message ? '/conversations/' + room.value + '/messages/' + message.id + '/citations/' + citation.number : citation.preview_url.replace(/^\/api/, ''),
      request.signal,
    )
    if (!request.signal.aborted) {
      evidenceContext.value = context
      evidenceLoading.value = false
      await scrollToCitation()
    }
  } catch (error) {
    if (request.signal.aborted) return
    if (error instanceof ApiError && error.status === 401) {
      showError(error)
      return
    }
    evidenceError.value = error instanceof ApiError ? error.message : '原文加载失败，请稍后再试。'
  } finally {
    if (evidenceRequest === request) evidenceLoading.value = false
  }
}

async function toggleFeedback(message: Message) {
  const conversation = room.value
  if (!conversation || message.id < 1 || feedbackPending.value.has(message.id)) return
  feedbackPending.value.add(message.id)
  const downvoted = !message.downvoted
  try {
    await api('/conversations/' + conversation + '/messages/' + message.id + '/feedback', json('PUT', { downvoted }))
    if (room.value === conversation) {
      const current = messages.value.find(item => item.id === message.id)
      if (current) current.downvoted = downvoted
    }
  } catch (error) {
    showError(error)
  } finally {
    feedbackPending.value.delete(message.id)
  }
}

const { rows: pastQuestions, loading: historyLoading, errorMessage: historyError,
  searched: historySearched, search: loadQuestionHistory } = useAutoSearch<{ content: string; asked_at: string | null }>(
  () => questionHistoryOpen.value && selected.value
    ? '/kbs/' + selected.value.id + '/question-history?q=' + encodeURIComponent(historySearch.value.trim()) : '',
  error => { if (error instanceof ApiError && error.status === 401) logout() },
)

function updateTicket(message: Message, ticket: ReviewTicket) {
  for (const entry of messages.value) {
    const current = entry.disposition?.ticket
    if (entry !== message && current?.id !== ticket.id) continue
    if (current && current.revision > ticket.revision) continue
    entry.disposition = { ...(entry.disposition ?? { type: 'handoff' }), ticket_id: ticket.id,
      ticket_status: ticket.status, ticket }
  }
}

function handledByTicket(message: Message) {
  const ticket = message.disposition?.ticket
  return !!ticket?.department_only && !message.citations.length && message.citation_status !== 'unavailable'
}

function answerParts(message: Pick<Message, 'content' | 'citations'>) {
  const references = new Map(message.citations.map(citation => ['[' + citation.number + ']', citation]))
  return message.content.split(/(\[\d{1,8}\])/g).map(text => ({ text, citation: references.get(text) }))
}

function editPassword() {
  oldPassword.value = ''
  newPassword.value = ''
  confirmPassword.value = ''
  passwordOpen.value = true
}

async function savePassword() {
  if (newPassword.value !== confirmPassword.value) {
    ElMessage.warning('两次输入的新密码不一致')
    return
  }
  await act(async () => {
    await api('/auth/password', json('POST', {
      current_password: oldPassword.value, password: newPassword.value,
    }))
    logout()
    ElMessage.success('密码已更新，请重新登录')
  })
}

function logout() {
  streamController?.abort()
  questionHistoryOpen.value = false
  historySearch.value = ''
  environmentInboxOpen.value = false
  departmentOpen.value = false
  editor.value = false
  editing.value = false
  name.value = ''
  description.value = ''
  passwordOpen.value = false
  uploadOpen.value = false
  uploadRows.value = []
  departments.value = []
  accessOpen.value = false
  oldPassword.value = ''
  newPassword.value = ''
  confirmPassword.value = ''
  closeEvidence()
  auth.logout()
  syncAddress()
  environmentUnread.value = 0
  books.value = []
  selected.value = undefined
  files.value = []
  rooms.value = []
  room.value = ''
  messages.value = []
  question.value = ''
  tab.value = 'objects'
  decisionsOpen.value = false
  decisionRule.value = ''
}

function loadFiles(id: string) {
  return api<DocumentRow[]>('/kbs/' + id + '/documents')
}

function loadRooms(id: string) {
  return api<Conversation[]>('/conversations?kb_id=' + encodeURIComponent(id))
}

async function openBook(book?: Knowledge, navigate = true) {
  if (navigate) openKnowledge()
  if (navigate || book?.id !== selected.value?.id) tab.value = 'objects'
  closeEvidence()
  if (book?.id !== selected.value?.id) {
    questionHistoryOpen.value = false
    historySearch.value = ''
    question.value = ''
    removedDocumentIds.value.clear()
  }
  documentFilter.value = ''
  scopeFilter.value = 'all'
  selected.value = book
  room.value = ''
  messages.value = []
  files.value = []
  rooms.value = []
  if (!book || book.deleting) return
  const [documentList, conversationList] = await Promise.all([loadFiles(book.id), loadRooms(book.id)])
  files.value = documentList
  rooms.value = conversationList
}

async function refreshBooks(preferred?: string) {
  books.value = await api<Knowledge[]>('/kbs')
  if (admin.value) departments.value = await api<string[]>('/departments')
  await openBook(books.value.find(book => book.id === preferred) ?? books.value.find(book => !book.deleting), false)
}

async function signIn() {
  await act(async () => {
    await auth.login(username.value, password.value)
    password.value = ''
    syncAddress()
    await refreshBooks()
    void refreshEnvironmentUnread()
  })
}

function fillLoginUsername(account: string) {
  if (username.value !== account) password.value = ''
  username.value = account
  loginPasswordInput.value?.focus()
}

function editBook(book?: Knowledge) {
  openKnowledge()
  editing.value = Boolean(book)
  name.value = book?.name ?? ''
  description.value = book?.description ?? ''
  bookVisibility.value = book?.visibility ?? 'admin'
  bookDepartment.value = book?.department ?? ''
  editor.value = true
}

function isAdminPath(value: string | null): value is typeof adminPath | typeof environmentPath {
  return value === adminPath || value === environmentPath
}

function setAddress(target: string, replace = false) {
  const current = window.location.pathname + window.location.search + window.location.hash
  if (current !== target) {
    if (replace) window.history.replaceState(null, '', target)
    else window.history.pushState(null, '', target)
  }
  address.value = new URL(window.location.href)
}

function syncAddress() {
  address.value = new URL(window.location.href)
  const current = path.value
  const next = address.value.searchParams.get('next')
  const alarmId = address.value.searchParams.get('environment_alarm')
  const hasAlarm = alarmId !== null && /^[0-9a-f]{32}$/.test(alarmId)
  if (!auth.user) {
    const query = new URLSearchParams()
    const destination = isAdminPath(current) ? current : current === loginPath && isAdminPath(next) ? next : null
    if (destination) query.set('next', destination)
    else if (hasAlarm) query.set('environment_alarm', alarmId)
    setAddress(loginPath + (query.size ? '?' + query : ''), true)
    return
  }
  const knowledgeDestination = hasAlarm ? '/?environment_alarm=' + alarmId : '/'
  if (current === loginPath) {
    setAddress(admin.value && isAdminPath(next) ? next : knowledgeDestination, true)
  } else if (isAdminPath(current)) {
    if (!admin.value) setAddress(knowledgeDestination, true)
    else if (address.value.pathname !== current) setAddress(current, true)
  }
  closeEvidence()
  departmentOpen.value = false
  createEmployeeOnOpen.value = false
  environmentInboxOpen.value = !adminRequested.value && hasAlarm
  environmentAlarmId.value = environmentInboxOpen.value ? alarmId ?? '' : ''
}

function openKnowledge() {
  if (adminRequested.value || address.value.search || path.value !== '/') setAddress('/')
  closeEvidence()
  departmentOpen.value = false
  environmentInboxOpen.value = false
}

function returnToKnowledge() {
  tab.value = 'objects'
  openKnowledge()
  if (!selected.value) void act(() => refreshBooks())
}

function openAdmin(createEmployee = false) {
  closeEvidence()
  environmentInboxOpen.value = false
  if (admin.value) {
    createEmployeeOnOpen.value = createEmployee
    setAddress(adminPath)
  } else if (departmentAdmin.value) {
    departmentOpen.value = true
  }
}

function openEnvironment() {
  closeEvidence()
  environmentInboxOpen.value = false
  setAddress(environmentPath)
}

function showAllEnvironmentNotifications() {
  openKnowledge()
  environmentAlarmId.value = ''
  environmentInboxOpen.value = true
}

async function refreshEnvironmentUnread() {
  const userId = auth.user?.id
  if (userId === undefined) return
  try {
    const result = await api<{ count: number }>('/environment/notifications/unread')
    if (auth.user?.id === userId) environmentUnread.value = result.count
  } catch (error) {
    // A temporarily unavailable inbox must not interrupt the active workbench.
    if (error instanceof ApiError && error.status === 401 && auth.user?.id === userId) logout()
  }
}

async function saveBook() {
  await act(async () => {
    const existing = editing.value && selected.value?.id
    const result = await api<{ id: string }>(
      existing ? '/kbs/' + existing : '/kbs',
      json(existing ? 'PATCH' : 'POST', { name: name.value, description: description.value, visibility: bookVisibility.value, department: bookVisibility.value === 'department' ? bookDepartment.value.trim() : null }),
    )
    editor.value = false
    await refreshBooks(result.id)
    ElMessage.success('业务空间已保存')
  })
}

async function removeBook(book: Knowledge) {
  await act(async () => {
    await ElMessageBox.confirm('将删除该空间的业务关系、任务、文档和会话历史。', '删除「' + book.name + '」', { type: 'warning' })
    editor.value = false
    try {
      await api('/kbs/' + book.id, { method: 'DELETE' })
    } finally {
      await refreshBooks(book.id)
    }
  })
}

function openUpload() {
  uploadRows.value = []
  buildModel.value = false
  uploadSourceUrl.value = ''
  uploadOpen.value = true
}

function addUploadFiles(event: Event) {
  const input = event.target as HTMLInputElement
  const selectedFiles = Array.from(input.files || [])
  input.value = ''
  if (!selectedFiles.length) return
  const valid = selectedFiles.filter(file => file.size > 0 && file.size <= maxUploadBytes)
  if (valid.length + uploadRows.value.length > maxUploadFiles) {
    ElMessage.warning('每批最多上传 ' + maxUploadFiles + ' 份文档')
    return
  }
  if (valid.length !== selectedFiles.length) ElMessage.warning('已跳过空文件和超过 10 MB 的文件')
  for (const file of valid) {
    uploadRows.value.push({
      id: nextUploadId++, file, visibility: 'department',
      department: (selected.value?.visibility === 'department' && selected.value.department) || auth.user?.department || '',
    })
  }
}

function impactKey(row: UploadRow) {
  return JSON.stringify([auth.user?.id, auth.user?.role, auth.user?.department, selected.value?.id, row.visibility, row.visibility === 'department' ? row.department.trim() : null])
}
const previewEnabled = computed(() => uploadOpen.value && !!selected.value && !!auth.user?.gaps_enabled)
function needsPreview(row: UploadRow) {
  const key = impactKey(row)
  return validScope(row) && row.impact?.key !== key && row.impactError?.key !== key
}
const pendingPreview = computed(() => previewEnabled.value && uploadRows.value.some(needsPreview))
let previewTimer: number | undefined
let activePreview: { row: UploadRow; key: string; controller: AbortController } | undefined
let disposed = false

function retryDue(row: UploadRow) {
  return row.previewRetry?.key === impactKey(row) ? row.previewRetry.due : 0
}
function schedulePreview() {
  window.clearTimeout(previewTimer)
  if (activePreview && (!previewEnabled.value || !uploadRows.value.includes(activePreview.row) ||
      impactKey(activePreview.row) !== activePreview.key)) activePreview.controller.abort()
  if (!disposed && !activePreview && pendingPreview.value) {
    const earliest = Math.min(...uploadRows.value.filter(needsPreview).map(retryDue))
    previewTimer = window.setTimeout(previewNext, Math.max(200, earliest - Date.now()))
  }
}
async function previewNext() {
  const book = selected.value
  const row = uploadRows.value.find(row => needsPreview(row) && retryDue(row) <= Date.now())
  if (disposed || activePreview || !previewEnabled.value || !book || !row) return
  const key = impactKey(row)
  const controller = new AbortController()
  activePreview = { row, key, controller }
  let timedOut = false
  const timeout = window.setTimeout(() => { timedOut = true; controller.abort() }, 120000)
  try {
    const form = new FormData()
    form.append('file', row.file)
    form.append('classification', row.visibility === 'restricted' ? 'restricted' : 'shared')
    if (row.visibility === 'department') form.append('department', row.department.trim())
    const result = await api<NonNullable<UploadRow['impact']>>('/kbs/' + book.id + '/documents/impact',
      { method: 'POST', body: form, signal: controller.signal })
    if (!controller.signal.aborted && key === impactKey(row)) {
      row.impact = { ...result, key }
      delete row.previewRetry
    }
  } catch (e) {
    if ((controller.signal.aborted && !timedOut) || disposed || !previewEnabled.value ||
        !uploadRows.value.includes(row) || key !== impactKey(row)) return
    const temporary = timedOut || e instanceof TypeError ||
      (e instanceof ApiError && [408, 500, 502, 503, 504].includes(e.status))
    const count = row.previewRetry?.key === key ? row.previewRetry.count : 0
    if (temporary && count < 2) {
      row.previewRetry = { key, count: count + 1, due: Date.now() + (count + 1) * 1000 }
    } else {
      delete row.previewRetry
      row.impactError = { key, message: timedOut ? '预览超时' : e instanceof Error ? e.message : '预览失败' }
    }
  } finally {
    window.clearTimeout(timeout)
    activePreview = undefined
    schedulePreview()
  }
}
watch(() => [previewEnabled.value, ...uploadRows.value.map(row => row.id + impactKey(row))], schedulePreview)
function retryPreview(row: UploadRow) {
  delete row.impactError
  delete row.previewRetry
  schedulePreview()
}

function resolutionRated(message: Message, status: 'solved' | 'unresolved') {
  if (status === 'unresolved') delete message.resolution_notice
  else if (message.resolution_notice) message.resolution_notice.feedback = status
  const activeRoom = rooms.value.find(item => item.id === room.value)
  if (activeRoom) activeRoom.needs_review = reviewUpdates.value.length > 0
}

async function upload() {
  const book = selected.value
  if (!admin.value || !uploadReady.value || pendingPreview.value || !book) return
  await act(async () => {
    const groups: UploadRow[][] = [[]]
    let groupBytes = 0
    // Leave room for the multipart fields under the reverse proxy's request limit.
    for (const row of uploadRows.value) {
      if (groupBytes + row.file.size > maxUploadBytes) {
        groups.push([])
        groupBytes = 0
      }
      groups[groups.length - 1].push(row)
      groupBytes += row.file.size
    }
    const failed: UploadRow[] = []
    let added = 0
    let reused = 0
    let requeued = 0
    const token = sessionStorage.getItem('kb-token')
    const current = () => !disposed && uploadOpen.value && selected.value?.id === book.id &&
      admin.value && token === sessionStorage.getItem('kb-token')
    for (const group of groups) {
      const form = new FormData()
      for (const row of group) form.append('files', row.file)
      if (buildModel.value) form.append('build_model', 'true')
      form.append('file_access', JSON.stringify(group.map(row => ({
        preview_revision: row.impact?.key === impactKey(row) ? row.impact.preview_revision : undefined,
        classification: row.visibility === 'restricted' ? 'restricted' : 'shared',
        department: row.visibility === 'department' ? row.department.trim() : null,
      }))))
      const sourceUrl = uploadSourceUrl.value.trim()
      if (sourceUrl) form.append('source_url', sourceUrl)
      try {
        const results = await uploadWithRetry(
          signal => api<UploadResult[]>('/kbs/' + book.id + '/documents/batch', { method: 'POST', body: form, signal }),
          current, attempt => { uploadRetry.value = attempt },
        )
        if (!current()) return
        if (results.length !== group.length) throw new Error('上传结果不完整，请核对文档列表')
        for (const [index, result] of results.entries()) {
          if ('error' in result) failed.push({ ...group[index], error: result.error })
          else if (result.requeued) requeued++
          else if (result.reused) reused++
          else added++
        }
      } catch (error) {
        if (!current()) return
        if (error instanceof ApiError && error.status === 401) throw error
        const message = error instanceof Error ? error.message : '上传失败'
        failed.push(...group.map(row => ({ ...row, error: message })))
      } finally {
        uploadRetry.value = 0
      }
    }
    uploadRows.value = failed.map(row => ({ ...row, impact: undefined, impactError: undefined, previewRetry: undefined }))
    if (!failed.length) uploadOpen.value = false
    if (added || reused || requeued) {
      const summary = [
        added && `新增 ${added} 份并提交索引`,
        reused && `复用已有文档 ${reused} 份`,
        requeued && `重新排队 ${requeued} 份`,
        buildModel.value && '建模进度见「决策与执行 → 空间建模」',
        failed.length && `${failed.length} 份上传失败，可重试`,
      ].filter(Boolean).join('，')
      ElMessage.success(summary)
      const documents = await loadFiles(book.id)
      if (selected.value?.id === book.id) files.value = documents
    }
  })
}

async function importExamples() {
  const book = selected.value
  if (!book) return
  await act(async () => {
    await ElMessageBox.confirm('按资料清单导入全员公共制度、8个部门的专属手册和管理员资料。重复导入会跳过同名文档；演示金额和时限须经公司审核后使用。', '导入办公示例资料', { confirmButtonText: '导入并索引', cancelButtonText: '取消' })
    const result = await api<{ added: number; skipped: number }>('/kbs/' + book.id + '/example-documents', { method: 'POST' })
    files.value = await loadFiles(book.id)
    ElMessage.success('新增 ' + result.added + ' 份，跳过已有 ' + result.skipped + ' 份')
  })
}

async function editAccess(document: DocumentRow) {
  try { departments.value = await api<string[]>('/departments') } catch (error) { showError(error); return }
  accessTarget.value = document
  accessVisibility.value = document.classification === 'restricted' ? 'restricted' : document.department ? 'department' : 'public'
  accessDepartment.value = document.department || ''
  accessOpen.value = true
}

async function saveAccess() {
  if (!selected.value || !accessTarget.value || (accessVisibility.value === 'department' && !accessDepartment.value.trim())) return
  await act(async () => {
    await api('/kbs/' + selected.value!.id + '/documents/' + accessTarget.value!.id + '/access', json('PATCH', {
      classification: accessVisibility.value === 'restricted' ? 'restricted' : 'shared',
      department: accessVisibility.value === 'department' ? accessDepartment.value.trim() : null,
    }))
    accessOpen.value = false
    files.value = await loadFiles(selected.value!.id)
    // Re-read history: an old answer may no longer be accessible.
    if (room.value) messages.value = await api<Message[]>('/conversations/' + room.value + '/messages')
    closeEvidence()
    ElMessage.success('文档访问范围已更新')
  })
}

async function fileAction(document: DocumentRow, remove: boolean) {
  const book = selected.value
  if (!book) return
  await act(async () => {
    if (remove) await ElMessageBox.confirm('该文档将从后续检索中移除。', '删除「' + document.filename + '」', { type: 'warning' })
    const path = '/kbs/' + book.id + '/documents/' + document.id
    try {
      await api(path + (remove ? '' : '/reindex'), { method: remove ? 'DELETE' : 'POST' })
      if (remove) {
        removedDocumentIds.value.add(document.id)
        if (evidence.value?.document_id === document.id) closeEvidence()
        for (const message of messages.value) {
          if (message.citations.some(citation => citation.document_id === document.id)) {
            message.citations = []
            message.citation_status = 'unavailable'
            message.content = '这条历史回答的原文已不可用，或当前账号无权访问。'
          }
        }
      }
    } finally {
      files.value = await loadFiles(book.id)
    }
  })
}

async function scrollToLatest() {
  await nextTick()
  if (feed.value) feed.value.scrollTop = feed.value.scrollHeight
}

async function openClosureRoom(kbId: string, id: string, ticketId: string) {
  const book = books.value.find(b => b.id === kbId)
  if (!book) return
  await openBook(book)
  await openRoom(id)
  await nextTick()
  if (room.value === id) document.getElementById('ticket-' + ticketId)?.scrollIntoView({ block: 'center' })
}

async function openRoom(id: string) {
  await act(async () => {
    openKnowledge()
    messages.value = await api<Message[]>('/conversations/' + id + '/messages')
    room.value = id
    tab.value = 'chat'
    await scrollToLatest()
  })
}

function newRoom() {
  openKnowledge()
  room.value = ''
  messages.value = []
  question.value = ''
  tab.value = 'chat'
}

function onComposerKeydown(event: KeyboardEvent) {
  if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  if (!event.repeat) void send()
}

async function send() {
  const draft = question.value
  const text = draft.trim()
  const book = selected.value
  if (!text || !book || book.deleting || sending.value || busy.value) return
  const controller = new AbortController()
  streamController = controller
  const viewer = auth.user
  const current = () => !disposed && auth.user === viewer && selected.value?.id === book.id
  sending.value = true
  const searchDocuments = !!lookup.value
  lookup.value = undefined
  let started = false
  try {
    if (!searchDocuments && text.length <= 120) {
      const match = await api<Lookup>('/ontology/resolve', {
        ...json('POST', { kb_id: book.id, text }), signal: controller.signal,
      })
      if (!current() || controller.signal.aborted || question.value !== draft) return
      if ((match.links.length || match.warning) && tab.value === 'chat') {
        lookup.value = match
        return
      }
    }
    started = true
    question.value = ''
    if (!room.value) {
      const created = await api<Conversation>('/conversations', { ...json('POST', { kb_id: book.id }), signal: controller.signal })
      if (!current() || controller.signal.aborted) return
      room.value = created.id
      rooms.value.unshift(created)
    }
    const pending: Message = { id: --localMessageId, role: 'assistant', content: '', status: 'streaming', citations: [] }
    messages.value.push({ id: --localMessageId, role: 'user', content: text, status: 'done', citations: [] }, pending)
    const slot = messages.value.length - 1
    await scrollToLatest()
    await streamAnswer(room.value, text, controller.signal, progress => {
      if (current() && !controller.signal.aborted) messages.value[slot] = { ...pending, progress }
    }, answer => {
      if (current() && !controller.signal.aborted) messages.value[slot] = { ...pending, ...answer, status: 'done' }
    })
  } catch (error) {
    if (!current()) return
    if (!controller.signal.aborted && !question.value) question.value = draft
    const last = messages.value.at(-1)
    if (started && last?.status === 'streaming') {
      last.status = 'failed'
      last.content = ''
    }
    if (!controller.signal.aborted) showError(error)
  } finally {
    try {
      if (started && current()) {
        const latest = await loadRooms(book.id)
        if (current()) rooms.value = latest
      }
    } catch (error) { showError(error) }
    sending.value = false
    streamController = undefined
    await scrollToLatest()
  }
}

const transferView = 'kb-department-view'
function rememberDepartmentView() {
  if (!auth.user) return
  sessionStorage.setItem(transferView, JSON.stringify({
    user: auth.user.id, book: selected.value?.id, room: room.value, tab: tab.value, draft: question.value,
    inBook: !adminOpen.value && !environmentOpen.value && !environmentInboxOpen.value,
  }))
  booting.value = true
  streamController?.abort()
  closeEvidence()
}

// A room opened in another tab can still have a server-side turn in progress.
// Leave drafts, feedback and other messages alone when that turn finishes.
useLiveRefresh(async () => {
  const conversation = room.value
  const viewer = auth.user
  const list = messages.value
  if (!conversation || !viewer || busy.value || sending.value || tab.value !== 'chat' ||
      adminOpen.value || environmentOpen.value || environmentInboxOpen.value) return
  const slot = list.findIndex(item => item.id > 0 && item.role === 'assistant' && item.status === 'streaming')
  if (slot < 0) return
  const pending = list[slot]
  const latest = await api<Message[]>('/conversations/' + conversation + '/messages')
  if (viewer !== auth.user || conversation !== room.value || list !== messages.value ||
      list[slot] !== pending || sending.value) return
  const result = latest.find(item => item.id === pending.id && item.role === 'assistant')
  if (result && result.status !== 'streaming') list[slot] = result
}, 5000)
useLiveRefresh(async () => {
  const conversation = room.value
  const viewer = auth.user
  const active = () => room.value === conversation && auth.user === viewer && !sending.value
  if (!conversation || !viewer?.gaps_enabled || sending.value || tab.value !== 'chat' ||
      adminOpen.value || environmentOpen.value || environmentInboxOpen.value) return
  let updates: Record<string, Message['resolution_notice']>
  try {
    updates = await api('/conversations/' + conversation + '/gap-resolutions')
  } catch (error) {
    if (!(error instanceof ApiError) || ![401, 403, 404].includes(error.status)) throw error
    updates = {}
  }
  if (active()) {
    for (const message of messages.value) message.resolution_notice = updates[message.id]
  }
}, 30000)
useLiveRefresh(async () => {
  const book = selected.value
  const viewer = auth.user
  if (!viewer?.gaps_enabled || !book || sending.value || busy.value) return
  const latest = await loadRooms(book.id)
  if (selected.value === book && auth.user === viewer && !sending.value && !busy.value) rooms.value = latest
}, 30000)
useLiveRefresh(refreshEnvironmentUnread, 5000)
useLiveRefresh(async () => {
  const id = selected.value?.id
  const previous = files.value
  if (!id || busy.value || tab.value !== 'docs' || adminOpen.value || environmentOpen.value || environmentInboxOpen.value) return
  const latest = await loadFiles(id)
  if (!busy.value && selected.value?.id === id && previous === files.value) files.value = latest
}, 6000)
onMounted(async () => {
  window.addEventListener('popstate', syncAddress)
  window.addEventListener(departmentChangeEvent, rememberDepartmentView)
  try {
    await auth.restore()
    syncAddress()
    if (auth.user) {
      const stored = sessionStorage.getItem(transferView)
      sessionStorage.removeItem(transferView)
      const view = stored ? JSON.parse(stored) : null
      const restoreView = view?.user === auth.user.id && view.inBook
      await refreshBooks(restoreView ? view.book : undefined)
      if (restoreView && selected.value?.id === view.book) {
        if (rooms.value.some(item => item.id === view.room)) await openRoom(view.room)
        if (room.value === view.room && typeof view.draft === 'string') question.value = view.draft
        tab.value = ['chat', 'docs', 'objects'].includes(view.tab) ? view.tab : 'objects'
      }
      void refreshEnvironmentUnread()
    }
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) logout()
    else showError(error)
  } finally {
    booting.value = false
  }

  refreshTimer = window.setInterval(async () => {
    const id = selected.value?.id
    const pendingFiles = files.value
    if (!id || busy.value || !pendingFiles.some(file => ['queued', 'indexing', 'deleting'].includes(file.status))) return
    try {
      const result = await loadFiles(id)
      if (!busy.value && selected.value?.id === id && files.value === pendingFiles) files.value = result
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) logout()
    }
  }, 1700)
})

onUnmounted(() => {
  disposed = true
  window.clearTimeout(previewTimer)
  activePreview?.controller.abort()
  window.removeEventListener('popstate', syncAddress)
  window.removeEventListener(departmentChangeEvent, rememberDepartmentView)
  window.clearInterval(refreshTimer)

  streamController?.abort()
  closeEvidence()
})
</script>

<template>
  <main v-if="booting" class="loading-screen" aria-live="polite">正在加载工作台…</main>
  <main v-else-if="!auth.user" class="login-layout">
    <section class="login-intro">
      <div class="wordmark"><span class="brand-icon">◇</span> 企业业务本体</div>
      <div>
        <p class="eyebrow">企业业务本体平台</p>
        <h1>从业务对象出发，<br>看清关系与责任。</h1>
        <p class="intro-copy">查询事项由谁审批、需要哪些材料，追溯制度依据，跟进异常处理。</p>
      </div>
    </section>
    <section class="login-main">
      <div class="login-card">
        <form class="login-form" @submit.prevent="signIn">
          <p class="eyebrow">账号登录</p>
          <h2>{{ adminLogin ? '登录管理工作台' : '登录业务空间' }}</h2>
          <label for="username">用户名</label>
          <el-input id="username" v-model="username" name="username" autocomplete="username" maxlength="80" placeholder="输入用户名" size="large" required />
          <label for="password">密码</label>
          <el-input id="password" ref="loginPasswordInput" v-model="password" name="password" type="password" autocomplete="current-password"
            placeholder="输入密码" size="large" required show-password />
          <el-button type="primary" native-type="submit" size="large" :loading="busy">登录</el-button>
        </form>
        <section class="login-roles" aria-labelledby="login-roles-title">
          <h3 id="login-roles-title">按角色选择账号</h3>
          <div class="login-role-buttons">
            <el-button v-for="entry in loginRoles" :key="entry.id" type="primary" native-type="button"
              :plain="selectedLoginRole !== entry.id" :aria-expanded="selectedLoginRole === entry.id"
              aria-controls="login-role-accounts" :disabled="busy"
              @click="selectedLoginRole = selectedLoginRole === entry.id ? undefined : entry.id">{{ entry.label }}</el-button>
          </div>
          <div v-show="activeLoginRole" id="login-role-accounts" class="login-role-accounts">
            <p>{{ activeLoginRole?.id === 'admin' ? '超级管理员可管理所有部门。' : activeLoginRole?.id === 'department_manager' ? '仅预填示例用户名，需已创建并获任命。' : activeLoginRole?.id === 'department_admin' ? '选择负责补充知识的部门账号。' : '选择部门演示账号。' }}</p>
            <div class="login-role-buttons">
              <el-button v-for="account in activeLoginRole?.accounts" :key="account.username" native-type="button"
                :disabled="busy" @click="fillLoginUsername(account.username)">{{ account.label }}</el-button>
            </div>
          </div>
        </section>
      </div>
    </section>
  </main>

  <main v-else class="workspace">
    <aside class="sidebar">
      <div class="wordmark"><span class="brand-icon" aria-hidden="true"><Collection /></span> 企业业务本体</div>
      <div class="sidebar-body">
        <nav class="sidebar-tools" aria-label="工作区导航">
          <OrganizationDesk :key="auth.user.id" :user="auth.user" :books="books" @auth-expired="logout"
            @space="id => act(() => refreshBooks(id))" @decisions="openDecisions()" @tickets="departmentPage='review';openAdmin()" />
          <ClosureDesk :key="auth.user.id" :admin="admin" :user-id="auth.user.id" :books="books" :departments="departments" @room="openClosureRoom" />
          <button v-if="admin || manager || departmentAdmin" type="button" class="nav-item admin-nav" @click="openDecisions()">
            <Tickets aria-hidden="true" /> {{ admin || manager ? '决策与执行' : '本部门执行任务' }}
          </button>
          <el-dialog v-if="admin || manager || departmentAdmin" v-model="decisionsOpen" @closed="objectView?.refresh()" append-to-body destroy-on-close
            :title="admin || manager ? '决策与执行' : '本部门执行任务'" width="min(900px, 95vw)" top="7vh">
            <DecisionDesk v-if="decisionsOpen" :key="auth.user.id" :admin="admin" :manager="manager" :books="books" :initial="selected?.id" :rule-id="decisionRule" :task-id="decisionTask" :initial-actual="decisionAmount" />
          </el-dialog>
          <button v-if="adminRequested" type="button" class="nav-item" :disabled="busy || sending" @click="returnToKnowledge">
            <ArrowLeft aria-hidden="true" /> 返回业务对象
          </button>
          <button v-if="admin" type="button" class="nav-item admin-nav" :class="{ active: adminOpen && !environmentInboxOpen }"
            :aria-current="adminOpen && !environmentInboxOpen ? 'page' : undefined" :disabled="busy || sending" @click="openAdmin()">
            <Grid aria-hidden="true" /> 管理工作台
          </button>
          <button v-if="admin" type="button" class="nav-item admin-nav" :class="{ active: environmentOpen && !environmentInboxOpen }"
            :aria-current="environmentOpen && !environmentInboxOpen ? 'page' : undefined" :disabled="busy || sending" @click="openEnvironment">
            <Monitor aria-hidden="true" /> 环境监测
          </button>
          <button type="button" class="nav-item admin-nav" :class="{ active: environmentInboxOpen }"
            :aria-current="environmentInboxOpen ? 'page' : undefined" :disabled="busy || sending"
            @click="showAllEnvironmentNotifications">
            <Bell aria-hidden="true" /> 环境通知 <span v-if="environmentUnread" class="nav-count" :aria-label="environmentUnread + ' 条未读'">{{ environmentUnread }}</span>
          </button>
          <button v-if="departmentAdmin" type="button" class="nav-item admin-nav"
            :class="{ active: adminOpen && !environmentInboxOpen && departmentPage === 'review' }"
            :aria-current="adminOpen && !environmentInboxOpen && departmentPage === 'review' ? 'page' : undefined" :disabled="busy || sending"
            @click="departmentPage = 'review'; openAdmin()"><Tickets aria-hidden="true" /> 本部门人工工单</button>
          <button v-if="departmentAdmin && auth.user.gaps_enabled" type="button" class="nav-item admin-nav"
            :class="{ active: adminOpen && !environmentInboxOpen && departmentPage === 'gaps' }"
            :aria-current="adminOpen && !environmentInboxOpen && departmentPage === 'gaps' ? 'page' : undefined" :disabled="busy || sending"
            @click="departmentPage = 'gaps'; openAdmin()"><Document aria-hidden="true" /> 本部门知识缺口</button>
        </nav>
        <div class="side-label">
          <span>业务空间</span>
          <el-button v-if="admin" text size="small" :disabled="busy || sending" @click="editBook()">＋ 新建</el-button>
        </div>
        <nav class="sidebar-list" aria-label="知识库列表">
          <button v-for="book in books" :key="book.id" type="button" class="nav-item"
            :class="{ active: !adminOpen && !environmentOpen && !environmentInboxOpen && selected?.id === book.id }" :aria-current="!adminOpen && !environmentOpen && !environmentInboxOpen && selected?.id === book.id ? 'true' : undefined"
            :title="book.name + (book.deleting ? '（待清理）' : '')" :disabled="busy || sending" @click="act(() => openBook(book))">
            <FolderOpened aria-hidden="true" /><span class="nav-title">{{ book.name }}{{ book.deleting ? '（待清理）' : '' }}</span>
          </button>
          <p v-if="!books.length" class="side-empty">暂无业务空间</p>
        </nav>
        <template v-if="selected && !selected.deleting && tab === 'chat' && !adminOpen && !environmentOpen && !environmentInboxOpen">
          <div class="side-label">
            <span>会话历史</span>
            <el-button text size="small" :disabled="busy || sending" @click="newRoom">＋ 新会话</el-button>
          </div>
          <nav class="sidebar-list" aria-label="会话列表">
            <button v-for="item in rooms" :key="item.id" class="nav-item"
              :class="{ active: !adminOpen && !environmentOpen && !environmentInboxOpen && room === item.id }" :aria-current="!adminOpen && !environmentOpen && !environmentInboxOpen && room === item.id ? 'true' : undefined"
              :title="item.title" :disabled="busy || sending" @click="openRoom(item.id)">
              <ChatLineSquare aria-hidden="true" /><span class="nav-title">{{ item.title }}</span><small v-if="item.needs_review">待复查</small>
            </button>
            <p v-if="!rooms.length" class="side-empty">开始提问后会显示在这里</p>
          </nav>
        </template>
      </div>
      <footer class="account">
        <div class="avatar" aria-hidden="true">{{ auth.user.username[0]?.toUpperCase() }}</div>
        <div><strong>{{ auth.user.username }}</strong><small>{{ roleNames[auth.user.role] }}{{ auth.user.department ? ' · ' + auth.user.department : '' }}</small></div>
        <el-button text size="small" :disabled="busy || sending" @click="editPassword">改密码</el-button>
        <el-button text size="small" :disabled="busy || sending" @click="logout">退出</el-button>
      </footer>
    </aside>

    <EnvironmentInbox v-if="environmentInboxOpen" :key="environmentAlarmId" :alarm-id="environmentAlarmId" :department-admin="departmentAdmin || manager"
      @auth-expired="logout" @read="refreshEnvironmentUnread" @show-all="showAllEnvironmentNotifications" />
    <EnvironmentMonitor v-else-if="admin && environmentOpen" :books="books" @auth-expired="logout" />
    <AdminPanel v-else-if="admin && adminOpen" :key="String(createEmployeeOnOpen)" :self-id="auth.user.id" :gaps-enabled="!!auth.user.gaps_enabled"
      :feedback-enabled="!!auth.user.feedback_enabled" :create-employee-on-open="createEmployeeOnOpen" @auth-expired="logout" />
    <section v-else-if="departmentAdmin && adminOpen" class="main-pane admin-pane" :aria-label="departmentPageTitle">
      <header class="topbar"><div><p class="eyebrow">{{ auth.user.department }}</p><h1>{{ departmentPageTitle }}</h1></div></header>
      <ReviewTickets :key="auth.user.id" :user-id="auth.user.id" v-if="departmentPage === 'review'" :global-admin="false" @auth-expired="logout" />
      <GapAdmin v-else :global-admin="false" @auth-expired="logout" />
    </section>
    <section v-else-if="selected" class="main-pane">
      <header class="topbar">
        <div>
          <p class="eyebrow">业务空间</p>
          <h1>{{ selected.name }}</h1>
          <p v-if="selected.description" class="book-description">{{ selected.description }}</p>
        </div>
        <div v-if="admin" class="book-actions">
          <el-button v-if="selected.deleting" type="danger" plain :disabled="busy || sending" @click="removeBook(selected)">重试清理</el-button>
          <template v-else>
            <el-button :disabled="busy || sending" @click="editBook(selected)">编辑</el-button>
            <el-button :disabled="busy || sending" @click="openAdmin(true)">新增员工</el-button>
          </template>
        </div>
      </header>
      <p v-if="selected.deleting" class="empty-pane">知识库已停止检索，等待清理。</p>
      <template v-else>
        <div class="pane-tabs space-tabs" aria-label="工作区">
          <button type="button" :class="{ current: tab === 'objects' }" :aria-pressed="tab === 'objects'" @click="tab = 'objects'">业务对象</button>
          <button v-if="admin" type="button" :class="{ current: tab === 'model' }" :aria-pressed="tab === 'model'" @click="tab = 'model'">本体模型</button>
          <button type="button" :class="{ current: tab === 'chat' }" :aria-pressed="tab === 'chat'" @click="tab = 'chat'; scrollToLatest()">知识问答</button>
          <button type="button" :class="{ current: tab === 'docs' }" :aria-pressed="tab === 'docs'" @click="tab = 'docs'">文档列表 <span>{{ files.length }}</span></button>
        </div>

        <OntologyWorkspace ref="objectView" v-if="tab === 'objects'" :key="selected.id" :space="selected" :admin="admin"
          @source="item => openEvidence(null, item)" @decision="openDecisions" @documents="tab = 'docs'"
          @ask="text => { tab = 'chat'; if (!question && !sending) question = text; scrollToLatest() }" @auth-expired="logout" />
        <OntologyAdmin v-if="admin && tab === 'model'" :key="selected.id" :space="selected" @auth-expired="logout" />
        <section v-show="tab === 'chat'" class="chat-pane" aria-label="知识问答">
          <el-button v-if="reviewUpdates.length" @click="jumpToUpdate">查看待复查的制度答复（{{ reviewUpdates.length }}）</el-button>
          <div ref="feed" class="feed">
            <div v-if="!messages.length" class="chat-empty">
              <span class="empty-icon" aria-hidden="true">✦</span>
              <h2>查询业务关系或核对限值</h2>
              <div class="question-examples">
                <el-button text @click="question = '设备采购单所在流程由谁审批？'">查流程审批方</el-button>
                <el-button text @click="question = '差旅住宿费650元超标吗？'">核对差旅住宿费</el-button>
              </div>
              <p>先查询「{{ selected.name }}」中的业务关系，未匹配时检索文档并核验引用。</p>
              <p>{{ admin ? '当前可检索全部文档。' : auth.user.department ? '检索范围：全员公共 + ' + auth.user.department + '专属文档。' : '当前仅可检索全员公共文档，请联系管理员分配部门。' }}</p>
              <div v-if="availableExamples.length" class="question-examples">
                <el-button v-for="example in availableExamples" :key="example.label" text
                  @click="question = example.question">{{ example.label }}</el-button>
              </div>
            </div>
            <article v-for="message in messages" :key="message.id" class="message" :class="message.role"
              :id="message.disposition?.ticket ? 'ticket-' + message.disposition.ticket.id : undefined">
              <div class="message-by">{{ message.role === 'user' ? '你' : '知识库助手' }}</div>
              <div v-if="message.confidence && !handledByTicket(message)" class="answer-confidence">
                <el-tag :type="message.confidence.level === 'high' ? 'success' : message.confidence.level === 'medium' ? 'warning' : 'danger'"
                  effect="plain">{{ confidenceLabels[message.confidence.level] }} · {{ message.confidence.score }} 分</el-tag>
                <el-tag v-if="message.cache?.hit" effect="plain">缓存复用</el-tag>
                <details><summary>评分原因</summary>
                  <ul><li v-for="reason in message.confidence.reasons" :key="reason">{{ reason }}</li></ul>
                </details>
              </div>
              <p v-if="message.citation_status === 'handoff_answered' && message.citations.length && message.disposition?.ticket?.return_note"
                class="admin-help">以下是退回前的答复及其引用。最新进度和答复见下方工单。</p>
              <div v-if="!handledByTicket(message)" class="message-text">
                <template v-if="message.citations.length">
                  <template v-for="(part, index) in answerParts(message)" :key="index">
                    <button v-if="part.citation" type="button" class="inline-citation"
                      :aria-label="'核验引用 ' + part.citation.number"
                      @click="openEvidence(message, part.citation)">{{ part.text }}</button><span v-else>{{ part.text }}</span>
                  </template>
                </template>
                <template v-else>{{ message.content || (message.disposition?.ticket ? '已登记部门工单，等待处理。' : message.status === 'failed' ? '回答已中断，可重新提问。' : (message.progress || '正在检索或生成…')) }}</template>
              </div>
              <section v-if="message.resolution_notice" :id="'resolution-' + message.id" class="gap-resolution" aria-label="制度更新答复">
                <strong>{{ message.resolution_notice.answer_changed
                  ? (message.resolution_notice.feedback === 'solved' ? '已确认新版答复' : '制度更新后答案有变，请复查')
                  : '这个问题已有制度依据' }}</strong>
                <div class="message-text">
                  <template v-for="(part, index) in answerParts(message.resolution_notice)" :key="index">
                    <button v-if="part.citation" type="button" class="inline-citation"
                      @click="openEvidence(null, part.citation)">{{ part.text }}</button><span v-else>{{ part.text }}</span>
                  </template>
                </div>
                <button v-for="ref in message.resolution_notice.citations" :key="ref.number" type="button"
                  class="citation citation-link" @click="openEvidence(null, ref)">[{{ ref.number }}] {{ ref.filename }} · {{ ref.location }}</button>
                <ResolutionFeedback v-if="room" :key="message.id + ':' + message.resolution_notice.edition"
                  :room="room" :message-id="message.id" :notice="message.resolution_notice" @submitted="resolutionRated(message, $event)" />
              </section>
              <ReviewTicketCard v-if="room && message.id > 0 && message.role === 'assistant' && (message.status === 'done' || message.disposition?.ticket)
                && message.citation_status !== 'conversational'" :key="'ticket:' + room + ':' + message.id"
                :conversation-id="room" :message-id="message.id" :ticket="message.disposition?.ticket"
                :can-choose="auth.user.role === 'user' && (!auth.user.department || auth.user.department === '未登记') && selected.visibility === 'public'"
                :evidence-text="message.citations.length ? message.content : undefined" :score="message.confidence"
                @change="updateTicket(message, $event)" @auth-expired="logout" />
              <p v-if="message.citation_status === 'legacy_recovered'" class="admin-help">历史引用已重新定位，以下为可核验原文。</p>
              <button v-for="citation in message.citations" :key="citation.number" type="button"
                class="citation citation-link" @click="openEvidence(message, citation)">
                <span>[{{ citation.number }}] {{ citation.filename }} · {{ citation.location }}</span>
                <strong>核验原文 ↗</strong>
              </button>
              <AnswerFeedback v-if="auth.user.feedback_enabled && message.role === 'assistant' && message.status === 'done'"
                :key="room + ':' + message.id" :conversation="room" :message-id="message.id"
                :reaction="message.reaction || 'none'" :unavailable="message.citation_status === 'unavailable'"
                :original-answer="message.content" :original-sources="message.citations" />
              <button v-else-if="auth.user.gaps_enabled && message.role === 'assistant' && message.status === 'done'
                && (message.citation_status !== 'unavailable' || message.downvoted)"
                type="button" class="feedback-button" :aria-pressed="!!message.downvoted"
                :disabled="feedbackPending.has(message.id)" @click="toggleFeedback(message)">
                {{ message.downvoted ? '取消点踩' : '点踩' }}
              </button>
            </article>
          </div>
          <el-dialog v-model="questionHistoryOpen" title="我的历史问题" class="question-history-dialog"
            width="min(640px, 94vw)" align-center>
            <form class="history-search" @submit.prevent="loadQuestionHistory">
              <label for="history-query">筛选当前知识库的历史问题</label>
              <el-input id="history-query" v-model="historySearch" maxlength="100" placeholder="输入关键词" />
              <el-button type="primary" native-type="submit" :loading="historyLoading">搜索</el-button>
            </form>
            <p v-if="historyError" role="alert">{{ historyError }}</p>
            <p v-else-if="!historySearched" role="status">正在查询历史问题…</p>
            <el-empty v-else-if="!pastQuestions.length" description="没有符合条件的历史问题" :image-size="56" />
            <ul v-else class="past-questions">
              <li v-for="item in pastQuestions" :key="item.content">
                <span class="past-question-text">{{ item.content }}</span>
                <el-button link type="primary" native-type="button"
                  @click="question = item.content; questionHistoryOpen = false">填入输入框</el-button>
              </li>
            </ul>
          </el-dialog>
          <section v-if="lookup" class="lookup" aria-label="本体查询结果" aria-live="polite">
            <strong v-if="lookup.warning">{{ lookup.warning }}</strong>
            <strong v-else-if="lookup.links[0]?.comparison">限值核对 · {{ lookup.links[0].subject }}</strong>
            <strong v-else>本体查询 · {{ lookup.links[0].subject }} · {{ lookup.links[0].predicate }}</strong>
            <p v-if="lookup.multiple">查到多个结果，请逐条核对适用条件。</p>
            <div v-for="edge in lookup.links" :key="edge.id" class="lookup-row">
              <template v-if="edge.comparison">
                <b>{{ edge.predicate }} {{ edge.target }} · 实际 {{ edge.comparison.actual }}{{ edge.comparison.unit }}</b>
                <strong :class="{ excess: edge.comparison.breach }">{{ edge.comparison.outcome }}<template v-if="edge.comparison.breach"> {{ edge.comparison.difference }}{{ edge.comparison.unit }}</template></strong>
                <span>异常由{{ edge.comparison.department }}处理。本次仅核对限值，报销或审批结果需另行确认。</span>
                <el-button v-if="admin && edge.rule_id && edge.comparison.breach" size="small" native-type="button"
                  @click="openDecisions(edge.rule_id, '', edge.comparison.actual)">核对并预览派发</el-button>
              </template>
              <b v-else>{{ edge.target }}</b>
              <button v-if="edge.citation" type="button" class="inline-citation" @click="openEvidence(null, edge.citation)">
                文档候选 · {{ edge.citation.filename }} · {{ edge.citation.location }} ↗
              </button>
              <div v-else-if="edge.proof">{{edge.automatic?'自动追溯 · '+edge.proof.length+' 步关联，需核对适用范围':'模型推理'}}
                <div v-for="(step, i) in edge.proof" :key="i">
                  <span>{{ i+1 }}. {{ step.subject }} → {{ step.predicate }} → {{ step.target }}</span>
                  <button v-if="step.citation" class="inline-citation" type="button" @click="openEvidence(null, step.citation)">
                    {{ step.citation.filename }} · {{ step.citation.location }} ↗
                  </button>
                </div>
              </div>
              <span v-else>{{ edge.object_type ? '空间模型 · '+edge.object_type : '人工发布' }}</span>
            </div>
            <small>实时查询不写入会话。再次发送可继续检索制度原文。</small>
          </section>
          <form class="composer" @submit.prevent="send">
            <el-input v-model="question" type="textarea" :rows="2" maxlength="2000"
              resize="none" aria-label="输入问题" placeholder="输入业务问题，如「采购申请由谁审批？」"
              @keydown="onComposerKeydown" />
            <div class="composer-bottom">
              <small>Enter 发送，Shift+Enter 换行。在新会话可用「接着上次」继续追问。</small>
              <el-button link type="primary" native-type="button" :disabled="busy || sending"
                @click="historySearch = ''; questionHistoryOpen = true">历史问题</el-button>
              <el-button v-if="sending" native-type="button" @click="streamController?.abort()">停止生成</el-button>
              <el-button v-else type="primary" native-type="submit" :disabled="busy || !question.trim()">{{ lookup ? '继续检索文档' : '发送 ↗' }}</el-button>
            </div>
          </form>
        </section>

        <section v-show="tab === 'docs'" class="documents-pane" aria-label="文档列表">
          <div class="documents-top">
            <div><h2>文档</h2><p>资料索引完成后，系统提取有原文依据的关系候选。支持 PDF、DOCX、Markdown、TXT、XLSX，每份最多 10 MB。</p></div>
            <div>
              <el-button v-if="admin" :disabled="busy || sending" @click="importExamples">导入办公示例</el-button>
              <el-button v-if="departmentAdmin && auth.user?.gaps_enabled" :disabled="busy || sending" @click="openUpload">预览制度影响</el-button>
              <el-button v-if="admin" type="primary" :disabled="busy || sending" @click="openUpload">＋ 批量上传</el-button>
            </div>
          </div>
          <p class="admin-help">{{ admin ? '公共文档供全员使用；部门资料仅对应部门和管理员可见。' : '仅展示你有权访问的文档，问答和原文入口使用相同权限。' }}</p>
          <DocumentSearch :key="selected.id" :kb-id="selected.id" :files="files" :active="tab === 'docs'"
            :removed-document-ids="removedDocumentIds" @open-source="citation => openEvidence(null, citation)" @auth-expired="logout" />
          <div class="document-filters">
            <el-input v-model="documentFilter" placeholder="筛选文档名" aria-label="筛选文档名" clearable />
            <el-select v-model="scopeFilter" aria-label="筛选访问范围">
              <el-option label="全部范围" value="all" /><el-option label="全员公共" value="public" />
              <el-option label="部门专属" value="department" /><el-option v-if="admin" label="仅管理员" value="restricted" />
            </el-select>
            <span>{{ visibleFiles.length }} / {{ files.length }} 份</span>
          </div>
          <el-table :data="visibleFiles" empty-text="暂无匹配的可访问文档">
            <el-table-column prop="filename" label="文档名（点击查看）" min-width="180" show-overflow-tooltip>
              <template #default="{ row }">
                <button type="button" class="document-name-link" :disabled="row.status === 'deleting'"
                  :title="'查看正文 · ' + row.filename" @click="previewId = row.id">{{ row.filename }}</button>
              </template>
            </el-table-column>
            <el-table-column label="索引状态" min-width="140">
              <template #default="{ row }">
                <el-tag :type="row.status === 'ready' ? 'success' : row.status === 'failed' ? 'danger' : 'info'" effect="plain">
                  {{ statusNames[row.status] ?? row.status }}
                </el-tag>
                <div v-if="row.error" class="file-error">{{ row.error }}</div>
              </template>
            </el-table-column>
            <el-table-column label="访问范围" min-width="160">
              <template #default="{ row }">{{ accessLabel(row) }}</template>
            </el-table-column>
            <el-table-column prop="chunk_count" label="片段数" width="80" />
            <el-table-column v-if="admin" label="操作" width="225">
              <template #default="{ row }">
                <el-button link type="primary" :disabled="busy || sending || row.status !== 'ready'" @click="editAccess(row)">访问范围</el-button>
                <el-button link type="primary" :disabled="busy || sending || ['indexing', 'deleting'].includes(row.status)" @click="fileAction(row, false)">重建索引</el-button>
                <el-button link type="danger" :disabled="busy || sending || row.status === 'indexing'" @click="fileAction(row, true)">删除</el-button>
              </template>
            </el-table-column>
          </el-table>
          <DocumentPreview v-if="previewFile" :key="selected.id + ':' + previewFile.id + ':' + previewFile.version"
            :kb-id="selected.id" :file="previewFile" @close="previewId = ''" @auth-expired="logout" />
        </section>
      </template>
    </section>

    <section v-else class="main-pane empty-pane">
      <span class="empty-icon" aria-hidden="true">▤</span>
      <h2>还没有可用的业务空间</h2>
      <p>{{ admin ? '创建空间后可以直接建立业务关系，或从制度资料提取候选。' : '请联系管理员创建知识库并上传文档。' }}</p>
      <el-button v-if="admin" type="primary" @click="editBook()">新建业务空间</el-button>
    </section>

    <el-dialog v-model="evidenceOpen" title="引用核验" width="min(680px, 94vw)" @close="closeEvidence" @opened="scrollToCitation">
      <section v-if="evidence" ref="evidencePanel" class="evidence-panel">
        <header class="evidence-header">
          <strong>{{ evidence.filename }}</strong>
          <span>引用 [{{ evidence.number }}] · {{ evidence.location }} · 版本 {{ evidence.version }} · {{ accessLabel(evidence) }}</span>
        </header>
        <p v-if="evidenceLoading" role="status">正在读取原始文档…</p>
        <p v-else-if="evidenceError" role="status" class="evidence-notice">{{ evidenceError }}</p>
        <template v-else-if="evidenceContext">
          <p class="evidence-verified">已在原文中找到引用片段</p>
          <section v-if="evidenceContext.ontology" class="evidence-neighbor" aria-label="本体关联">
            <h3>保管条款候选 · {{ evidenceContext.ontology.subject }}</h3>
            <p>保留 {{ evidenceContext.ontology.days }} 天，由{{ evidenceContext.ontology.custodian }}归档。</p>
            <p>条款 → {{ evidenceContext.ontology.steps.join(' → ') }} · 请结合下方原文核实适用条件。</p>
          </section>
          <a v-if="evidence.source_url.startsWith('https://')" :href="evidence.source_url"
            target="_blank" rel="noopener noreferrer">打开外部来源 ↗</a>
          <section v-if="evidenceContext.previous" class="evidence-neighbor">
            <h3>前文 · {{ evidenceContext.previous.location }}</h3>
            <p>{{ evidenceContext.previous.text }}</p>
          </section>
          <section class="evidence-source">
            <h3>原文 · {{ evidence.location }}</h3>
            <table v-if="evidenceContext.locator.kind === 'cells'" class="evidence-cells">
              <thead><tr><th scope="col">单元格</th><th scope="col">原文</th></tr></thead>
              <tbody>
                <tr v-for="cell in evidenceContext.cells" :key="cell.address"
                  :class="{ 'highlight-cell': cell.highlight }" :data-citation-target="cell.highlight ? '' : undefined">
                  <th scope="row">{{ cell.address }}</th><td>{{ cell.text }}</td>
                </tr>
              </tbody>
            </table>
            <p v-else class="evidence-text"><span>{{ (evidenceContext.clipped_before ? '…' : '') + evidenceContext.before }}</span><mark data-citation-target>{{ evidenceContext.match }}</mark><span>{{ evidenceContext.after + (evidenceContext.clipped_after ? '…' : '') }}</span></p>
          </section>
          <section v-if="evidenceContext.following" class="evidence-neighbor">
            <h3>后文 · {{ evidenceContext.following.location }}</h3>
            <p>{{ evidenceContext.following.text }}</p>
          </section>
        </template>
      </section>
    </el-dialog>

    <el-dialog v-model="uploadOpen" :title="admin ? '批量上传文档' : '预览制度影响'" width="min(720px, 94vw)" :close-on-click-modal="!busy" :show-close="!busy" :close-on-press-escape="!busy">
      <form class="editor" @submit.prevent="upload()">
        <input ref="fileInput" type="file" multiple accept=".pdf,.docx,.md,.markdown,.txt,.xlsx" hidden @change="addUploadFiles">
        <div class="upload-toolbar">
          <el-button native-type="button" :disabled="busy || uploadRows.length >= maxUploadFiles" @click="fileInput?.click()">
            {{ uploadRows.length ? '继续添加文件' : '选择文件' }}
          </el-button>
          <p class="admin-help">已选 {{ uploadRows.length }} / {{ maxUploadFiles }} 份，每份最多 10 MB。扫描 PDF 的无文字页会先进行 OCR。</p>
        </div>
        <ul v-if="uploadRows.length" class="upload-file-list">
          <li v-for="(row, index) in uploadRows" :key="row.id" class="upload-file">
            <div class="upload-file-heading">
              <strong>{{ row.file.name }}</strong>
              <el-button link type="danger" native-type="button" :disabled="busy" :aria-label="'移除 ' + row.file.name"
                @click="uploadRows.splice(index, 1)">移除</el-button>
            </div>
            <div class="upload-file-access">
              <select v-model="row.visibility" class="admin-select" :aria-label="row.file.name + ' 的访问范围'" :disabled="busy">
                <option value="department">部门专属</option>
                <option value="public">全员公共</option>
                <option v-if="admin" value="restricted">仅管理员</option>
              </select>
              <el-select v-if="row.visibility === 'department'" v-model="row.department" filterable allow-create default-first-option
                :aria-label="row.file.name + ' 的所属部门'" placeholder="选择或输入部门" :disabled="busy || !admin">
                <el-option v-for="department in departments" :key="department" :label="department" :value="department" />
              </el-select>
            </div>
            <p v-if="row.visibility === 'department' && [...row.department.trim()].length > 80" class="file-error">部门名称最多 80 字</p>
            <div v-if="row.impact && row.impact.key === impactKey(row)" role="status">
              <p v-if="row.impact.reused">将复用已有文档，本次上传不会新增复验。</p>
              <template v-else>
                <p>{{ admin ? '预计' : '本部门预计' }}影响 {{ row.impact.gaps }} 个缺口，{{ row.impact.answers }} 条历史答复可能需要更新。</p>
                <ul v-if="row.impact.items.length"><li v-for="item in row.impact.items" :key="item.id">
                  {{ item.topic }} · {{ item.answers }} 条已回传答复
                  <ul v-if="item.questions.length"><li v-for="q in item.questions" :key="q">{{ q }}</li></ul>
                </li></ul>
                <p v-if="row.impact.documents.length">已有关联依据</p>
                <ul v-if="row.impact.documents.length"><li v-for="doc in row.impact.documents" :key="doc.id">{{ doc.filename }} · 版本 {{ doc.version }}</li></ul>
              </template>
            </div>
            <div v-else-if="previewEnabled && row.impactError?.key === impactKey(row)" role="alert">
              影响预览失败：{{ row.impactError.message }}
              <el-button link native-type="button" :disabled="busy" @click="retryPreview(row)">重试预览</el-button>
            </div>
            <p v-else-if="previewEnabled && row.previewRetry?.key === impactKey(row)" role="status">预览暂时不可用，正在自动重试（{{ row.previewRetry.count }}/2）…</p>
            <p v-else-if="previewEnabled" role="status">{{ validScope(row) ? '正在预览发布影响…' : '请选择所属部门以预览发布影响。' }}</p>
            <p v-if="row.error" class="file-error" role="alert">{{ row.error }}</p>
          </li>
        </ul>
        <label v-if="admin" for="upload-source-url">本批外部来源链接（可选）</label>
        <el-input v-if="admin" id="upload-source-url" v-model="uploadSourceUrl" maxlength="2048" placeholder="https://…" :disabled="busy" />
        <template v-if="admin">
          <label class="upload-model"><input type="checkbox" v-model="buildModel" :disabled="busy" /> 索引完成后生成 AI 建模草稿</label>
          <p v-if="buildModel" class="admin-help">本批资料的可核验段落将交给已配置的聊天模型。请在「决策与执行 → 空间建模」审核，确认前不会发布。</p>
        </template>
        <p v-if="uploadRetry" role="status">上传暂时中断，正在自动重试（{{ uploadRetry }}/2）…</p>
        <div class="editor-actions">
          <el-button native-type="button" :disabled="busy" @click="uploadOpen = false">取消</el-button>
          <el-button v-if="admin" type="primary" native-type="submit" :disabled="!uploadReady || pendingPreview" :loading="busy">上传并索引</el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog v-model="accessOpen" title="调整文档访问范围" width="min(480px, 94vw)" :close-on-click-modal="!busy">
      <form class="editor" @submit.prevent="saveAccess">
        <p>{{ accessTarget?.filename }}</p>
        <label for="document-access">访问范围</label>
        <select id="document-access" v-model="accessVisibility" class="admin-select" :disabled="busy">
          <option value="public">全员公共</option><option value="department">部门专属</option><option value="restricted">仅管理员</option>
        </select>
        <template v-if="accessVisibility === 'department'">
          <label for="document-department">所属部门</label>
          <el-select id="document-department" v-model="accessDepartment" filterable allow-create default-first-option placeholder="选择或输入部门（最多80字）" :disabled="busy">
            <el-option v-for="item in departments" :key="item" :label="item" :value="item" />
          </el-select>
        </template>
        <p class="admin-help">保存后立即按新范围校验检索、历史引用和原文访问，索引状态可在文档列表查看。</p>
        <div class="editor-actions"><el-button :disabled="busy" @click="accessOpen = false">取消</el-button>
          <el-button type="primary" native-type="submit" :loading="busy" :disabled="accessVisibility === 'department' && !accessDepartment.trim()">保存</el-button></div>
      </form>
    </el-dialog>

    <el-dialog v-model="passwordOpen" title="修改密码" width="min(440px, 94vw)" :close-on-click-modal="!busy">
      <form class="editor" @submit.prevent="savePassword">
        <label for="old-password">当前密码</label>
        <el-input id="old-password" v-model="oldPassword" type="password" autocomplete="current-password" required show-password />
        <label for="new-password">新密码</label>
        <el-input id="new-password" v-model="newPassword" type="password" minlength="5" maxlength="256" autocomplete="new-password" required show-password />
        <label for="confirm-password">确认新密码</label>
        <el-input id="confirm-password" v-model="confirmPassword" type="password" maxlength="256" autocomplete="new-password" required />
        <p class="admin-help">新密码至少 5 个字符。保存后需要重新登录。</p>
        <div class="editor-actions">
          <el-button type="primary" native-type="submit" :loading="busy" :disabled="!oldPassword || [...newPassword].length < 5 || !confirmPassword">保存并重新登录</el-button>
        </div>
      </form>
    </el-dialog>

    <el-dialog v-model="editor" :title="editing ? '编辑业务空间' : '新建业务空间'" width="min(460px, 94vw)">
      <form class="editor" @submit.prevent="saveBook">
        <label for="book-name">名称</label>
        <el-input id="book-name" v-model="name" maxlength="80" required />
        <label for="book-description">说明</label>
        <el-input id="book-description" v-model="description" type="textarea" :rows="3" maxlength="500" />
        <label for="book-visibility">可见范围</label>
        <p class="admin-help">人工发布的关系及其推理结果会向此范围内的所有人开放。文档候选还受资料权限限制。</p>
        <select id="book-visibility" v-model="bookVisibility" class="admin-select">
          <option value="admin">仅总管理员</option><option value="department">部门空间</option><option value="public">全员可见</option>
        </select>
        <template v-if="bookVisibility === 'department'">
          <label for="book-department">所属部门</label>
          <el-input id="book-department" v-model="bookDepartment" maxlength="80" required />
        </template>
        <div class="editor-actions">
          <el-button v-if="admin && editing && selected && !selected.deleting" type="danger" plain
            native-type="button" :disabled="busy || sending" @click="removeBook(selected)">删除业务空间</el-button>
          <el-button native-type="button" @click="editor = false">取消</el-button>
          <el-button type="primary" native-type="submit" :disabled="!name.trim() || !bookScopeValid" :loading="busy">保存</el-button>
        </div>
      </form>
    </el-dialog>
  </main>
</template>

<style scoped>
.gap-resolution { margin: 12px 0; padding-inline-start: 12px; border-inline-start: 3px solid var(--el-color-primary); }

.upload-model{display:flex;align-items:center;gap:8px;cursor:pointer}
.upload-model input{width:16px;height:16px;accent-color:#08796c}
.upload-toolbar,
.upload-file-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 8px 12px;
}

.upload-file-list {
  max-height: 40dvh;
  list-style: none;
  padding: 0 4px 0 0;
}

.upload-file {
  display: grid;
  gap: 6px;
  padding: 8px 0;
  border-bottom: 1px solid #dce8e3;
}

.upload-file-access {
  display: grid;
  grid-template-columns: minmax(0, 1fr) minmax(0, 2fr);
  gap: 8px;
}

.document-name-link {
  display: block;
  max-width: 100%;
  overflow: hidden;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--el-color-primary);
  font: inherit;
  text-align: left;
  text-overflow: ellipsis;
  white-space: nowrap;
  cursor: pointer;
}
.document-name-link:hover, .document-name-link:focus-visible { text-decoration: underline; }
.document-name-link:disabled { color: var(--el-text-color-disabled); cursor: default; }
</style>
