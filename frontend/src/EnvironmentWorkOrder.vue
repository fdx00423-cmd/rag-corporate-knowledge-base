<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { computed, ref, useId, watch } from 'vue'
import { ElAlert, ElMessage } from 'element-plus'
import 'element-plus/es/components/alert/style/css'
import { ApiError, api, json } from './api'
import { orderActions, orderMetric, orderStateLabel, orderTime, orderUnit, orderUrl,
  type AlarmTarget, type OrderAction, type WorkOrderDetail, type WorkOrderOwner } from './environmentWorkOrders'

const props = defineProps<{ alarm: AlarmTarget | null }>()
const emit = defineEmits<{ close: []; changed: []; 'auth-expired': [] }>()
const order = ref<WorkOrderDetail>()
const owners = ref<WorkOrderOwner[]>([])
const loading = ref(false)
const saving = ref(false)
const error = ref('')
const action = ref<OrderAction>()
const formId = useId()
const ownerId = ref<number>()
const note = ref('')
const handoffNote = ref('')
const cause = ref('')
const knowledge = ref('')
let request = 0
const eventNames = { ...orderActions, auto_assign: '系统分派', queue: '进入派工队列' }
const rework = computed(() => order.value?.actions.includes('handoff_department'))
const reworkForm = computed(() => rework.value && (action.value === 'submit' || action.value === 'handoff_department'))
const latestReturn = computed(() => {
  const last = order.value?.events.at(-1)
  return last?.action === 'return' ? last : undefined
})
const title = computed(() => reworkForm.value ? '处理返修' : action.value ? orderActions[action.value] : '报警工单')
const options = computed(() => action.value === 'handoff_department'
  ? order.value?.department_managers ?? [] : owners.value.filter(owner => owner.id !== order.value?.owner_id))
const valid = computed(() =>
  action.value === 'handoff_department' ? options.value.some(person => person.id === ownerId.value) : action.value === 'accept' || action.value === 'verify' || (
    !!note.value.trim() && (action.value !== 'assign' || !!ownerId.value) &&
    (action.value !== 'submit' || !!cause.value.trim())
  )
)

function errorText(reason: unknown) {
  if (reason instanceof ApiError && reason.status === 401) emit('auth-expired')
  return reason instanceof Error ? reason.message : '操作失败，请重试'
}

async function load() {
  const target = props.alarm
  if (!target) return
  const id = ++request
  loading.value = true
  error.value = ''
  try {
    const result = await api<WorkOrderDetail>(orderUrl(target))
    if (id === request) order.value = result
  } catch (reason) {
    if (id === request) error.value = errorText(reason)
  } finally {
    if (id === request) loading.value = false
  }
}

watch(() => props.alarm, (alarm) => {
  request++
  order.value = undefined
  action.value = undefined
  error.value = ''
  if (alarm) void load()
}, { immediate: true })

useLiveRefresh(async () => {
  const target = props.alarm
  if (!target || saving.value || loading.value || action.value) return
  const current = order.value
  try {
    const fresh = await api<WorkOrderDetail>(orderUrl(target))
    if (props.alarm === target && order.value === current && !saving.value && !action.value) {
      order.value = fresh
      error.value = ''
    }
  } catch (reason) {
    if (props.alarm === target && reason instanceof ApiError && [401,403,404].includes(reason.status)) {
      order.value = undefined
      error.value = errorText(reason)
    }
  }
}, 2500)

async function choose(next: OrderAction) {
  error.value = ''
  ownerId.value = undefined
  note.value = ''
  handoffNote.value = ''
  cause.value = ''
  knowledge.value = 'review'
  action.value = next
  const managers = order.value?.department_managers
  if (next === 'submit' && managers?.length === 1) ownerId.value = managers[0].id
  if (next !== 'assign') return
  const id = request
  owners.value = []
  loading.value = true
  try {
    const result = await api<WorkOrderOwner[]>('/environment/notification-owners')
    if (id === request) owners.value = result
  } catch (reason) {
    if (id === request) error.value = errorText(reason)
  } finally {
    if (id === request) loading.value = false
  }
}

async function submit() {
  const current = order.value
  if (!current || !action.value || !valid.value || saving.value || loading.value) return
  const id = request
  saving.value = true
  error.value = ''
  try {
    const updated = await api<WorkOrderDetail>(orderUrl(current), json('PATCH', {
      action: action.value,
      knowledge: action.value === 'verify' ? knowledge.value : undefined,
      revision: current.revision,
      owner_id: action.value === 'assign' || action.value === 'handoff_department' ? ownerId.value : undefined,
      note: (action.value === 'handoff_department' ? handoffNote.value : note.value).trim() || undefined,
      cause: action.value === 'submit' ? cause.value.trim() : undefined,
    }))
    if (id === request) {
      order.value = updated
      action.value = undefined
      const handedOff = updated.events.at(-1)?.action === 'handoff_department'
      ElMessage.success(handedOff ? '工单已交给本部门管理员 ' + updated.owner : '工单已更新')
      emit('changed')
      emit('close')
    }
  } catch (reason) {
    if (id === request) {
      const message = errorText(reason)
      if (reason instanceof ApiError && reason.status === 409) {
        await load()
        if (props.alarm?.id !== current.id) return
        if (action.value && !order.value?.actions.includes(action.value)) action.value = undefined
      }
      error.value = message
    }
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <el-dialog append-to-body align-center class="alarm-order-dialog" :model-value="!!alarm" :title="title" width="min(700px, 96vw)"
    :close-on-click-modal="!saving" :close-on-press-escape="!saving" :show-close="!saving" @close="emit('close')">
    <div class="work-order">
      <el-alert v-if="error" :title="error" type="error" :closable="false" />
      <p v-if="loading && !order" role="status">正在加载工单…</p>
      <template v-if="order">
        <section class="order-summary" aria-label="工单概况">
          <div class="work-order-meta summary-heading">
          <strong>{{ order.device_name }} · {{ orderMetric[order.metric] }}</strong>
          <el-tag>{{ orderStateLabel(order.state, order.events.at(-1)?.action) }}</el-tag>
          <el-tag v-if="order.mode === 'demo'" type="info">模拟报警</el-tag>
          <el-tag v-if="order.overdue" type="danger">已超时</el-tag>
          </div>
          <dl class="order-facts">
            <div><dt>监测点位</dt><dd>{{ order.location }}</dd></div>
            <div><dt>报警读数 / 上限</dt><dd>{{ order.reading }} / {{ order.threshold_value }} {{ orderUnit[order.metric] }}</dd></div>
            <div><dt>维修负责人</dt><dd>{{ order.owner || '未分派' }}<span v-if="order.owner_unavailable">（账号不可用）</span></dd></div>
            <div><dt>环境状态</dt><dd>{{ order.recovered_at === null ? '环境仍异常' : '已收到恢复读数' }}</dd></div>
            <div v-if="order.deadline_at"><dt>当前环节期限</dt><dd>{{ orderTime(order.deadline_at) }}</dd></div>
            <div v-if="order.proof"><dt>验收读数</dt><dd>{{ order.proof.value }} {{ orderUnit[order.metric] }} · {{ orderTime(order.proof.received_at) }}</dd></div>
          </dl>
        </section>
        <div v-if="latestReturn?.note" class="return-reason">
          <strong>退回原因</strong><p>{{ latestReturn.note }}</p>
        </div>
        <el-alert v-if="order.verification_block" :title="order.verification_block" type="warning" :closable="false" />

        <form v-if="action" :id="formId" class="order-form" @submit.prevent="submit">
          <label v-if="reworkForm">返修处理方式
            <select v-model="action" :disabled="saving">
              <option value="submit">继续维修并提交结果</option>
              <option value="handoff_department" :disabled="!order.department_managers?.length">返回本部门管理员</option>
            </select>
          </label>
          <label v-if="action === 'assign' || action === 'handoff_department'">{{ action === 'assign' ? '维修负责人' : '接收工单的部门管理员' }}
            <el-select v-model="ownerId" :aria-label="action === 'assign' ? '维修负责人' : '接收工单的部门管理员'" filterable placeholder="选择接收人" :loading="loading" :disabled="saving">
              <el-option v-for="person in options" :key="person.id" :value="person.id"
                :label="person.username + (person.department ? ' · ' + person.department : '')" />
            </el-select>
          </label>
          <label v-if="action === 'verify'">知识处理建议<select v-model="knowledge"><option value="review">结单后复核</option><option value="publish">建议补充知识</option><option value="existing">已有资料覆盖</option><option value="individual">仅适用本次</option></select></label>
          <label v-if="action === 'submit'">故障原因
            <el-input v-model="cause" aria-label="故障原因" maxlength="300" :disabled="saving" />
          </label>
          <label v-if="action === 'handoff_department'">返还说明（选填）
            <el-input v-model="handoffNote" aria-label="返还说明" type="textarea" :rows="3" maxlength="500" show-word-limit :disabled="saving" />
          </label>
          <label v-else-if="action !== 'accept'">{{ action === 'submit' ? '维修措施及结果' : action === 'verify' ? '验收备注（选填）' : '操作说明' }}
            <el-input v-model="note" :aria-label="action === 'submit' ? '维修措施及结果' : '操作说明'"
              type="textarea" :rows="3" maxlength="500" show-word-limit :disabled="saving" />
          </label>
          <p v-else>确认后将记录接单时间，工单进入维修中。</p>
        </form>
        <div v-else class="work-order-meta">
          <el-button v-for="item in order.actions.filter(a => a !== 'handoff_department')" :key="item" :type="item === 'return' ? 'warning' : 'primary'"
            :disabled="loading || (item === 'verify' && !!order.verification_block)" @click="choose(item)">
            {{ item === 'assign' ? (order.owner_id ? '转派' : '派工') : item === 'submit' && rework ? '处理返修' : orderActions[item] }}
          </el-button>
          <el-button :disabled="loading" @click="load">刷新工单</el-button>
        </div>

        <p v-if="order.actions.includes('handoff_department') && !order.department_managers?.length">本部门暂无可接收工单的管理员，可继续提交维修结果或联系总管理员转派。</p>
        <details :key="order.id" class="order-history">
          <summary>处理记录 <span>{{ order.events.length + 1 }} 条</span></summary>
        <ol class="order-events">
          <li><div class="event-heading"><strong>触发报警</strong><time>{{ orderTime(order.opened_at) }}</time></div></li>
          <li v-for="item in order.events" :key="item.revision">
            <div class="event-heading"><strong>{{ eventNames[item.action] }} · {{ item.actor }}</strong><time>{{ orderTime(item.happened_at) }}</time></div>
            <div v-if="item.owner">负责人 {{ item.owner }}</div>
            <div v-if="item.cause">原因 {{ item.cause }}</div>
            <div v-if="item.note">{{ item.note }}</div>
            <div v-if="item.measured_at !== null">验收读数 {{ item.measured_value }} {{ orderUnit[order.metric] }} · {{ orderTime(item.measured_at) }}</div>
          </li>
        </ol>
        <p v-if="order.recovered_at !== null">传感器恢复时间 {{ orderTime(order.recovered_at) }}</p>
        <p v-if="order.state === 'legacy_processed' && order.resolution">历史处置记录　{{ order.resolution }}</p>
        </details>
      </template>
      <el-button v-else-if="!loading" @click="load">重新读取</el-button>
    </div>
    <template v-if="action && order" #footer>
      <div class="order-footer">
        <el-button :disabled="saving" @click="action = undefined; error = ''">取消</el-button>
        <el-button :form="formId" native-type="submit" type="primary" :loading="saving" :disabled="!valid || loading">确认{{ orderActions[action] }}</el-button>
      </div>
    </template>
  </el-dialog>
</template>

<style scoped>
:global(.alarm-order-dialog.el-dialog) {
  display: flex; flex-direction: column; max-height: calc(100dvh - 24px);
  padding: 0; overflow: hidden; border-radius: 14px;
}
:global(.alarm-order-dialog > .el-dialog__header) {
  flex: none; margin: 0; padding: 16px 48px 14px 22px; border-bottom: 1px solid #dce8e3;
}
:global(.alarm-order-dialog .el-dialog__title) { color: #193c36; font-weight: 700; }
:global(.alarm-order-dialog > .el-dialog__body) { min-height: 0; padding: 16px 22px; overflow-y: auto; overscroll-behavior: contain; }
:global(.alarm-order-dialog > .el-dialog__footer) { flex: none; padding: 12px 22px; border-top: 1px solid #dce8e3; }
.work-order { display: grid; gap: 14px; min-width: 0; overflow-wrap: anywhere; }
.order-summary { padding: 14px 16px; border-radius: 10px; background: #f2f7f4; }
.summary-heading strong { font-size: 16px; color: #21463e; }
.order-facts { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px 16px; margin: 12px 0 0; }
.order-facts dt, .event-heading time, .order-history summary span { color: #586f68; font-size: 12px; }
.order-facts dd { margin: 3px 0 0; color: #253f39; font-variant-numeric: tabular-nums; }
.return-reason { display: flex; align-items: baseline; gap: 10px; padding: 10px 14px; background: #fff7e9; color: #71481e; border-radius: 8px; }
.return-reason strong { flex: none; }
.return-reason p, .order-events li > div { white-space: pre-wrap; }
.order-form, .order-form label { display: grid; gap: 6px; min-width: 0; }
.order-form { gap: 14px; }
.order-form label { color: #304e46; font-weight: 600; }
.order-form select {
  width: 100%; min-height: 38px; padding: 5px 10px; border: 1px solid #bccfc6;
  border-radius: 8px; background: white; color: #233f38; font: inherit; font-weight: 400;
}
.order-form select:focus-visible, .order-history summary:focus-visible { outline: 2px solid #08796c; outline-offset: 2px; }
.order-form :deep(.el-input__wrapper), .order-form :deep(.el-select__wrapper) { min-height: 38px; }
.order-form :deep(.el-textarea__inner) { font-weight: 400; line-height: 1.6; }
.order-footer { display: flex; align-items: center; justify-content: flex-end; gap: 8px; }
.order-footer :deep(.el-button) { margin: 0; }
.work-order-meta { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.work-order-meta :deep(.el-button + .el-button) { margin-left: 0; }
.order-history { border-top: 1px solid #dce8e3; padding-top: 10px; }
.order-history summary { color: #33574e; font-weight: 650; cursor: pointer; padding: 4px 0; }
.order-history summary span { margin-left: 4px; font-weight: 400; }
.order-events { list-style: none; padding: 0 0 0 12px; margin: 14px 0 6px 4px; border-left: 2px solid #d6e6df; }
.order-events li { position: relative; padding: 0 0 14px 4px; line-height: 1.55; }
.order-events li::before { content: ''; position: absolute; left: -17px; top: 6px; width: 8px; height: 8px; border-radius: 50%; background: #589084; }
.event-heading { display: flex; justify-content: space-between; align-items: baseline; gap: 4px 12px; flex-wrap: wrap; }
.event-heading strong { color: #2d4942; }
@media (max-width: 600px) {
  :global(.alarm-order-dialog > .el-dialog__header), :global(.alarm-order-dialog > .el-dialog__body),
  :global(.alarm-order-dialog > .el-dialog__footer) { padding-inline: 14px; }
  .order-summary { padding: 12px; }
  .order-facts { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
</style>
