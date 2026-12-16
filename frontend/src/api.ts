import { notifyWorkflowChange } from './liveRefresh'
import { createParser } from 'eventsource-parser'

export interface User { id: number; username: string; role: 'admin' | 'department_manager' | 'department_admin' | 'user'; department: string | null; gaps_enabled?: boolean; feedback_enabled?: boolean }
export const roleNames: Record<User['role'], string> = { admin: '超级管理员', department_manager: '部门负责人', department_admin: '部门管理员', user: '普通员工' }
export interface Knowledge { id: string; name: string; description: string; deleting: number; visibility: 'public' | 'department' | 'admin'; department: string | null }
export type Classification = 'shared' | 'restricted'
export type CitationStatus = 'verified' | 'no_evidence' | 'unverified' | 'unavailable' | 'legacy_recovered' | 'withheld' | 'conversational' | 'handoff_answered'
export type Locator = { start: number; end: number } & (
  { kind: 'page'; page_no: number } |
  { kind: 'paragraph'; paragraph_no: number } |
  { kind: 'cells'; sheet_name: string; cell_range: string; section_range: string }
)
export interface DocumentRow {
  id: string; filename: string; status: string; error: string | null; chunk_count: number
  version: number; classification: Classification; department: string | null; source_url: string | null
}
export interface Conversation { id: string; title: string; needs_review?: boolean }
export interface Citation {
  number: number; filename: string; location: string; excerpt: string; document_id: string
  chunk_id: string; locator: Locator; version: number; classification: Classification
  department: string | null
  source_url: string; preview_url: string
}
export function accessLabel(document: { classification: Classification; department?: string | null }) {
  return document.classification === 'restricted' ? '仅管理员' : document.department ? document.department + ' · 部门专属' : '全员公共'
}
interface EvidenceSection { location: string; text: string }
export interface CitationContext {
  ontology?: { subject: string; days: number; custodian: string; steps: string[] }
  before: string
  match: string
  locator: Locator
  cells: Array<{ address: string; text: string; highlight: boolean }>
  after: string
  clipped_before: boolean
  clipped_after: boolean
  previous: EvidenceSection | null
  following: EvidenceSection | null
}
export type ConfidenceLevel = 'high' | 'medium' | 'low'
export type TicketStatus = 'pending' | 'in_progress' | 'resolved' | 'closed'
export type TicketKnowledgeStage = 'supplement' | 'review' | 'indexing' | 'ready' | 'individual'
export const ticketKnowledgeLabels: Record<TicketKnowledgeStage, string> = {
  supplement: '待部门补充知识', review: '待总管理员复核', indexing: '知识入库中', ready: '知识可检索', individual: '仅适用本次',
}
export interface ReviewTicket {
  department_only?: boolean | number
  retest_failed?: boolean | number
  knowledge_stage?: TicketKnowledgeStage | null
  id: string; status: TicketStatus; department: string | null; assignee: string | null; handler: string | null
  accepted_at: string | null; resolved_at: string | null; closed_at: string | null
  result: string | null; return_note: string | null; updated_at: string; revision: number
}
export interface Confidence { level: ConfidenceLevel; score: number; reasons: string[] }
export interface Disposition {
  type: 'answer' | 'clarify' | 'handoff' | 'refuse'
  clarification?: string
  ticket_id?: string
  ticket_status?: TicketStatus
  ticket?: ReviewTicket
}
export const confidenceLabels: Record<ConfidenceLevel, string> = { high: '高置信', medium: '中置信', low: '低置信' }
export const ticketStatusLabels: Record<TicketStatus, string> = { pending: '待接单', in_progress: '处理中', resolved: '待员工确认', closed: '已关闭' }
export type Reaction = 'up' | 'down' | 'none'
export type FeedbackSource = Pick<Citation, 'chunk_id' | 'document_id' | 'version' | 'filename' | 'location'> & { excerpt?: string }
export interface Message {
  id: number; role: 'user' | 'assistant'; content: string; status: string; citations: Citation[]
  citation_status?: CitationStatus | null
  progress?: string
  resolution_notice?: { answer_changed?: boolean; content: string; citations: Citation[]; edition: string; parts: string[]; feedback: "solved" | "unresolved" | null }
  downvoted?: boolean
  reaction?: Reaction
  cache?: { hit: true; match: 'exact' | 'semantic'; similarity: number } | null
  confidence?: Confidence | null
  disposition?: Disposition | null
}
type Answer = Pick<Message, 'id' | 'content' | 'citations' | 'citation_status' | 'confidence' | 'disposition' | 'cache'>

export class ApiError extends Error {
  constructor(public status: number, message: string) { super(message) }
}

export const departmentChangeEvent = 'kb-department-changed'
type DepartmentSession = { token: string; user: User; changed: boolean }
let recovery: { token: string; pending: Promise<void> } | undefined

function recoverDepartment(token: string) {
  if (recovery?.token === token) return recovery.pending
  const pending = api<DepartmentSession>('/auth/department-session', { method: 'POST' }).then(session => {
    if (session.changed && sessionStorage.getItem('kb-token') === token) {
      sessionStorage.setItem('kb-token', session.token)
      window.dispatchEvent(new Event(departmentChangeEvent))
      window.location.reload()
    }
  }).finally(() => {
    if (recovery?.token === token) recovery = undefined
  })
  recovery = { token, pending }
  return pending
}

async function request(path: string, options: RequestInit = {}) {
  const headers = new Headers(options.headers)
  const token = sessionStorage.getItem('kb-token')
  if (token) headers.set('Authorization', 'Bearer ' + token)
  if (typeof options.body === 'string') headers.set('Content-Type', 'application/json')
  const response = await fetch('/api' + path, { cache: 'no-store', ...options, headers })
  if (!response.ok) {
    if (response.status === 401 && token && path !== '/auth/login' && path !== '/auth/department-session') {
      if (sessionStorage.getItem('kb-token') === token) await recoverDepartment(token)
      if (sessionStorage.getItem('kb-token') !== token) throw new DOMException('会话已更新', 'AbortError')
    }
    const data = await response.json().catch(() => null)
    const message = typeof data?.detail === 'string' ? data.detail : '请求失败（' + response.status + '）'
    throw new ApiError(response.status, message)
  }
  return response
}

export async function api<T>(path: string, options?: RequestInit): Promise<T> {
  const response = await request(path, options)
  if (options?.method && !path.endsWith('/documents/impact') && /^(POST|PUT|PATCH|DELETE)$/i.test(options.method) &&
      /work-order|review-ticket|knowledge-gaps|remediations|documents|badcases|notifications.*read|closure.*reviews|^\/admin\/users\/\d+\/department$|^\/(organization|ontology\/processes)\/requests\b/.test(path)) {
    notifyWorkflowChange()
  }
  return response.status === 204 ? undefined as T : response.json()
}

// Restrict transport retries to explicit reads. Mutations have their own
// idempotency requirements and must never be replayed here.
export async function readData<T>(path: string, signal: AbortSignal): Promise<T> {
  const token = sessionStorage.getItem('kb-token')
  for (let attempt = 0; ; attempt++) {
    signal.throwIfAborted()
    if (sessionStorage.getItem('kb-token') !== token) throw new DOMException('会话已更新', 'AbortError')
    const timeout = AbortSignal.timeout(15000)
    try {
      const result = await api<T>(path, { signal: AbortSignal.any([signal, timeout]) })
      signal.throwIfAborted()
      if (sessionStorage.getItem('kb-token') !== token) throw new DOMException('会话已更新', 'AbortError')
      return result
    } catch (error) {
      const transient = timeout.aborted || error instanceof TypeError ||
        (error instanceof ApiError && [408, 500, 502, 503, 504].includes(error.status))
      if (signal.aborted || !transient || attempt >= 2) throw error
      await new Promise(resolve => setTimeout(resolve, 500 * 2 ** attempt))
    }
  }
}

export const downloadCsv = downloadFile
export async function downloadFile(path: string, filename: string) {
  const response = await request(path)
  const url = URL.createObjectURL(await response.blob())
  const link = document.createElement('a')
  link.href = url
  link.download = filename
  document.body.appendChild(link)
  link.click()
  link.remove()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function json(method: string, body: unknown): RequestInit {
  return { method, body: JSON.stringify(body) }
}

export async function streamAnswer(
  conversation: string, content: string, signal: AbortSignal,
  onProgress: (message: string) => void, onDone: (answer: Answer) => void,
) {
  const response = await request('/conversations/' + conversation + '/stream', {
    ...json('POST', { content }), signal, headers: { Accept: 'text/event-stream' },
  })
  let answerId: number | undefined
  try {
    const handoff = await readAnswer(response, onProgress, onDone, id => { answerId = id })
    if (handoff) {
      if (answerId !== handoff.id) throw new Error('工单与本次回答不一致，请刷新对话')
      onProgress('已登记工单，正在确认受理人…')
      const ticket = await readData<ReviewTicket>('/review-tickets/' + encodeURIComponent(handoff.ticket_id), signal)
      if (ticket.id !== handoff.ticket_id) throw new Error('工单已变化，请刷新对话')
      onDone({ id: handoff.id, content: '', citations: [], citation_status: 'withheld',
        disposition: { type: 'handoff', ticket_id: ticket.id, ticket_status: ticket.status, ticket } })
    }
  } catch (error) {
    if (signal.aborted || !(error instanceof StreamDisconnected) || !answerId) throw error
    // The transaction may have committed before delivery of the final frame.
    // Only read the exact server-issued answer in this conversation. Never
    // re-submit a question, which could also create another ticket.
    onProgress('连接中断，正在核对已保存的回答…')
    const check = AbortSignal.any([signal, AbortSignal.timeout(8000)])
    for (const delay of [0, 600, 1800]) {
      if (delay) await new Promise(resolve => setTimeout(resolve, delay))
      const history = await readData<Message[]>('/conversations/' + conversation + '/messages', check)
      const answer = history.find(item => item.id === answerId && item.role === 'assistant')
      if (answer && (answer.status === 'done' || (answer.status === 'interrupted' && answer.disposition?.ticket))) {
        onDone(answer)
        return
      }
      if (answer && answer.status !== 'streaming') break
    }
    throw error
  }
}

export async function resumeTicket(id: string, revision: number, result: string) {
  const response = await request('/admin/review-tickets/' + id + '/graph/resume', {
    ...json('POST', { ticket_id: id, revision, result }), headers: { Accept: 'text/event-stream' },
  })
  await readAnswer(response, () => {}, () => {})
}

class StreamDisconnected extends Error {}

async function readAnswer(response: Response, onProgress: (message: string) => void,
                          onDone: (answer: Answer) => void, onStart?: (id: number) => void) {
  if (!response.body || !response.headers.get('content-type')?.includes('text/event-stream')) {
    throw new Error('服务器未返回流式响应')
  }
  let complete = false
  let handoff: { id:number; ticket_id:string } | undefined
  const parser = createParser({
    onEvent(event) {
      if (complete) return
      if (event.event === 'interrupted' && onStart) {
        const data = JSON.parse(event.data)
        if (data.kind === 'handoff' && Number.isSafeInteger(data.id) && typeof data.ticket_id === 'string' && data.ticket_id) {
          handoff = { id:data.id, ticket_id:data.ticket_id }
          complete = true
        }
      }
      if (event.event === 'start' && onStart) {
        const id = JSON.parse(event.data).id
        if (Number.isSafeInteger(id) && id > 0) onStart(id)
      }
      if (event.event === 'progress') onProgress(JSON.parse(event.data).message)
      if (event.event === 'done') {
        onDone(JSON.parse(event.data))
        complete = true
      }
      if (event.event === 'error') throw new Error(JSON.parse(event.data).message)
    },
  })
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader()
  try {
    while (!complete) {
      const { done, value } = await reader.read().catch(() => {
        throw new StreamDisconnected('连接已中断，请重试')
      })
      if (done) break
      parser.feed(value)
    }
    if (!complete) throw new StreamDisconnected('连接已中断，请重试')
    return handoff
  } finally {
    await reader.cancel().catch(() => undefined)
    reader.releaseLock()
  }
}
