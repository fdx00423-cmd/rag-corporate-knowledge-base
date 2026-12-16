<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { api, json, type Knowledge } from './api'
import DomainEditor from './DomainEditor.vue'
import GovernanceCenter from './GovernanceCenter.vue'
import ReasoningAgent from './ReasoningAgent.vue'
import BusinessEvaluation from './BusinessEvaluation.vue'
import type { Repair } from './domainForm'
import DecisionTrace from './DecisionTrace.vue'
import type { Condition } from './ConditionTrace.vue'

type Field = { kind:string; unit?:string; choices?:string[]; required?:boolean }
type Rule = {
  kind?:'table'; fields?:Record<string,Field>; rules?:unknown[]
  rule_id:string; subject:string; department:string; bound:string; number:string; unit:string; quote:string
  blocked:string; filename:string; location:string; version:number; steps:string[]
}
type Plan = Rule & { case_ref:string; actual:string; breach:boolean; outcome:string; difference:string
  status?:string; inputs?:Record<string,string|boolean>; missing?:string[]; matched?:string[]; scope_trace?:Condition
  trace?:{name:string; priority:number; effect:string; condition:Condition}[] }
type Task = { id:string; plan:Plan; state:string; revision:number; history:{ actor:string; at:string; state:string; note:string
  verification?:{outcome:string;version:number;rules:string[]} }[] }
type Work = { dispatchable?:boolean; rules:Rule[]; items:Task[]; more:boolean; limit:number; warning?:string; model_revision:number }
const props = defineProps<{ admin:boolean; manager?:boolean; books:Knowledge[]; initial?:string; ruleId?:string; taskId?:string; initialActual?:string }>()
const books = computed(() => props.books.filter(b => !b.deleting))
const base = ref(books.value.find(b => b.id===props.initial)?.id || books.value[0]?.id || '')
const work = ref<Work>()
const reviewer = computed(() => props.admin || props.manager)
const modeling = computed(() => props.admin || books.value.some(b=>b.id===base.value && b.visibility==='department'))
const panels = computed(() => ({
  ...(work.value?.dispatchable || props.admin ? {rules:'制度判断'} : {}),
  ...(modeling.value ? {model:'空间建模',evaluation:'业务评测',governance:'本体治理',agent:'自主推理'} : {}),
  queue:'执行记录',
}))
const offset = ref(0)
const selected = ref(props.ruleId ?? '')
const refNo = ref('')
const actual = ref(props.initialActual ?? '')
const inputs = ref<Record<string,string|boolean>>({})
const editorOpened = ref(false)
const editor = ref<InstanceType<typeof DomainEditor>>()
const repair = ref<Repair>()
const editorKey = ref(0)
const toolKey = ref(0)
const evaluationOpened = ref(false)
const note = ref('')
const opened = ref('')
const busy = ref(false)
const error = ref('')
const message = ref('')
const preview = ref<{plan:Plan; confirmation:string|null}>()
const panel = ref(props.admin && !props.taskId ? 'rules' : 'queue')
const labels:Record<string,string> = { assigned:'待处理', returned:'已退回', submitted:'待验收', closed:'已完成', cancelled:'已撤销' }
const rule = computed(() => work.value?.rules.find(r => r.rule_id===selected.value))
const valid = computed(() => rule.value && !rule.value.blocked && /^[\w.\-\u4e00-\u9fff]{1,60}$/.test(refNo.value.trim()) &&
  (rule.value.kind==='table' || /^(?:0|[1-9]\d{0,10})(?:\.\d{1,4})?$/.test(actual.value.trim())))
const params = () => ({ kb_id:base.value, rule_id:selected.value, case_ref:refNo.value.trim(),
  ...(rule.value?.kind==='table' ? {inputs:Object.fromEntries(Object.entries(inputs.value).filter(([,v])=>v!==''))}
    : {actual:actual.value.trim()}) })
function resetInputs() {
  inputs.value=Object.fromEntries(Object.keys(rule.value?.fields ?? {}).map(name=>[name,'']))
}
watch(selected,resetInputs,{flush:'sync'})
watch([selected,refNo,actual,inputs],() => { preview.value=undefined; error.value=''; message.value='' }, {flush:'sync',deep:true})

async function run(action:()=>Promise<void>) {
  if (busy.value) return
  busy.value=true; error.value=''; message.value=''
  try { await action() }
  catch (e) { preview.value=undefined; error.value=e instanceof Error ? e.message : '请求失败，请刷新' }
  finally { busy.value=false }
}
async function refresh(start=0) {
  preview.value=undefined
  opened.value=''; note.value=''
  work.value=undefined
  if (!base.value) return
  const task = props.initial===base.value ? props.taskId : ''
  const data=await api<Work>('/ontology/work?kb_id='+encodeURIComponent(base.value)+'&offset='+start+(task?'&task_id='+task:''))
  if (task && data.items.length) opened.value = task
  offset.value=start
  work.value=data
  if (!data.rules.some(r=>r.rule_id===selected.value)) {
    if (selected.value && props.ruleId === selected.value && base.value === props.initial) {
      error.value='原关系对应的规则已撤下、已过期或暂不可执行，请返回对象页刷新。'
      return
    }
    selected.value=(data.rules.find(r=>!r.blocked) || data.rules[0])?.rule_id || ''
  }
}
function switchBase() {
  refNo.value=actual.value=selected.value=''
  repair.value=undefined
  panel.value=props.admin?'rules':'queue'
  editorOpened.value=evaluationOpened.value=false
  void run(()=>refresh())
}
function stage(batch:Repair) {
  if(editor.value?.changed || editor.value?.busy){
    error.value='空间建模中有未保存的编辑或未完成的操作，请先处理后再载入建议。'
    return
  }
  error.value=''
  repair.value=batch
  editorKey.value++
  editorOpened.value=true
  panel.value='model'
}
function openPanel(to:string){
  if(to==='model')editorOpened.value=true
  if(to==='evaluation')evaluationOpened.value=true
  message.value=''
  error.value=''
  panel.value=to
}
function published(subject?:string) {
  repair.value=undefined
  void run(async()=>{
    refNo.value=actual.value=''
    inputs.value={}
    await refresh()
    const table=work.value?.rules.find(r=>r.kind==='table' && r.subject===subject)
    if (table) selected.value=table.rule_id
    resetInputs()
    panel.value='rules'
    message.value='模型已发布。可在业务对象页按名称和别名查询。'
  })
}
function assess() {
  if (!valid.value) return
  void run(async()=>{
    preview.value=await api('/ontology/preview',json('POST',params()))
  })
}
function handoff(id:string,revision:number,values:Record<string,string|boolean>) {
  void run(async()=>{
    await refresh()
    if(work.value?.model_revision!==revision || !work.value.rules.some(r=>r.rule_id===id && !r.blocked)){
      throw Error('依据或模型已变化，请重新推理。')
    }
    selected.value=id
    refNo.value=actual.value=''
    resetInputs()
    inputs.value={...inputs.value,...values}
    panel.value='rules'
    message.value='已带入推理输入。请核对条件，填写业务单号并预览，确认后才会派发。'
  })
}
function dispatch() {
  const token=preview.value?.confirmation
  if (!token) return
  void run(async()=>{
    const result=await api<{ id:string; reused:boolean }>('/ontology/dispatch',json('POST',{...params(),confirmation:token}))
    refNo.value=actual.value=''
    resetInputs()
    panel.value='queue'
    await refresh()
    opened.value=result.id
    message.value=result.reused?'该单号已有任务，未重复派发。':'已派发到责任部门，处理记录将显示在下方。'
  })
}
function toggle(task:Task) {
  opened.value=opened.value===task.id?'':task.id
  note.value=''; error.value=''; message.value=''
}
function transition(task:Task, action:string) {
  if (!note.value.trim()) return
  void run(async()=>{
    const result=await api<{state:string}>('/ontology/tasks/'+task.id+'?kb_id='+encodeURIComponent(base.value),
      json('PATCH',{revision:task.revision,action,note:note.value.trim()}))
    await refresh(offset.value)
    opened.value=task.id
    message.value=task.plan.case_ref+' · '+labels[result.state]
  })
}
onMounted(()=>run(()=>refresh()))
</script>

<template>
  <section class="decisions" :aria-busy="busy">
    <div class="toolbar">
      <select v-model="base" aria-label="决策知识库" :disabled="busy || !!taskId" @change="switchBase">
        <option v-for="book in books" :key="book.id" :value="book.id">{{ book.name }}</option>
      </select>
      <button :disabled="busy" @click="toolKey++;run(()=>refresh(offset))">刷新</button>
      <nav v-if="!taskId">
        <button v-for="(label,key) in panels"
          :key="key" :disabled="busy" :aria-pressed="panel===key" @click="openPanel(key)">{{label}}</button>
      </nav>
    </div>
    <p v-if="error" role="alert" class="warning">{{ error }}</p>
    <p v-if="message" role="status" class="success">{{ message }}</p>
    <p v-if="!base">暂无可用知识库。</p>
    <p v-if="busy" role="status">正在核对业务记录…</p>
    <p v-if="!modeling && base && !taskId">部门建模和评测请切换至部门专属空间。负责人可在部门自治工作台创建空间。</p>
    <template v-if="modeling && base && !taskId">
      <DomainEditor v-if="editorOpened" v-show="panel==='model'" ref="editor" :key="base+':'+editorKey" :base="base"
        :departmental="!admin" @pending="message='模型已提交，请在部门自治工作台跟踪审核进度。'" :repair="repair" :space-name="books.find(b=>b.id===base)?.name ?? ''" @published="published" />
      <BusinessEvaluation :departmental="!admin" v-if="evaluationOpened" v-show="panel==='evaluation'" :key="base" :base="base"
        :active="panel==='evaluation'" @governance="openPanel('governance')" />
      <GovernanceCenter :departmental="!admin" v-if="panel==='governance'" :key="base+':'+toolKey" :base="base" @stage="stage" @open="openPanel"
        :editing="editor?.changed || editor?.busy || false" @restored="editorKey++;repair=undefined;published()" />
      <ReasoningAgent v-if="panel==='agent'" :key="base+':'+toolKey" :base="base"
        :tables="work?.rules.filter(r=>r.kind==='table')" @handoff="handoff" />
    </template>
    <template v-if="work">
      <template v-if="panel==='rules' && (admin || work.dispatchable)">
        <p v-if="work.warning" class="warning">{{ work.warning }}</p>
        <div v-else-if="!rule && !error" class="empty">
          <strong>未找到可判断的制度条款</strong>
          <p>可从「空间建模」配置多条件判断，也可上传单独成段的限值条款。</p>
          <p>格式示例　差旅住宿费上限为500元，由财务部复核。</p>
        </div>
        <div v-else-if="rule" class="grid">
          <div class="rulelist">
            <small>已识别 {{ work.rules.length }} 条规则</small>
            <button v-for="r in work.rules" :key="r.rule_id" :aria-pressed="r.rule_id===selected" :disabled="busy"
              @click="selected=r.rule_id;actual=''">
              <b>{{ r.subject }}</b>
              <span v-if="r.kind==='table'">{{ r.department }} · 决策表 · {{ r.rules?.length }} 条规则</span>
              <span v-else>{{ r.department }} · {{ r.bound }} {{ r.number }} {{ r.unit }}</span>
              <span v-if="r.blocked" class="danger">暂不可执行</span>
            </button>
          </div>
          <article>
            <small>制度依据 · {{ rule.filename }} · 版本 {{ rule.version }} · {{ rule.location || '位置待核对' }}</small>
            <blockquote>{{ rule.quote || '无法核验原文' }}</blockquote>
            <p v-if="rule.blocked" class="warning">{{ rule.blocked }}</p>
            <form v-else @submit.prevent="assess">
              <div class="fields">
                <label>业务单号<input v-model="refNo" placeholder="如 BX-001" maxlength="60" :disabled="busy" required /></label>
                <template v-if="rule.kind==='table'">
                  <label v-for="(spec,name) in rule.fields" :key="name">
                    {{name}}{{spec.unit?'（'+spec.unit+'）':''}}{{spec.required?' *':''}}
                    <select v-if="spec.kind==='boolean' || spec.kind==='ref' || spec.choices?.length"
                      v-model="inputs[name]" :aria-label="String(name)" :disabled="busy">
                      <option value="">未知</option>
                      <template v-if="spec.kind==='boolean'">
                        <option :value="true">是</option><option :value="false">否</option>
                      </template>
                      <option v-for="v in spec.choices" :key="v" :value="v">{{v}}</option>
                    </select>
                    <input v-else v-model="inputs[name]" :aria-label="String(name)" :disabled="busy" maxlength="120"
                      :type="spec.kind==='date'?'date':'text'" :inputmode="spec.kind==='text'?'text':'decimal'"
                      :placeholder="spec.kind==='integer'?'整数':'未知'" />
                  </label>
                </template>
                <label v-else>实际值（{{ rule.unit }}）<input v-model="actual" inputmode="decimal" placeholder="输入非负数" :disabled="busy" required /></label>
              </div>
              <small v-if="rule.kind==='table'">* 为必填项。未填写的条件按未知处理。数值最多 4 位小数。</small>
              <small v-else>单号使用汉字、字母、数字、点、下划线或短横线。实际值最多 4 位小数。</small>
              <button class="primary" type="submit" :disabled="busy || !valid">预览判断</button>
            </form>
            <section v-if="preview" :class="preview.plan.breach || (preview.plan.status && preview.plan.status!=='exempt')?'warning':'success'" aria-live="polite">
              <h3>{{ preview.plan.outcome }}<span v-if="preview.plan.breach && !preview.plan.trace"> {{ preview.plan.difference }} {{ rule.unit }}</span></h3>
              <DecisionTrace v-if="preview.plan.trace" :plan="preview.plan" />
              <p v-else>{{ preview.plan.case_ref }} · 实际 {{ preview.plan.actual }} {{ rule.unit }} · {{ rule.bound }} {{ rule.number }} {{ rule.unit }}</p>
              <template v-if="preview.confirmation">
                <p>{{ rule.steps.join(' → ') }} → {{ rule.department }}</p>
                <p>确认后，责任部门管理员会收到核查任务。派发不代表审批通过。</p>
                <button type="button" class="primary" :disabled="busy" @click="dispatch">确认派发至{{ rule.department }}</button>
              </template>
              <p v-else-if="preview.plan.trace">本次判断不产生派单，不能据此认定整体合规。</p>
              <p v-else>本条规则无需派发核查任务。</p>
            </section>
          </article>
        </div>
      </template>
      <template v-else-if="panel==='queue'">
        <p v-if="!work.items.length" class="empty">当前知识库暂无可见任务。</p>
        <section v-for="task in work.items" :key="task.id" class="record">
          <button class="summary" :aria-expanded="task.id===opened" :disabled="busy" @click="toggle(task)">
            <b>{{task.plan.case_ref}} · {{task.plan.subject}}</b>
            <span>{{task.plan.department}}</span><strong>{{labels[task.state]}} {{task.id===opened?'−':'＋'}}</strong>
          </button>
          <div v-if="task.id===opened" class="detail">
            <DecisionTrace v-if="task.plan.trace" :plan="task.plan" />
            <p v-else>{{task.plan.outcome}} {{task.plan.difference}} {{task.plan.unit}} · 实际 {{task.plan.actual}} {{task.plan.unit}}</p>
            <blockquote>{{task.plan.quote}}<small>{{task.plan.filename}} · 版本 {{task.plan.version}} · {{task.plan.location}}</small></blockquote>
            <ol>
              <li v-for="(item,i) in task.history" :key="i">
                <b>{{labels[item.state]}}</b> · {{item.actor}} · {{new Date(item.at).toLocaleString('zh-CN')}}
                <p>{{item.note}}</p>
                <p v-if="item.verification">验收时复算一致 · 依据 v{{item.verification.version}} · {{item.verification.outcome}} {{item.verification.rules.join('、')}}</p>
              </li>
            </ol>
            <template v-if="!['closed','cancelled'].includes(task.state) && (reviewer || task.state!=='submitted')">
              <textarea v-model="note" :disabled="busy" maxlength="800" rows="2" aria-label="办理说明"
                :placeholder="reviewer?'填写验收结论、退回或撤销原因':'填写处理结果与复核依据'"></textarea>
              <div class="actions">
                <button v-if="!reviewer" class="primary" :disabled="busy || !note.trim()" @click="transition(task,'submit')">提交处理结果</button>
                <template v-else>
                  <template v-if="task.state==='submitted'">
                    <button class="primary" :disabled="busy || !note.trim()" @click="transition(task,'accept')">验收完成</button>
                    <button :disabled="busy || !note.trim()" @click="transition(task,'return')">退回补充</button>
                  </template>
                  <button class="danger" :disabled="busy || !note.trim()" @click="transition(task,'cancel')">撤销任务</button>
                </template>
              </div>
            </template>
          </div>
        </section>
        <div class="actions" v-if="offset || work.more">
          <button :disabled="busy || !offset" @click="run(()=>refresh(offset-(work?.limit || 0)))">上一页</button>
          <button :disabled="busy || !work.more" @click="run(()=>refresh(offset+(work?.limit || 0)))">下一页</button>
        </div>
      </template>
    </template>
  </section>
</template>

<style scoped>
.decisions { color:#203c3b; font-size:14px; line-height:1.6; overflow-wrap:anywhere }
.toolbar,.actions,nav,.summary { display:flex; gap:10px; align-items:center; flex-wrap:wrap }
nav {margin-left:auto; gap:4px}
.toolbar { margin-bottom:18px }
button,select,input,textarea { font:inherit; border-radius:7px; border:1px solid #cbded7; background:#fff; color:inherit; padding:8px 12px; min-width:0; max-width:100% }
select { width:min(240px,100%) }
button { cursor:pointer; font-weight:550 }
button:hover:enabled,button[aria-pressed=true] { color:#006b5e; background:#e8f6ef; border-color:#70af9f }
button.primary { color:white; background:#08796c; border-color:#08796c }
button.primary:hover:enabled { background:#075b51; color:#fff }
button:disabled { opacity:.55; cursor:default }
.grid { display:grid; grid-template-columns:minmax(160px,30%) minmax(0,1fr); gap:22px }
.rulelist { display:flex; flex-direction:column; gap:7px; max-height:52vh; overflow:auto }
.rulelist button { text-align:left; width:100% }
.rulelist span,small { display:block; font-size:12px; font-weight:400; color:#526b66 }
blockquote { margin:10px 0 18px; border-left:3px solid #53a38d; padding:12px 15px; background:#f2f7f5; font-weight:550 }
.fields { display:grid; grid-template-columns:1fr 1fr; gap:12px; margin-bottom:6px }
label { min-width:0; font-weight:600 }
input,textarea,.fields select { width:100%; margin-top:5px; font-weight:400 }
.empty,.success,.warning { padding:14px; margin:12px 0; border-radius:8px; background:#f4f8f6 }
.warning { color:#75400b; background:#fff5e3 }
.success { color:#075e50; background:#e4f4ed }
.danger { color:#a63524!important }
h3 { margin:0 0 5px; font-size:18px }
form button,.warning button,.actions { margin-top:13px }
.summary { justify-content:space-between; width:100%; text-align:left }
.summary b { flex:1; min-width:140px }
.summary strong { color:#08796c }
.record { margin-bottom:9px }
.detail { padding:12px; border:1px solid #deebe6; border-top:none }
ol { padding-left:20px; color:#4e6a67; font-size:13px }
li { margin:9px 0 }
li p { color:#203c3b; white-space:pre-wrap }
@media(max-width:680px){.grid,.fields{grid-template-columns:minmax(0,1fr)}.rulelist{max-height:167px}nav{margin-left:0}}
</style>
