<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { ElAlert, ElEmpty } from 'element-plus'
import 'element-plus/es/components/alert/style/css'
import 'element-plus/es/components/empty/style/css'
import { api, ApiError } from './api'

type Mode = 'live' | 'demo'
type Metric = 'temperature' | 'humidity'
interface Group {
  device_id: string; device_name: string; location: string; metric: Metric
  count: number; active_count: number; unresolved_count: number
  total_duration_seconds: number; longest_duration_seconds: number; last_opened_at: number
  period_counts: number[]
}
interface Report {
  start_at: number; end_at: number; total_count: number
  periods: { label: string; hours: string }[]
  groups: Group[]
}
interface Episode {
  id: string; device_name: string; opened_at: number; recovered_at: number | null
  resolved_at: number | null; closed_at: number | null; legacy_processed: number; reading: number; threshold_value: number
  resolved_by: string | null; resolution: string | null; duration_seconds: number
}
interface Detail { items: Episode[]; next_offset: number | null }

const props = defineProps<{ initialMode: Mode }>()
const emit = defineEmits<{ 'auth-expired': [] }>()
const root = '/environment/analysis/repeats'
const mode = ref<Mode>(props.initialMode)
const days = ref(7)
const repeatsOnly = ref(true)
const report = ref<Report>()
const loading = ref(false)
const failure = ref('')
const selection = ref<Group>()
const dialog = ref(false)
const detail = ref<Detail>()
const detailOffset = ref(0)
const detailLoading = ref(false)
const detailFailure = ref('')
const metricNames: Record<Metric, string> = { temperature: '温度', humidity: '相对湿度' }
const units: Record<Metric, string> = { temperature: '℃', humidity: '%RH' }
const ranges = [7, 14, 30]
const repeatCount = computed(() => report.value?.groups.filter(group => group.count >= 2).length ?? 0)
const visibleGroups = computed(() => report.value?.groups.filter(group => !repeatsOnly.value || group.count >= 2) ?? [])
let reportRequest: AbortController | undefined
let detailRequest: AbortController | undefined

const clock = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit',
  second: '2-digit', hourCycle: 'h23',
})
const number = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1 })
const when = (timestamp: number) => clock.format(timestamp * 1000)

function duration(seconds: number) {
  if (seconds < 60) return Math.floor(seconds) + ' 秒'
  const minutes = Math.floor(seconds / 60)
  const hours = Math.floor(minutes / 60)
  if (hours >= 24) return Math.floor(hours / 24) + ' 天 ' + (hours % 24) + ' 小时'
  if (hours) return hours + ' 小时 ' + (minutes % 60) + ' 分'
  return minutes + ' 分 ' + Math.floor(seconds % 60) + ' 秒'
}

function busiest(group: Group) {
  const peak = Math.max(...group.period_counts)
  const labels = report.value?.periods.filter((_, index) => group.period_counts[index] === peak)
  return labels?.map(period => period.label).join('、') ?? '—'
}

function reportQuery() {
  return new URLSearchParams({ mode: mode.value, days: String(days.value) })
}

function errorText(error: unknown) {
  if (error instanceof ApiError && error.status === 401) emit('auth-expired')
  return error instanceof Error ? error.message : '加载失败，请重试'
}

async function loadReport(background = false) {
  if (!background) { detailRequest?.abort(); dialog.value = false }
  reportRequest?.abort()
  const request = new AbortController()
  reportRequest = request
  if (!background) { loading.value = true; report.value = undefined }
  failure.value = ''
  try {
    const result = await api<Report>(root + '?' + reportQuery(), { signal: request.signal })
    if (!request.signal.aborted) report.value = result
  } catch (error) {
    if (!request.signal.aborted) failure.value = errorText(error)
  } finally {
    if (!request.signal.aborted) loading.value = false
  }
}

async function loadDetail(offset: number) {
  const group = selection.value
  const end = report.value?.end_at
  if (!group || end === undefined) return
  detailRequest?.abort()
  const request = new AbortController()
  detailRequest = request
  detailLoading.value = true
  detailFailure.value = ''
  detail.value = undefined
  const query = reportQuery()
  query.set('metric', group.metric)
  query.set('location', group.location)
  query.set('as_of', String(end))
  query.set('offset', String(offset))
  try {
    const result = await api<Detail>(root + '/' + group.device_id + '?' + query, { signal: request.signal })
    if (!request.signal.aborted) {
      detail.value = result
      detailOffset.value = offset
    }
  } catch (error) {
    if (!request.signal.aborted) detailFailure.value = errorText(error)
  } finally {
    if (!request.signal.aborted) detailLoading.value = false
  }
}

function openDetails(group: Group) {
  selection.value = group
  detailOffset.value = 0
  dialog.value = true
  void loadDetail(0)
}

watch([mode, days], () => { void loadReport() })
useLiveRefresh(async () => { if (!loading.value && !dialog.value) await loadReport(true) }, 12000)
onMounted(() => { void loadReport() })
onUnmounted(() => {
  reportRequest?.abort()
  detailRequest?.abort()
})
</script>

<template>
  <div class="analysis">
    <div class="analysis-controls">
      <label>数据来源
        <select v-model="mode" class="admin-select">
          <option value="live">真实采集</option>
          <option value="demo">模拟数据</option>
        </select>
      </label>
      <label>统计范围
        <select v-model.number="days" class="admin-select">
          <option v-for="range in ranges" :key="range" :value="range">最近 {{ range }} 天</option>
        </select>
      </label>
      <label class="analysis-check"><input v-model="repeatsOnly" type="checkbox" /> 仅显示至少报警 2 次的点位指标</label>
      <el-button :loading="loading" @click="loadReport()">刷新分析</el-button>
    </div>
    <el-alert v-if="failure" :title="failure" type="error" :closable="false" />
    <p v-else-if="loading" role="status">正在分析报警记录…</p>
    <template v-else-if="report">
      <div class="analysis-summary">
        <div><span>范围内报警次数</span><strong>{{ report.total_count }}</strong></div>
        <div><span>重复报警的点位指标</span><strong>{{ repeatCount }}</strong></div>
        <div><span>统计区间（北京时间）</span><strong class="analysis-time">{{ when(report.start_at) }} — {{ when(report.end_at) }}</strong></div>
      </div>
      <el-empty v-if="!visibleGroups.length" :description="report.total_count ? '暂无重复报警。取消筛选可查看单次报警。' : '该时段没有报警记录。'" />
      <el-table v-else :data="visibleGroups">
        <el-table-column label="点位与指标" min-width="185">
          <template #default="{ row }">
            <strong>{{ row.location }} · {{ metricNames[row.metric as Metric] }}</strong>
            <p class="analysis-muted">{{ row.device_name }}</p>
          </template>
        </el-table-column>
        <el-table-column label="报警次数" prop="count" min-width="92" />
        <el-table-column label="报警挂起时长" min-width="170">
          <template #default="{ row }">
            累计 {{ duration(row.total_duration_seconds) }}
            <p class="analysis-muted">单次最长 {{ duration(row.longest_duration_seconds) }}</p>
          </template>
        </el-table-column>
        <el-table-column label="多发时段" min-width="122">
          <template #default="{ row }">{{ busiest(row) }}</template>
        </el-table-column>
        <el-table-column label="当前状态" min-width="132">
          <template #default="{ row }">
            {{ row.active_count }} 条尚未恢复
            <p class="analysis-muted">{{ row.unresolved_count }} 条工单未关闭</p>
          </template>
        </el-table-column>
        <el-table-column label="最近报警" min-width="132">
          <template #default="{ row }">{{ when(row.last_opened_at) }}</template>
        </el-table-column>
        <el-table-column label="记录" width="125">
          <template #default="{ row }">
            <el-button link type="primary" @click="openDetails(row)">查看历史</el-button>
          </template>
        </el-table-column>
      </el-table>
      <p v-if="report.total_count" class="analysis-muted">
        统计在所选时段内触发的报警。挂起时长从报警触发算到收到恢复读数，仍在报警的算到统计时刻，其中可能包含设备离线的时间。
      </p>
    </template>
    <el-dialog v-model="dialog" :title="selection ? selection.location + ' · ' + metricNames[selection.metric] + '报警历史' : '报警历史'"
               width="min(860px, 94vw)">
      <template v-if="selection && report">
        <div class="analysis-periods" aria-label="按北京时间划分的报警时段">
          <div v-for="(period, index) in report.periods" :key="period.label" class="analysis-period">
            <span>{{ period.label }} {{ period.hours }}</span>
            <div class="analysis-track" aria-hidden="true">
              <div :style="{ width: (100 * selection.period_counts[index] / Math.max(...selection.period_counts)) + '%' }"></div>
            </div>
            <strong>{{ selection.period_counts[index] }} 次</strong>
          </div>
        </div>
        <el-alert v-if="detailFailure" :title="detailFailure" type="error" :closable="false" />
        <p v-else-if="detailLoading" role="status">正在加载报警历史…</p>
        <template v-else-if="detail">
          <el-table :data="detail.items" empty-text="暂无历史记录">
            <el-table-column label="报警时间" min-width="155">
              <template #default="{ row }">
                {{ when(row.opened_at) }}<p class="analysis-muted">{{ row.device_name }}</p>
              </template>
            </el-table-column>
            <el-table-column label="读数与上限" min-width="125">
              <template #default="{ row }">
                {{ number.format(row.reading) }} / {{ number.format(row.threshold_value) }} {{ units[selection.metric] }}
              </template>
            </el-table-column>
            <el-table-column label="挂起时长" min-width="150">
              <template #default="{ row }">
                {{ duration(row.duration_seconds) }}<p class="analysis-muted">{{ row.recovered_at === null ? '尚未恢复' : '恢复于 ' + when(row.recovered_at) }}</p>
              </template>
            </el-table-column>
            <el-table-column label="处理记录" min-width="210">
              <template #default="{ row }">
                <template v-if="row.resolved_at !== null">
                  {{ row.resolution }}<p class="analysis-muted">{{ row.resolved_by }} · {{ when(row.resolved_at) }}</p>
                </template>
                <span v-else class="analysis-muted">尚无处理记录</span>
                <p v-if="row.closed_at !== null" class="analysis-muted">
                  {{ row.legacy_processed ? '历史已处理' : '已验收关闭' }} · {{ when(row.closed_at) }}
                </p>
                <p v-else-if="row.resolved_at !== null" class="analysis-muted">待验收</p>
              </template>
            </el-table-column>
          </el-table>
          <div v-if="detailOffset || detail.next_offset !== null" class="analysis-page">
            <el-button :disabled="detailOffset === 0" @click="loadDetail(Math.max(0, detailOffset - 20))">上一页</el-button>
            <el-button :disabled="detail.next_offset === null" @click="loadDetail(detail.next_offset ?? 0)">下一页</el-button>
          </div>
        </template>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.analysis { padding: 18px clamp(16px, 4vw, 50px) 32px; display: grid; gap: 16px; }
.analysis-controls { display: flex; flex-wrap: wrap; align-items: end; gap: 12px; }
.analysis-controls label { display: grid; gap: 5px; font-size: 13px; color: #355750; }
.analysis-controls .analysis-check { display: flex; align-items: center; min-height: 34px; }
.analysis-controls select { min-width: 120px; }
.analysis-summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 205px), 1fr)); gap: 12px; }
.analysis-summary > div { padding: 15px; border: 1px solid #dce8e3; border-radius: 10px; background: #f7faf8; display: grid; gap: 5px; }
.analysis-summary span, .analysis-muted { font-size: 13px; color: #5f7771; line-height: 1.6; }
.analysis-summary strong { font-size: 24px; font-variant-numeric: tabular-nums; }
.analysis-summary .analysis-time { font-size: 16px; align-self: center; }
.analysis-periods { display: grid; gap: 8px; padding: 0 0 12px; }
.analysis-period { display: grid; grid-template-columns: 125px minmax(25px, 1fr) 55px; align-items: center; gap: 10px; }
.analysis-track { height: 9px; background: #e7f0ec; border-radius: 8px; overflow: hidden; }
.analysis-track div { height: 100%; background: #08796c; border-radius: 8px; }
.analysis-page { margin-top: 12px; }
</style>
