<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { onMounted, onUnmounted, ref, watch } from 'vue'
import { ElAlert } from 'element-plus'
import 'element-plus/es/components/alert/style/css'
import { ApiError, api } from './api'
import EnvironmentWorkOrder from './EnvironmentWorkOrder.vue'
import { orderMetric, orderStates, orderTime, type OrderState, type WorkOrder } from './environmentWorkOrders'

const props = defineProps<{ initialMode: 'live' | 'demo' }>()
const emit = defineEmits<{ 'auth-expired': [] }>()
const mode = ref(props.initialMode)
const state = ref<OrderState | ''>('')
const attention = ref(false)
const offset = ref(0)
const pageSize = 25
const items = ref<WorkOrder[]>([])
const hasMore = ref(false)
const selected = ref<WorkOrder | null>(null)
const failure = ref('')
const loading = ref(false)
let request = 0


async function load(background = false) {
  const id = ++request
  if (!background) loading.value = true
  const query = new URLSearchParams({
    mode: mode.value, offset: String(offset.value), attention: String(attention.value),
  })
  if (state.value) query.set('state', state.value)
  try {
    const result = await api<{ items: WorkOrder[]; has_more: boolean }>('/environment/work-orders?' + query)
    if (id === request) {
      items.value = result.items
      hasMore.value = result.has_more
      failure.value = ''
    }
  } catch (error) {
    if (id === request) {
      if (error instanceof ApiError && error.status === 401) emit('auth-expired')
      failure.value = error instanceof Error ? error.message : '派工队列加载失败'
    }
  } finally {
    if (id === request) loading.value = false
  }
}

watch([mode, state, attention], () => {
  offset.value = 0
  void load()
})

function move(step: number) {
  offset.value += step * pageSize
  void load()
}

useLiveRefresh(async () => { if (!loading.value) await load(true) }, 3000)
onMounted(() => {
  void load()

})
onUnmounted(() => {
  request++

})
</script>

<template>
  <section class="dispatch" aria-label="报警工单">
    <div class="dispatch-toolbar">
      <el-select v-model="mode" aria-label="工单数据来源">
        <el-option label="真实采集" value="live" />
        <el-option label="模拟数据" value="demo" />
      </el-select>
      <el-select v-model="state" aria-label="工单状态">
        <el-option label="全部状态" value="" />
        <el-option v-for="(label, key) in orderStates" :key="key" :label="label" :value="key" />
      </el-select>
      <label><input v-model="attention" type="checkbox"> 只看需跟进</label>
      <el-button :disabled="loading" @click="load()">刷新队列</el-button>
    </div>
    <el-alert v-if="failure" :title="failure" type="error" :closable="false" />
    <p v-if="loading" role="status">正在加载工单…</p>
    <el-table :data="items" empty-text="当前筛选下暂无工单">
      <el-table-column label="点位 / 报警" min-width="175">
        <template #default="{ row }">
          <strong>{{ row.device_name }} · {{ orderMetric[row.metric as WorkOrder['metric']] }}</strong>
          <div>{{ row.location }} · {{ orderTime(row.opened_at) }}</div>
        </template>
      </el-table-column>
      <el-table-column label="状态" min-width="150">
        <template #default="{ row }">
          <el-tag>{{ orderStates[row.state as OrderState] }}</el-tag>
          <el-tag v-if="row.overdue" type="danger">已超时</el-tag>
          <div>{{ row.recovered_at === null ? '环境仍异常' : '环境已恢复' }}</div>
        </template>
      </el-table-column>
      <el-table-column label="维修负责人" min-width="150">
        <template #default="{ row }">
          {{ row.owner || '待分派' }}<span v-if="row.owner_unavailable">（账号不可用）</span>
        </template>
      </el-table-column>
      <el-table-column label="当前环节期限" min-width="155">
        <template #default="{ row }">{{ row.deadline_at ? orderTime(row.deadline_at) : '—' }}</template>
      </el-table-column>
      <el-table-column label="操作" width="112">
        <template #default="{ row }"><el-button link type="primary" @click="selected = row">查看工单</el-button></template>
      </el-table-column>
    </el-table>
    <nav v-if="offset || hasMore" class="dispatch-toolbar" aria-label="工单分页">
      <el-button :disabled="!offset || loading" @click="move(-1)">上一页</el-button>
      <el-button :disabled="!hasMore || loading" @click="move(1)">下一页</el-button>
    </nav>
    <EnvironmentWorkOrder :alarm="selected" @close="selected = null" @changed="load()" @auth-expired="emit('auth-expired')" />
  </section>
</template>

<style scoped>
.dispatch { display: grid; gap: 12px; margin: 0 clamp(16px, 3vw, 36px) 30px; }
.dispatch-toolbar { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
.dispatch-toolbar :deep(.el-select) { width: min(154px, 42vw); }
.dispatch-toolbar :deep(.el-button + .el-button) { margin-left: 0; }
</style>
