<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { onMounted, ref } from 'vue'
import { api, json } from './api'
import DeskRecord from './DeskRecord.vue'
import { deskTime } from './deskTime'

const props = defineProps<{admin: boolean; userId: number; sample?: string}>()
const emit = defineEmits<{changed: []}>()
interface Task { reviewer?: string | null; reviewer_id?: number | null; retry_count:number; retry_due:number|null; sample_id:string; task_title:string|null; created_at:string|null; updated_at:string; source_run:string; test_run:string|null; stage:string; owner:string|null; owner_id:number|null; submitted_by:number|null; revision:number}
interface TaskGroup {
  documents: string[]; cause: string; reasons: string[]; owner: string | null
  owner_id: number | null; stage: string
  items: Array<{ sample_id: string; revision: number; task_title: string | null }>
}
const groups = ref<TaskGroup[]>([])
const batch = ref<TaskGroup>()
const batchNote = ref('')
const batchOwner = ref<number>()
interface Event {revision:number; stage:string; actor:string; note:string; created_at:string}
interface Result {sample_id:string; question:string; actual_answer:string; expected_action:string; actual_action:string; cited_count:number; expected_count:number; retrieved_count:number; sample_snapshot:{expected_answer:string}}
interface Candidate { id: number; username: string; reason: string }
interface Brief { candidates?: Candidate[]; assignment_hint?: string; revision:number; original:Result; latest:Result|null; assignment:string; acceptance:string; comparison:string[]; before:{ missing_retrieved:string[]; missing_cited:string[] } }
const brief=ref<Brief|null>(null), seededNote=ref(''), noteEdited=ref(false)
let selection=0
const stages:Record<string,string> = {paused:'纠错待复核',dispatch:'待派工',assigned:'待整改',submitted:'待复测',review:'待验收',closed:'已关单',retired:'样本失效归档'}
const actions:Record<string,string> = {answer:'回答',refuse:'拒答',clarify:'澄清',handoff:'转人工'}
function taskTimeLabel(stage: string) {
  return stage === 'closed' ? '关单时间' : stage === 'retired' ? '归档时间' : '最近更新'
}
const tasks=ref<Task[]>([]), selected=ref<Task>(), events=ref<Event[]>([]), evidence=ref<Result>(), original=ref<Result>()
const users=ref<{id:number;username:string;active:boolean}[]>([]), owner=ref<number>(), note=ref(''), busy=ref(false), error=ref('')
async function select(t:Task) {
  const sequence=++selection
  selected.value=t; note.value=''; seededNote.value=''; noteEdited.value=false; brief.value=null; owner.value=t.owner_id ?? undefined
  events.value=[]; original.value=undefined; evidence.value=undefined
  const [history,summary] = await Promise.all([
    api<Event[]>('/closure/remediations/'+t.sample_id+'/events'),
    props.admin ? api<Brief|null>('/closure/remediations/'+t.sample_id+'/brief') : null])
  if(sequence===selection && selected.value?.sample_id===t.sample_id && selected.value.revision===t.revision) {
    if(summary && summary.revision!==t.revision) { await load(t.sample_id); return }
    events.value=history; original.value=summary?.original; evidence.value=summary?.latest ?? undefined; brief.value=summary
    if(summary && t.stage==='dispatch') seededNote.value=summary.assignment
    if(summary && t.stage==='review') seededNote.value=summary.acceptance
    if(!noteEdited.value) note.value=seededNote.value
  }
}
async function load(id?:string) {
  tasks.value=await api<Task[]>('/closure/remediations')
  groups.value=await api<TaskGroup[]>('/closure/remediations/groups')
  const t=tasks.value.find(t=>t.sample_id===id)
  if(t) await select(t)
  else selected.value=undefined
}
async function act(fn:()=>Promise<void>) {
  if(busy.value)return
  busy.value=true; error.value=''
  try { await fn() } catch(e) { error.value=e instanceof Error?e.message:'操作失败' }
  finally {busy.value=false}
}
function startBatch(group: TaskGroup) {
  batch.value = group
  batchNote.value = ''
  batchOwner.value = undefined
}
async function sendBatch() {
  const group = batch.value
  if (!group) return
  await act(async () => {
    await api('/closure/remediations/batch', json('POST', {
      items: group.items.slice(0, 100).map(({ sample_id, revision }) => ({ sample_id, revision })),
      owner_id: group.stage === 'dispatch' ? batchOwner.value : null, note: batchNote.value.trim(),
    }))
    batch.value = undefined
    emit('changed')
  })
}
async function change(action:string) {
  const t=selected.value
  if(!t)return
  await act(async()=>{
    await api('/closure/remediations/'+t.sample_id+'/'+action,json('POST',{revision:t.revision,note:note.value.trim(),owner_id:owner.value,uses_brief:!!seededNote.value}))
    emit('changed')
  })
}
useLiveRefresh(async () => {
  if (busy.value || batch.value) return
  const snapshot = selected.value
  const updated = await api<Task[]>('/closure/remediations')
  if (busy.value || selected.value !== snapshot) return
  tasks.value = updated
  if (!snapshot) {
    groups.value = await api<TaskGroup[]>('/closure/remediations/groups')
    return
  }
  const current = updated.find(t => t.sample_id === snapshot.sample_id)
  if (!current) { selected.value = undefined; return }
  if (current.revision === snapshot.revision) {
    selected.value = current
    return
  }
  if (['paused','retired'].includes(current.stage) || (!noteEdited.value && owner.value === (snapshot.owner_id ?? undefined))) await select(current)
})
onMounted(()=>act(async()=>{
  if(props.admin) users.value=(await api<typeof users.value>('/admin/users')).filter(u=>u.active)
  await load(props.sample)
}))
</script>
<template>
  <section class="remediation" aria-label="评估整改">
    <p v-if="error" role="alert">{{error}}</p>
    <div class="task-tools">
      <span>北京时间</span>
      <el-button size="small" :disabled="busy" @click="act(()=>load(selected?.sample_id))">刷新任务</el-button>
    </div>
    <section v-if="batch" aria-label="批量整改" class="gap-samples">
      <el-button size="small" @click="batch = undefined; act(() => load())">返回任务</el-button>
      <h3>{{ batch.documents.join('、') }} · {{ batch.cause }}</h3>
      <p>{{ batch.reasons.join('、') }} · 本次处理 {{ Math.min(100, batch.items.length) }} 条</p>
      <details><summary>查看本批样本</summary>
        <ol><li v-for="item in batch.items.slice(0,100)" :key="item.sample_id">{{ item.task_title || item.sample_id.slice(0,8) }}</li></ol>
      </details>
      <label v-if="batch.stage === 'dispatch'">批量整改负责人<select v-model="batchOwner">
        <option v-for="user in users" :key="user.id" :value="user.id">{{ user.username }}</option>
      </select></label>
      <label>批量处理说明<textarea v-model="batchNote" maxlength="1000" rows="3"></textarea></label>
      <el-button type="primary" :disabled="busy || !batchNote.trim() || (batch.stage === 'dispatch' && !batchOwner)"
        @click="sendBatch">{{ batch.stage === 'dispatch' ? '确认批量派工' : '提交并批量复测' }}</el-button>
    </section>
    <template v-else-if="!selected">
      <section v-if="groups.length" aria-label="同类整改" class="gap-samples">
        <strong>同类整改</strong>
        <div v-for="group in groups" :key="group.items[0].sample_id">
          <p>{{ group.documents.join('、') }} · {{ group.cause }} · {{ group.items.length }} 条</p>
          <span>{{ group.reasons.join('、') }} · {{ group.owner || '待派工' }}</span>
          <el-button link type="primary" v-if="group.stage === 'dispatch' || group.owner_id === userId"
            @click="startBatch(group)">{{ group.stage === 'dispatch' ? '批量派工' : '批量提交修复' }}</el-button>
        </div>
      </section>
      <p v-if="!tasks.length && !busy">暂无评估整改任务。</p>
      <ul class="task-list">
        <DeskRecord v-for="t in tasks" :key="t.sample_id" :title="t.task_title || '样本 ' + t.sample_id.slice(0,8)"
          :status="stages[t.stage]" :finished="['closed','retired'].includes(t.stage)">
          <template #meta>
            <span>负责人 {{ t.owner || (t.stage === 'dispatch' ? '待指派' : '未记录') }}</span>
            <span v-if="admin && t.stage === 'review'">独立验收人 {{ t.reviewer || '暂无可用账号' }}</span>
            <span v-if="t.task_title">样本 {{ t.sample_id.slice(0,8) }}</span>
          </template>
          <template #details>
            <div>创建时间 {{ deskTime(t.created_at) }}</div>
            <div>{{ taskTimeLabel(t.stage) }} {{ deskTime(t.updated_at) }}</div>
          </template>
          <template #action><el-button size="small" :disabled="busy" @click="act(()=>select(t))">查看详情</el-button></template>
        </DeskRecord>
      </ul>
    </template>
    <template v-else>
      <el-button size="small" :disabled="busy" @click="act(() => load())">全部任务</el-button>
      <h3>{{stages[selected.stage]}} · {{selected.owner || '待指派'}}</h3>
      <p v-if="admin && selected.stage === 'review'" role="status">
        <template v-if="selected.reviewer">已通知 {{ selected.reviewer }} 独立验收</template>
        <template v-else>暂无独立验收人。请在账号管理中启用其他总管理员，系统将自动重新匹配。</template>
      </p>
      <div v-if="original"><strong>{{original.question}}</strong><p>原评估期望{{actions[original.expected_action]}}，实际{{actions[original.actual_action]}}，引用 {{original.cited_count}} / {{original.expected_count}}。</p>
        <details><summary>查看原回答与期望答案</summary><p>{{original.actual_answer}}</p><p>{{original.sample_snapshot.expected_answer}}</p></details></div>
      <div v-if="evidence"><strong>最近复测</strong><p>实际{{actions[evidence.actual_action]}}，召回 {{evidence.retrieved_count}} / {{evidence.expected_count}}，引用 {{evidence.cited_count}} / {{evidence.expected_count}}。</p><p>{{evidence.actual_answer}}</p><p v-if="evidence.sample_snapshot.expected_answer">期望答案 · {{evidence.sample_snapshot.expected_answer}}</p></div>
      <section v-if="brief?.comparison.length" aria-label="复测前后对照">
        <strong>复测前后对照</strong>
        <ul><li v-for="line in brief.comparison" :key="line">{{line}}</li></ul>
      </section>
      <details v-if="brief && selected.stage==='dispatch' && (brief.before.missing_retrieved.length || brief.before.missing_cited.length)">
        <summary>查看全部缺少的指定证据</summary>
        <p v-for="ref in brief.before.missing_retrieved" :key="'r'+ref">未召回 · {{ref}}</p>
        <p v-for="ref in brief.before.missing_cited" :key="'c'+ref">未引用 · {{ref}}</p>
      </details>
      <ol><li v-for="e in events" :key="e.revision">{{deskTime(e.created_at)}} · {{e.actor}} · {{stages[e.stage]}}<p>{{e.note}}</p></li></ol>
      <p v-if="selected.stage === 'paused'" role="status">员工已更新纠错，旧版整改暂停。复核生成新版后，本单将自动归档。</p>
      <template v-else-if="!['closed','retired'].includes(selected.stage)">
        <section v-if="admin && selected.stage === 'dispatch' && brief" aria-label="推荐负责人">
          <strong>推荐负责人</strong>
          <p v-if="brief.assignment_hint">{{ brief.assignment_hint }}</p>
          <div v-for="person in brief.candidates" :key="person.id">
            <el-button link type="primary" :disabled="busy" @click="owner = person.id">选择 {{ person.username }}</el-button>
            <span>{{ person.reason }}</span>
          </div>
        </section>
        <label v-if="admin && ['dispatch','assigned','submitted'].includes(selected.stage)">整改负责人
          <select v-model="owner"><option v-for="u in users" :key="u.id" :value="u.id">{{u.username}}</option></select>
        </label>
        <label>处理说明<textarea v-model="note" @input="noteEdited=true" maxlength="1000" rows="2" placeholder="填写整改要求、实际修复内容或验收依据"></textarea></label>
        <el-button v-if="admin && ['dispatch','assigned','submitted'].includes(selected.stage)" :disabled="busy || !owner || !note.trim()" @click="change('assign')">指派整改</el-button>
        <el-button v-if="selected.stage==='assigned' && selected.owner_id===userId" :disabled="busy || !note.trim()" @click="change('submit')">提交修复</el-button>
        <p v-if="selected.stage==='submitted' && selected.retry_count" role="status">
          复测服务连续异常 {{ selected.retry_count }} 次，预计 {{ deskTime(selected.retry_due) }} 自动重试。
          <strong v-if="selected.retry_count >= 3">已进入总管理员督办。</strong>
        </p>
        <p v-else-if="selected.stage==='submitted'" role="status">已排入后台，系统将按原提问人的权限复测。</p>
        <el-button v-if="admin && selected.stage==='review' && selected.submitted_by!==userId" :disabled="busy || !note.trim()" @click="change('accept')">验收关单</el-button>
        <el-button v-if="admin && (selected.stage==='submitted' || (selected.stage==='review' && selected.submitted_by!==userId))" :disabled="busy || !note.trim()" @click="change('return')">退回整改</el-button>
        <el-button v-if="admin" :disabled="busy || !note.trim() || (!!seededNote && !noteEdited)" @click="change('retire')">归档失效样本</el-button>
      </template>
    </template>
  </section>
</template>
<style scoped>
.task-tools { display: flex; align-items: center; justify-content: space-between; color: #536b64; font-size: 13px; }
.task-list { list-style: none; padding: 0; margin: 6px 0 0; }
.remediation label{display:block;margin:12px 0}.remediation textarea,.remediation select{display:block;max-width:100%;margin-top:4px}.remediation textarea{width:100%}.remediation ol li{margin:8px 0}.remediation p{overflow-wrap:anywhere}
</style>
