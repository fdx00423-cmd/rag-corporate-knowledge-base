<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { ApiError, api, confidenceLabels, type ConfidenceLevel } from './api'

const emit = defineEmits<{ 'auth-expired': [] }>()

interface ConfidenceEvent {
  id: string
  created_at: string
  level: ConfidenceLevel | null
  score: number | null
  raw_score: number | null
  state: string
  disposition: string | null
  reasons: string[]
  thresholds: { high: number; medium: number; strategy: string }
  rule_version: string
  signals: {
    published_ticket_answer?: boolean
    retrieval: { score: number; distances: number[] }
    rerank: { score: number; candidate_count: number }
    coverage: { score: number; valid: number; expected: number; covered_slots: number; requested_slots: number }
    consistency: { score: number; scope_mismatch: boolean; conflict: boolean }
    clarity: { score: number; ambiguity: number; used_context: boolean }
  } | null
}

interface ResultPage<T> { items: T[]; has_more: boolean }
const actions: Record<string, string> = {
  answer: '发布回答', clarify: '澄清追问', handoff: '转人工', refuse: '拒答',
  cancelled: '已取消', failed: '失败', interrupted: '重启中断', pending: '进行中',
}
const levels = ['', 'high', 'medium', 'low'] as const
const events = ref<ConfidenceEvent[]>([])
const detail = ref<ConfidenceEvent>()
const detailOpen = ref(false)
const busy = ref(false)
const level = ref('')
const disposition = ref('')
const fromDate = ref('')
const throughDate = ref('')
const limit = 30
const offset = ref(0)
const hasMore = ref(false)

function formatTime(value: string) {
  return new Date(value).toLocaleString('zh-CN')
}

let generation = 0
async function load(nextOffset = 0) {
  const token = ++generation
  const query = new URLSearchParams({ limit: String(limit), offset: String(nextOffset) })
  if (level.value) query.set('level', level.value)
  if (disposition.value) query.set('disposition', disposition.value)
  if (fromDate.value) query.set('from_time', new Date(fromDate.value + 'T00:00:00').toISOString())
  if (throughDate.value) {
    const end = new Date(throughDate.value + 'T00:00:00')
    end.setDate(end.getDate() + 1)
    query.set('until_time', end.toISOString())
  }
  const result = await api<ResultPage<ConfidenceEvent>>('/admin/confidence?' + query)
  if (token !== generation) return
  events.value = result.items
  hasMore.value = result.has_more
  offset.value = nextOffset
}

async function act(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  try {
    await action()
  } catch (error) {
    if (error instanceof ApiError && (error.status === 401 || error.status === 403)) emit('auth-expired')
    ElMessage.error(error instanceof Error ? error.message : '操作失败')
  } finally {
    busy.value = false
  }
}

function inspect(event: ConfidenceEvent) {
  detail.value = event
  detailOpen.value = true
}

useLiveRefresh(async () => { if (!busy.value && !detailOpen.value) await load(offset.value) }, 12000)
onMounted(() => act(load))
</script>

<template>
  <section class="admin-content" aria-label="置信度明细">
    <form class="confidence-filters" :inert="busy" @change="act(load)" @submit.prevent="act(load)">
      <label>等级
        <select v-model="level" class="admin-select">
          <option v-for="value in levels" :key="value" :value="value">{{ value ? confidenceLabels[value] : '全部等级' }}</option>
        </select>
      </label>
      <label>处置
        <select v-model="disposition" class="admin-select">
          <option value="">全部处置</option>
          <option v-for="(label, value) in actions" :key="value" :value="value">{{ label }}</option>
        </select>
      </label>
      <label>从<input v-model="fromDate" class="admin-select" type="date"></label>
      <label>至<input v-model="throughDate" class="admin-select" type="date"></label>
      <el-button type="primary" native-type="submit" :loading="busy">查询</el-button>
    </form>

    <el-table :data="events" empty-text="暂无置信度记录">
      <el-table-column label="时间" min-width="165">
        <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
      </el-table-column>
      <el-table-column label="等级" min-width="85">
        <template #default="{ row }">{{ row.level ? confidenceLabels[row.level as ConfidenceLevel] : '未评分' }}</template>
      </el-table-column>
      <el-table-column label="分数" width="75">
        <template #default="{ row }">{{ row.score ?? '—' }}</template>
      </el-table-column>
      <el-table-column label="处置" min-width="95">
        <template #default="{ row }">{{ actions[row.disposition || row.state] || row.state }}</template>
      </el-table-column>
      <el-table-column label="明细" width="85">
        <template #default="{ row }"><el-button link type="primary" @click="inspect(row)">查看</el-button></template>
      </el-table-column>
    </el-table>

    <div class="confidence-pager">
      <el-button :disabled="busy || offset === 0" @click="act(() => load(offset - limit))">上一页</el-button>
      <span>第 {{ offset / limit + 1 }} 页</span>
      <el-button :disabled="busy || !hasMore" @click="act(() => load(offset + limit))">下一页</el-button>
    </div>

    <el-dialog v-model="detailOpen" title="置信度明细" width="min(620px, 94vw)">
      <div v-if="detail" class="confidence-detail">
        <p>规则 {{ detail.rule_version }} · 高 ≥ {{ detail.thresholds.high }} · 中 ≥ {{ detail.thresholds.medium }}
          · 低置信策略 {{ actions[detail.thresholds.strategy] }}</p>
        <p v-if="detail.score !== null">综合分 {{ detail.score }} · 规则限制前 {{ detail.raw_score }}</p>
        <p v-if="detail.signals?.published_ticket_answer">已核验管理员发布的工单答复。</p>
        <dl v-else-if="detail.signals">
          <dt>检索</dt><dd>{{ detail.signals.retrieval.score }} 分 · 引用距离 {{ detail.signals.retrieval.distances.join('、') || '无' }}</dd>
          <dt>重排</dt><dd>{{ detail.signals.rerank.score }} 分 · {{ detail.signals.rerank.candidate_count }} 个候选</dd>
          <dt>引用覆盖率</dt><dd>{{ detail.signals.coverage.score }} 分 · {{ detail.signals.coverage.valid }}/{{ detail.signals.coverage.expected }} 项
            · 子问题 {{ detail.signals.coverage.covered_slots }}/{{ detail.signals.coverage.requested_slots }}</dd>
          <dt>一致性</dt><dd>{{ detail.signals.consistency.score }} 分
            <span v-if="detail.signals.consistency.scope_mismatch"> · 范围不匹配</span>
            <span v-if="detail.signals.consistency.conflict"> · 证据冲突</span></dd>
          <dt>提问清晰度</dt><dd>{{ detail.signals.clarity.score }} 分 · 歧义度 {{ detail.signals.clarity.ambiguity }}
            <span v-if="detail.signals.clarity.used_context"> · 使用上文</span></dd>
        </dl>
        <p v-else>本轮没有可用评分。</p>
        <ul v-if="detail.reasons.length"><li v-for="reason in detail.reasons" :key="reason">{{ reason }}</li></ul>
      </div>
    </el-dialog>
  </section>
</template>
