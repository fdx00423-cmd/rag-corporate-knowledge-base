<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { deskTime } from './deskTime'
import { computed, onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, json, type FeedbackSource } from './api'
import EvaluationRemediation from './EvaluationRemediation.vue'
const props = defineProps<{userId:number; sampleId?: string}>()
const remediationOpen=ref(false)
import SourcePicker from './SourcePicker.vue'

const causes: Record<string, string> = {
  retrieval_miss: '检索没召到', rerank_miss: '召到没排上', generation_error: '生成错',
  knowledge_missing: '知识缺失', citation_error: '引用错误', question_unclear: '提问不明确',
}
const states: Record<string, string> = { pending: '待复核', attributed: '已归因', in_evaluation: '已回流', ignored: '已忽略' }
const actions: Record<string, string> = { answer: '回答', clarify: '澄清', refuse: '拒答', handoff: '转人工' }
const reactionLabel: Record<string, string> = { up: '点赞', down: '点踩', none: '撤销反馈' }
interface Revision { id: number; username: string; conversation_id: string; answer_message_id: number; version: number
  kind: 'reaction' | 'correction'; payload: { reaction?: string; answer?: string; citations?: FeedbackSource[] }
  created_at: string; badcase_id: string | null }
interface Case {
  id: string; status: string; cause: string | null; question: string; tags: string[]; username: string
  suggestion: { cause: string | null; basis: string }
}
interface CorrectionChange {
  sample_version: number; previous_version: number | null; answer_changed: boolean
  question?: string; expected_action?: string; expected_answer?: string; previous_answer?: string
  added?: FeedbackSource[]; removed?: FeedbackSource[]
}
interface Detail extends Case {
  updated_at: string; correction_change: CorrectionChange | null
  note: string; original_answer: string; review_refs: FeedbackSource[]
  correction: { version: number; answer: string; citations: FeedbackSource[] } | null
  trace: { cache_hit?: boolean; recalled: Array<{ chunk_id: string; recall_rank: number; rerank_rank?: number;
    distance: number; in_model?: boolean; filter: string | null }> } | null
  confidence: { level: string; score: number; reason_codes: string[] } | null
  citation_checks: Array<{ number: number | null; result: string; reason: string | null }>
  cache_verdict?: string | null
}
interface RevisionDraft {
  original_question: string; question: string; expected_action: string; expected_answer: string
  correction_version: number | null; citations: FeedbackSource[]; replacements: FeedbackSource[]
}
type ReviewTarget = Pick<Sample, 'id' | 'badcase_id' | 'version' | 'review_reason'>
interface Edition extends ReviewTarget { question: string; replacements: FeedbackSource[] }
const editions = ref<Edition[]>([])
const repairing = ref<ReviewTarget>()
const draft = ref<RevisionDraft>()
const repairOpen = ref(false)
const initialLabels: Record<string, string> = {
  queued: '等待首评', running: '首评中', complete: '首评完成', needs_review: '首评暂停', superseded: '已取消',
}
interface Sample {
  can_revise: boolean; review_reason?: string; initial_state?: string; initial_run_id: string | null
  initial_failures: string[] | null; remediation_stage: string | null
  id: string; badcase_id: string; version: number; question: string; expected_action: string
  expected_answer: string; cause: string; status: string; reviewed_by: string; citations: FeedbackSource[] }
interface WeeklyReport {
  week_start: string; week_end: string; generated_at: string; new_gaps: number; repeated: number
  closed: number; tasks: number; passed: number; evaluated: number; overdue: number
  suggestions?: { kind: string; title: string; evidence: string; action: string }[]
  overdue_by_kind: Record<string, number>
}
const reports = ref<WeeklyReport[]>([])
const week = ref('')
const report = computed(() => reports.value.find(item => item.week_start === week.value) || reports.value[0])
function rate(part: number, total: number) {
  return total ? (100 * part / total).toFixed(1) + '%' : '暂无数据'
}
const view = ref<'cases' | 'feedback' | 'evaluation' | 'editions' | 'weekly'>(props.sampleId ? 'evaluation' : 'cases')
const busy = ref(false)
const cases = ref<Case[]>([])
const revisions = ref<Revision[]>([])
const samples = ref<Sample[]>([])
const status = ref('')
const cause = ref('')
const suggestedCause = ref('')
const statusCounts = ref<Record<string, number>>({})
const caseTotal = ref(0)
const kind = ref('')
const confirmed = ref<Record<string, number>>({})
const suggested = ref<Record<string, number>>({})
const offset = ref(0)
const more = ref(false)
const limit = 30
const open = ref(false)
const detail = ref<Detail>()
const refs = ref<FeedbackSource[]>([])
const editState = ref('pending')
const editCause = ref('')
const tags = ref('')
const note = ref('')
const expectedAction = ref('answer')
const expectedQuestion = ref('')
const expectedAnswer = ref('')
const approved = ref(false)
const shownRevision = ref<Revision>()
const revisionOpen = ref(false)
const cacheVerdict = ref('')
interface FeedbackMetrics { answers: number; users: number; voting_users: number; helped_users: number; up: number; down: number; positive_rate: number | null }
interface EvaluationResult {
  failure_reasons:string[]; sample_id:string
  expected_action: string; actual_action: string; action_match: boolean; actual_answer: string;
  expected_count: number; retrieved_count: number; cited_count: number; text_match: boolean | null;
  confidence: string; retrieval_ms: number
  model_input: { role: string; content: string }[]
  input_sources: { number: number; document_id: string; chunk_id: string; filename: string; version: number }[]
}
const metrics = ref<FeedbackMetrics>()
const evaluation = ref<EvaluationResult>()
const evaluationOpen = ref(false)
const showingInitial = ref(false)
const remediationSample = ref('')

async function act(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  try { await action() } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '操作失败')
  } finally { busy.value = false }
}

let generation = 0
async function load(start = 0): Promise<void> {
  const token = ++generation
  const params = new URLSearchParams({ offset: String(start), limit: String(limit) })
  if (view.value === 'cases') {
    if (status.value) params.set('status', status.value)
    if (cause.value) params.set('cause', cause.value)
    if (suggestedCause.value) params.set('suggested_cause', suggestedCause.value)
    const result = await api<{ items: Case[]; total: number; status_counts: Record<string, number>; confirmed: Record<string, number>; suggested: Record<string, number> }>('/admin/badcases?' + params)
    if (token !== generation) return
    if (start > 0 && start >= result.total) return await load(Math.max(0, Math.ceil(result.total / limit) - 1) * limit)
    caseTotal.value = result.total
    statusCounts.value = result.status_counts
    cases.value = result.items
    confirmed.value = result.confirmed
    suggested.value = result.suggested
    more.value = start + limit < result.total
  } else if (view.value === 'feedback') {
    if (kind.value) params.set('kind', kind.value)
    const result = await api<{ items: Revision[]; has_more: boolean }>('/admin/feedback?' + params)
    if (token !== generation) return
    revisions.value = result.items
    const summary = await api<FeedbackMetrics>('/admin/feedback/metrics')
    if (token !== generation) return
    metrics.value = summary
    more.value = result.has_more
  } else if (view.value === 'weekly') {
    const result = await api<WeeklyReport[]>('/admin/quality-weekly')
    if (token !== generation) return
    reports.value = result
    more.value = false
  } else if (view.value === 'editions') {
    const result = await api<{ items: Edition[]; has_more: boolean }>('/admin/evaluation-editions?' + params)
    if (token !== generation) return
    if (!result.items.length && start > 0) return load(start - limit)
    editions.value = result.items
    more.value = result.has_more
  } else {
    if (props.sampleId) params.set('sample_id', props.sampleId)
    const result = await api<{ items: Sample[]; has_more: boolean }>('/admin/evaluation-set?' + params)
    if (token !== generation) return
    samples.value = result.items
    more.value = result.has_more
  }
  offset.value = start
}

function selectView(next: typeof view.value) {
  return act(async () => { view.value = next; await load() })
}

function filterSuggestion(value: string) {
  suggestedCause.value = value
  return act(load)
}

function showInitial(sample: Sample) {
  if (!sample.initial_run_id) return
  return act(async () => {
    const run = await api<{ results: EvaluationResult[] }>('/admin/evaluation-runs/' + sample.initial_run_id)
    const result = run.results.find(item => item.sample_id === sample.id)
    if (!result) throw new Error('未找到该样本的首评记录')
    evaluation.value = result
    showingInitial.value = true
    evaluationOpen.value = true
  })
}

function showRemediation(sampleId: string) {
  remediationSample.value = sampleId
  remediationOpen.value = true
}

function evaluate(sample: Sample) {
  return act(async () => {
    evaluation.value = await api<EvaluationResult>('/admin/evaluation-set/' + sample.id + '/run', { method: 'POST' })
    showingInitial.value = false
    evaluationOpen.value = true
    await load(offset.value)
  })
}

function reviewSample(sample: ReviewTarget) {
  return act(async () => {
    draft.value = await api<RevisionDraft>('/admin/evaluation-set/' + sample.id + '/review')
    repairing.value = sample
    approved.value = false
    repairOpen.value = true
  })
}

function confirmRevision() {
  const sample = repairing.value, form = draft.value
  if (!sample || !form || !approved.value) return
  return act(async () => {
    const result = await api<{version:number}>('/admin/evaluation-set/' + sample.id + '/revise', json('POST', {
      question: form.question, expected_answer: form.expected_answer, expected_action: form.expected_action,
      correction_version: form.correction_version,
      citations: form.citations.map(({document_id, chunk_id, version}) => ({document_id, chunk_id, version})),
    }))
    repairOpen.value = false
    await load()
    ElMessage.success('版本 ' + result.version + ' 已进入首评队列')
  })
}

function inspect(id: string) {
  return act(async () => {
    const record = await api<Detail>('/admin/badcases/' + id)
    detail.value = record
    refs.value = [...record.review_refs]
    editState.value = record.status
    editCause.value = record.cause || ''
    tags.value = record.tags.join('、')
    note.value = record.note
    expectedQuestion.value = record.correction_change?.question || record.question
    expectedAnswer.value = record.correction?.answer || ''
    expectedAction.value = record.correction_change?.expected_action || 'answer'
    cacheVerdict.value = record.cache_verdict || ''
    approved.value = false
    open.value = true
  })
}

const reviewIncomplete = computed(() => editState.value === 'attributed' &&
  (!editCause.value || (editCause.value === 'knowledge_missing' && !note.value.trim())))

function reviewPayload(record: Detail) {
  return {
    expected_updated_at: record.updated_at,
    status: editState.value, cause: editState.value === 'attributed' ? editCause.value : null, note: note.value,
    tags: tags.value.split(/[、,，]/).map(tag => tag.trim()).filter(Boolean),
    citations: refs.value.map(({ document_id, chunk_id, version }) => ({ document_id, chunk_id, version })),
    cache_verdict: cacheVerdict.value || null,
  }
}

function save() {
  const record = detail.value
  if (!record) return
  return act(async () => {
    await api('/admin/badcases/' + record.id, json('PATCH', reviewPayload(record)))
    open.value = false
    ElMessage.success('复核记录已保存')
    await load(offset.value)
  })
}

function promote() {
  const record = detail.value
  if (!record || !approved.value) return
  return act(async () => {
    const result = await api<{ version: number }>('/admin/badcases/' + record.id + '/evaluation', json('POST', {
      question: expectedQuestion.value, expected_action: expectedAction.value, expected_answer: expectedAnswer.value,
      correction_version: record.correction?.version ?? null, review: reviewPayload(record),
    }))
    open.value = false
    await load()
    ElMessage.success('已回流评估集 · 版本 ' + result.version)
  })
}

useLiveRefresh(async () => {
  if (!busy.value && !open.value && !revisionOpen.value && !evaluationOpen.value && !repairOpen.value && !remediationOpen.value) await load(offset.value)
}, 8000)
onMounted(() => act(load))
</script>

<template>
  <section class="admin-content" aria-label="反馈复核">
    <div v-if="!props.sampleId" class="gap-toolbar">
      <div><el-button :type="view === 'cases' ? 'primary' : 'default'" :disabled="busy" @click="selectView('cases')">Badcase</el-button>
      <el-button :type="view === 'feedback' ? 'primary' : 'default'" :disabled="busy" @click="selectView('feedback')">反馈记录</el-button>
      <el-button :type="view === 'evaluation' ? 'primary' : 'default'" :disabled="busy" @click="selectView('evaluation')">评估集</el-button>
      <el-button :type="view === 'editions' ? 'primary' : 'default'" :disabled="busy" @click="selectView('editions')">换版复核</el-button>
      <el-button :type="view === 'weekly' ? 'primary' : 'default'" :disabled="busy" @click="selectView('weekly')">质量周报</el-button></div>
      <el-button :loading="busy" @click="act(load)">刷新</el-button>
    </div>
    <template v-if="view === 'cases'">
      <div class="confidence-filters">
        <label>状态<select v-model="status" class="admin-select" :disabled="busy" @change="act(load)"><option value="">全部</option>
          <option v-for="(name, value) in states" :key="value" :value="value">{{ name }}</option></select></label>
        <label>系统建议<select v-model="suggestedCause" class="admin-select" :disabled="busy" @change="act(load)"><option value="">全部</option>
          <option v-for="(name, value) in causes" :key="value" :value="value">{{ name }}</option><option value="unconfirmed">暂无建议</option></select></label>
        <label>人工归因<select v-model="cause" class="admin-select" :disabled="busy" @change="act(load)"><option value="">全部</option>
          <option v-for="(name, value) in causes" :key="value" :value="value">{{ name }}</option><option value="unconfirmed">尚未归因（不含已忽略）</option></select></label>
      </div>
      <p class="feedback-counts" aria-live="polite"><strong>筛选结果 {{ caseTotal }} 条</strong>
        <span v-for="(name, value) in states" :key="value">{{ name }} {{ statusCounts[value] || 0 }}</span>
      </p>
      <table class="evidence-cells cause-distribution" aria-label="归因分布">
        <thead><tr><th scope="col">归因</th><th scope="col">系统建议</th><th scope="col">人工确认</th></tr></thead>
        <tbody><tr v-for="(name, value) in causes" :key="value">
          <th scope="row">{{ name }}</th><td><el-button v-if="suggested[value]" link type="primary" :disabled="busy"
            :aria-label="'查看系统建议为' + name + '的案例'" @click="filterSuggestion(String(value))">{{ suggested[value] }}</el-button><template v-else>0</template></td>
          <td>{{ confirmed[value] || 0 }}</td>
        </tr>
          <tr><th scope="row">暂无系统建议</th><td><el-button v-if="suggested.unconfirmed" link type="primary" :disabled="busy"
            @click="filterSuggestion('unconfirmed')">{{ suggested.unconfirmed }}</el-button><template v-else>0</template></td><td>—</td></tr>
          <tr><th scope="row">尚未人工归因（不含已忽略）</th><td>—</td><td>{{ confirmed.unconfirmed || 0 }}</td></tr>
        </tbody>
      </table>
      <el-table :data="cases" empty-text="暂无 Badcase">
        <el-table-column prop="question" label="问题" min-width="220" show-overflow-tooltip />
        <el-table-column prop="username" label="提交人" min-width="95" />
        <el-table-column label="状态" min-width="90"><template #default="{ row }">{{ states[row.status] }}</template></el-table-column>
        <el-table-column label="系统建议" min-width="105"><template #default="{ row }">{{ causes[row.suggestion.cause] || '暂无建议' }}</template></el-table-column>
        <el-table-column label="人工归因" min-width="105"><template #default="{ row }">{{ row.status === 'ignored' ? '不适用' : causes[row.cause] || '尚未归因' }}</template></el-table-column>
        <el-table-column label="复核" width="80"><template #default="{ row }"><el-button link type="primary" @click="inspect(row.id)">查看</el-button></template></el-table-column>
      </el-table>
    </template>
    <template v-else-if="view === 'feedback'">
      <div v-if="metrics" class="gap-samples">
        <strong>{{ metrics.helped_users }} 人给出过有帮助的反馈</strong>
        <p>{{ metrics.users }} 人收到 {{ metrics.answers }} 条业务回答，其中 {{ metrics.voting_users }} 人反馈。</p>
        <p>点赞 {{ metrics.up }} · 点踩 {{ metrics.down }}<template v-if="metrics.positive_rate !== null">
          · 已反馈回答好评率 {{ (metrics.positive_rate * 100).toFixed(1) }}%</template></p>
      </div>
      <form class="confidence-filters" @submit.prevent="act(load)"><label>反馈类型<select v-model="kind" class="admin-select" :disabled="busy" @change="act(load)">
        <option value="">全部</option><option value="reaction">点赞或点踩</option><option value="correction">纠错</option>
      </select></label><el-button native-type="submit" :disabled="busy">筛选</el-button></form>
      <el-table :data="revisions" empty-text="暂无反馈">
        <el-table-column prop="username" label="提交人" min-width="100" />
        <el-table-column prop="answer_message_id" label="回答 ID" width="90" />
        <el-table-column label="反馈" min-width="100"><template #default="{ row }">{{ row.kind === 'reaction' ? reactionLabel[row.payload.reaction] : '纠错' }}</template></el-table-column>
        <el-table-column prop="version" label="修订版本" width="90" />
        <el-table-column label="时间" min-width="155"><template #default="{ row }">{{ new Date(row.created_at).toLocaleString('zh-CN') }}</template></el-table-column>
        <el-table-column label="详情" width="145"><template #default="{ row }">
          <el-button link type="primary" @click="shownRevision = row; revisionOpen = true">查看记录</el-button>
          <el-button v-if="row.badcase_id" link type="primary" @click="inspect(row.badcase_id)">复核</el-button>
        </template></el-table-column>
      </el-table>
    </template>
    <section v-else-if="view === 'weekly'" aria-label="知识库质量周报">
      <template v-if="report">
        <div class="confidence-filters">
          <label>统计周期<select class="admin-select" :value="report.week_start" @change="week = ($event.target as HTMLSelectElement).value">
            <option v-for="item in reports" :key="item.week_start" :value="item.week_start">{{ item.week_start }} 至 {{ item.week_end }}</option>
          </select></label>
          <span>北京时间 · {{ deskTime(report.generated_at) }} 生成</span>
        </div>
        <table class="evidence-cells weekly-table">
          <thead><tr><th>指标</th><th>本周结果</th><th>统计口径</th></tr></thead>
          <tbody>
            <tr><th>新增知识缺口</th><td>{{ report.new_gaps }} 个</td><td>首次出现于该周的缺口</td></tr>
            <tr><th>重复问题</th><td>{{ report.repeated }} 类</td><td>本周至少出现两次的同类缺口</td></tr>
            <tr><th>整改完成率</th><td>{{ rate(report.closed, report.tasks) }}</td><td>本周验收关单 {{ report.closed }} 项，含结转共 {{ report.tasks }} 项，剔除失效归档</td></tr>
            <tr><th>评估通过率</th><td>{{ rate(report.passed, report.evaluated) }}</td><td>首评及复测通过 {{ report.passed }} 次，共 {{ report.evaluated }} 次有效评估</td></tr>
            <tr><th>逾期任务</th><td>{{ report.overdue }} 项</td><td>按本周逾期提醒去重
              <span v-for="(count, name) in report.overdue_by_kind" :key="name"> · {{ name }} {{ count }}</span>
            </td></tr>
          </tbody>
        </table>
        <section v-if="report.suggestions" class="weekly-actions" aria-label="整改建议">
          <h3>整改建议 · {{ report.suggestions.length }} 项</h3>
          <ol v-if="report.suggestions.length">
            <li v-for="(item, index) in report.suggestions" :key="index">
              <strong>{{ item.title }}</strong>
              <div>{{ item.evidence }}</div>
              <div>{{ item.action }}</div>
            </li>
          </ol>
          <p v-else>本周未发现高频问题、通过率下降或制度反复整改。</p>
        </section>
        <p v-else>此历史周报未生成整改建议。</p>
      </template>
      <p v-else-if="!busy">等待生成首份周报</p>
    </section>
    <el-table v-else-if="view === 'editions'" :data="editions" empty-text="暂无因制度换版需要复核的评估样本">
      <el-table-column prop="question" label="评估问题" min-width="160" />
      <el-table-column prop="review_reason" label="涉及制度" min-width="170" />
      <el-table-column label="替代引用建议" min-width="225"><template #default="{ row }">
        <template v-if="row.replacements.length">
          <strong>{{ row.replacements[0].filename }} · {{ row.replacements[0].location }}</strong>
          <p>{{ row.replacements[0].excerpt.slice(0, 120) }}</p>
        </template>
        <span v-else>请在复核时查找可用引用</span>
      </template></el-table-column>
      <el-table-column label="处理" width="106"><template #default="{ row }">
        <el-button link type="primary" :disabled="busy" @click="reviewSample(row)">复核样本</el-button>
      </template></el-table-column>
    </el-table>
    <el-table v-else :data="samples" empty-text="暂无评估样本">
      <el-table-column prop="question" label="评估问题" min-width="180" show-overflow-tooltip />
      <el-table-column prop="version" label="版本" width="70" />
      <el-table-column label="期望处置" min-width="95"><template #default="{ row }">{{ actions[row.expected_action] }}</template></el-table-column>
      <el-table-column prop="expected_answer" label="期望答案" min-width="150" show-overflow-tooltip />
      <el-table-column label="引用" min-width="100" show-overflow-tooltip><template #default="{ row }">
        {{ row.citations.map((item: FeedbackSource) => item.filename + ' · ' + item.location).join('、') }}
      </template></el-table-column>
      <el-table-column label="状态" min-width="90"><template #default="{ row }">{{ row.status === 'active' ? '可用' : row.status === 'needs_review' ? '需复核' : '历史版本' }}</template></el-table-column>
      <el-table-column label="首评" min-width="176"><template #default="{ row }">
        <template v-if="row.initial_run_id && row.initial_failures">
          <strong :class="row.initial_failures.length ? 'initial-failed' : 'initial-passed'">
            {{ row.initial_failures.length ? '首评未通过' : '首评通过' }}
          </strong>
          <div v-if="row.initial_failures.length" class="initial-reasons">{{ row.initial_failures.join('、') }}</div>
          <div>
            <el-button link type="primary" :disabled="busy" @click="showInitial(row)">查看首评</el-button>
            <el-button v-if="row.remediation_stage" link type="primary" :disabled="busy" @click="showRemediation(row.id)">
              {{ ['closed','retired'].includes(row.remediation_stage) ? '整改记录' : '处理整改' }}
            </el-button>
          </div>
        </template>
        <template v-else-if="row.initial_retry_count && row.initial_state === 'queued'">
          <strong class="initial-failed">首评服务异常 {{ row.initial_retry_count }} 次</strong>
          <div>{{ deskTime(row.initial_due) }} 自动重试</div>
        </template>
        <template v-else>{{ initialLabels[row.initial_state] || '—' }}</template>
      </template></el-table-column>
      <el-table-column label="复核与复跑" min-width="160"><template #default="{ row }">
        <template v-if="row.status === 'needs_review'">
          <p>{{ row.review_reason }}</p>
          <el-button link type="primary" :disabled="busy" @click="inspect(row.badcase_id)">{{ row.correction_changed ? '对比纠错并复核' : '查看原案例' }}</el-button>
          <el-button v-if="row.can_revise" link type="primary" :disabled="busy" @click="reviewSample(row)">复核样本</el-button>
        </template>
        <el-button v-else link type="primary" :disabled="busy || row.status !== 'active'" @click="evaluate(row)">运行</el-button>
      </template></el-table-column>
    </el-table>
    <el-dialog v-model="repairOpen" title="复核评估样本" width="min(720px, 95vw)">
      <div v-if="draft && repairing" class="editor">
        <p>版本 {{ repairing.version }} · {{ repairing.review_reason }}</p>
        <p><strong>原问题</strong> {{ draft.original_question }}</p>
        <label>评估问题<el-input v-model="draft.question" maxlength="2000" /></label>
        <label>期望处置<select v-model="draft.expected_action" class="admin-select">
          <option v-for="(name, value) in actions" :key="value" :value="value">{{ name }}</option>
        </select></label>
        <template v-if="draft.expected_action === 'answer'">
          <label>期望答案<el-input v-model="draft.expected_answer" type="textarea" maxlength="4000" /></label>
          <div v-for="item in draft.replacements" :key="item.chunk_id">
            <strong>{{ item.filename }} · 版本 {{ item.version }} · {{ item.location }}</strong>
            <p>{{ item.excerpt }}</p>
            <el-button :disabled="draft.citations.length >= 8 || draft.citations.some(ref => ref.chunk_id === item.chunk_id)"
              @click="draft.citations.push(item)">采用此引用</el-button>
          </div>
          <SourcePicker v-model="draft.citations" :path="'/admin/badcases/' + repairing.badcase_id + '/sources'" />
        </template>
        <label><input v-model="approved" type="checkbox"> 已复核新版期望结果和引用</label>
        <el-button type="primary" :loading="busy" :disabled="!approved || !draft.question.trim() ||
          (draft.expected_action === 'answer' && (!draft.expected_answer.trim() || !draft.citations.length))"
          @click="confirmRevision">确认新版并首评</el-button>
      </div>
    </el-dialog>
    <el-dialog append-to-body v-model="remediationOpen" title="评估整改" width="min(680px,95vw)">
      <EvaluationRemediation v-if="remediationOpen" admin :user-id="userId" :sample="remediationSample"
        @changed="remediationOpen = false; act(() => load(offset))"/>
    </el-dialog>
    <el-dialog v-model="evaluationOpen" :title="showingInitial ? '样本首评结果' : '样本复跑结果'" width="min(620px, 94vw)">
      <div v-if="evaluation" class="editor">
        <p>期望 {{ actions[evaluation.expected_action] }} · 实际 {{ actions[evaluation.actual_action] }} · {{ evaluation.action_match ? '处置一致' : '处置不同' }}</p>
        <p v-if="evaluation.expected_count">进入模型 {{ evaluation.retrieved_count }}/{{ evaluation.expected_count }} · 最终引用 {{ evaluation.cited_count }}/{{ evaluation.expected_count }}</p>
        <p v-if="evaluation.text_match !== null">期望措辞{{ evaluation.text_match ? '出现在回答中' : '需要人工比对' }}</p>
        <p v-if="evaluation.failure_reasons?.length">未通过 · {{ evaluation.failure_reasons.join('、') }}
          <el-button link type="primary" @click="showRemediation(evaluation.sample_id)">查看整改</el-button></p>
        <p>检索耗时 {{ evaluation.retrieval_ms }} ms</p>
        <details v-if="evaluation.model_input.length">
          <summary>本次模型输入</summary>
          <p v-for="source in evaluation.input_sources" :key="source.number">[{{ source.number }}] {{ source.filename }} · 版本 {{ source.version }} · {{ source.chunk_id }}</p>
          <section v-for="(message, index) in evaluation.model_input" :key="index">
            <strong>{{ message.role }}</strong>
            <pre class="review-text" style="white-space: pre-wrap; overflow-wrap: anywhere">{{ message.content }}</pre>
          </section>
        </details>
        <p class="review-text">{{ evaluation.actual_answer }}</p>
      </div>
    </el-dialog>
    <div v-if="!props.sampleId && view !== 'weekly'" class="confidence-pager">
      <el-button :disabled="busy || offset === 0" @click="act(() => load(offset - limit))">上一页</el-button>
      <span>第 {{ offset / limit + 1 }} 页</span>
      <el-button :disabled="busy || !more" @click="act(() => load(offset + limit))">下一页</el-button>
    </div>
    <el-dialog v-model="revisionOpen" title="反馈修订记录" width="min(580px, 94vw)">
      <div v-if="shownRevision" class="editor">
        <p>{{ shownRevision.username }} · 回答 {{ shownRevision.answer_message_id }} · 版本 {{ shownRevision.version }}</p>
        <p>会话 {{ shownRevision.conversation_id }}</p>
        <p v-if="shownRevision.kind === 'reaction'">{{ reactionLabel[shownRevision.payload.reaction || 'none'] }}</p>
        <template v-else><p class="review-text">{{ shownRevision.payload.answer }}</p>
          <p v-for="item in shownRevision.payload.citations" :key="item.chunk_id">{{ item.filename }} · {{ item.location }}</p>
        </template>
      </div>
    </el-dialog>
    <el-dialog v-model="open" title="Badcase 复核" width="min(780px, 94vw)">
      <div v-if="detail" class="editor feedback-detail">
        <p><strong>问题</strong> {{ detail.question }}</p>
        <p class="review-text"><strong>原回答</strong> {{ detail.original_answer }}</p>
        <section v-if="detail.correction_change && detail.correction" aria-label="纠错变更" class="gap-samples">
          <strong>评估样本 v{{ detail.correction_change.sample_version }} 待复核</strong>
          <template v-if="detail.correction_change.question">
            <p>原期望{{ actions[detail.correction_change.expected_action || ''] }} {{ detail.correction_change.expected_answer }}</p>
            <p class="review-text" v-if="detail.correction_change.previous_version">原纠错 v{{ detail.correction_change.previous_version }} · {{ detail.correction_change.previous_answer || '仅引用' }}</p>
            <p v-else>样本入集时尚无员工纠错</p>
            <p class="review-text">最新纠错 v{{ detail.correction.version }} · {{ detail.correction.answer || '仅引用' }}</p>
            <p>{{ detail.correction_change.answer_changed ? '建议答案已修改' : '建议答案相同' }}</p>
            <p v-for="item in detail.correction_change.removed" :key="'removed'+item.chunk_id">移除引用 · {{ item.filename }} v{{ item.version }} · {{ item.location }}</p>
            <p v-for="item in detail.correction_change.added" :key="'added'+item.chunk_id">新增引用 · {{ item.filename }} v{{ item.version }} · {{ item.location }}</p>
          </template>
          <p v-else>原提问账号或引用的访问权限已变化，暂时无法显示对比。</p>
        </section>
        <p v-else-if="detail.correction" class="review-text"><strong>纠错 v{{ detail.correction.version }}</strong> {{ detail.correction.answer }}</p>
        <p v-if="detail.confidence" class="admin-help">阶段 2 · {{ detail.confidence.level }} · {{ detail.confidence.score }} 分 · {{ detail.confidence.reason_codes.join('、') }}</p>
        <p><strong>系统建议</strong> {{ causes[detail.suggestion.cause || ''] || '暂无建议' }} · {{ detail.suggestion.basis }}
          <el-button v-if="detail.suggestion.cause && editState !== 'in_evaluation'" link type="primary"
            @click="editCause = detail.suggestion.cause; editState = 'attributed'">采用系统建议</el-button></p>
        <details v-if="detail.trace || detail.citation_checks.length">
          <summary>检索轨迹与引用校验</summary>
          <p v-if="detail.trace?.cache_hit">本轮复用了语义缓存。</p>
          <div v-for="item in detail.trace?.recalled" :key="item.chunk_id" class="admin-help">
            {{ item.chunk_id.slice(0, 12) }} · 召回 {{ item.recall_rank }} · 距离 {{ item.distance.toFixed(3) }}
            · 重排 {{ item.rerank_rank ?? '—' }} · {{ item.in_model ? '进入模型' : (item.filter || '未进模型') }}
          </div>
          <p v-for="(item, index) in detail.citation_checks" :key="index" class="admin-help">
            引用 {{ item.number ?? '—' }} · {{ item.result }} {{ item.reason }}
          </p>
        </details>
        <template v-if="editState === 'in_evaluation'">
          <p>已回流评估集 · 人工归因 {{ causes[detail.cause || ''] }}</p>
          <el-button @click="editState = 'attributed'">重新复核</el-button>
        </template>
        <template v-else>
        <label>正确引用</label><SourcePicker v-model="refs" :path="'/admin/badcases/' + detail.id + '/sources'" />
        <div class="confidence-filters">
          <label>状态<select v-model="editState" class="admin-select"><option value="pending">待复核</option>
            <option value="attributed">已归因</option><option value="ignored">忽略</option></select></label>
          <label v-if="editState === 'attributed'">人工归因<select v-model="editCause" class="admin-select"><option value="">请选择归因</option>
            <option v-for="(name, value) in causes" :key="value" :value="value">{{ name }}</option></select></label>
          <label v-if="detail.trace?.cache_hit">缓存复核<select v-model="cacheVerdict" class="admin-select">
            <option value="">待复核</option><option value="correct">命中正确</option><option value="incorrect">误命中</option></select></label>
        </div>
        <el-input v-model="tags" maxlength="320" placeholder="标签，用顿号分隔" aria-label="标签" />
        <el-input v-model="note" type="textarea" :rows="2" maxlength="800" :placeholder="editState === 'attributed' && editCause === 'knowledge_missing' ? '请填写核实知识缺失的依据（必填）' : '处理备注'" aria-label="处理备注" />
        <div class="editor-actions"><el-button :loading="busy" :disabled="reviewIncomplete" @click="save">保存复核</el-button></div>
        </template>
        <template v-if="editState === 'attributed' && editCause">
          <strong>回流评估集</strong>
          <el-input v-model="expectedQuestion" maxlength="2000" aria-label="评估问题" />
          <select v-model="expectedAction" class="admin-select" aria-label="期望处置">
            <option v-for="(name, value) in actions" :key="value" :value="value">{{ name }}</option>
          </select>
          <el-input v-if="expectedAction === 'answer'" v-model="expectedAnswer" type="textarea" :rows="3" maxlength="4000" aria-label="期望答案" />
          <label><input v-model="approved" type="checkbox"> 已复核评估问题、期望结果和引用</label>
          <div class="editor-actions">
            <el-button type="primary" :loading="busy" :disabled="reviewIncomplete || !approved || !expectedQuestion.trim() ||
              (expectedAction === 'answer' && (!expectedAnswer.trim() || !refs.length))"
              @click="promote">保存复核并加入评估集</el-button>
          </div>
        </template>
      </div>
    </el-dialog>
  </section>
</template>

<style scoped>
.weekly-actions { margin-top: 20px; overflow-wrap: anywhere; }
.weekly-actions ol { padding-left: 22px; }
.weekly-actions li { padding: 6px 0; line-height: 1.65; }
.weekly-table { width: 100%; margin-top: 16px; }
.weekly-table th, .weekly-table td { text-align: left; padding: 12px; }
.weekly-table td:nth-child(2) { font-weight: 600; white-space: nowrap; }
.initial-passed { color: var(--el-color-success-dark-2); }
.initial-failed { color: var(--el-color-danger-dark-2); }
.initial-reasons { font-size: 13px; line-height: 1.5; margin: 4px 0; }
.feedback-counts { display: flex; flex-wrap: wrap; gap: .5rem 1.25rem; }
</style>
