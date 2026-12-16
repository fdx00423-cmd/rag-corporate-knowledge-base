<script setup lang="ts">
import {computed, onMounted, onUnmounted, ref, watch} from 'vue'
import {api, ApiError, json, type Citation} from './api'
import {useLiveRefresh} from './liveRefresh'

type Step = { name:string; topic:string; check:string }
type Item = { document_id:string; name:string; department:string|null; version:number; stamp:string; steps:Step[]; rules:number; passages:number }
type Catalog = { items:Item[]; department:string|null; stale:string[] }
type Input = { kind:string; unit?:string; choices:string[] }
type Detail = { cases:{id:string;section:string;status:string}[]; steps:(Step & {inputs:Record<string,Input>; citation:Citation; follow_ups:Record<string,string>})[] }
type Trial = { status:string; outcome:string; missing:string[]; matched:string[]; suggested_note:string }
type Draft = { values:Record<string,boolean|string>; note?:string; result?:Trial; requestId?:string; filed?:string }
const props = defineProps<{base:string; admin:boolean}>()
const emit = defineEmits<{source:[item:Citation]; 'auth-expired':[]}>()
const directory = ref<Catalog>()
const active = ref<Item>()
const detail = ref<Detail>()
const index = ref(0)
const dept = ref('')
const query = ref('')
const busy = ref(false)
const error = ref('')
const drafts = ref<Record<number,Draft>>({})
const draft = computed(()=>drafts.value[index.value])
const result = computed(()=>draft.value?.result)
const checking = ref(false)
const signal = new AbortController()
let timer:number|undefined
let trial:AbortController|undefined
const departments = computed(() => [...new Set(directory.value?.items.map(i=>i.department||'全员'))])
const filtered = computed(() => (directory.value?.items||[]).filter(i =>
  (!dept.value || dept.value===(i.department||'全员')) &&
  [i.name,...i.steps.flatMap(s=>[s.name,s.topic,s.check])].some(x=>x.toLowerCase().includes(query.value.trim().toLowerCase()))))
const step = computed(()=>detail.value?.steps[index.value])
const fields = computed(()=>{
  const s=step.value
  if(!s) return []
  return Object.entries(s.inputs).filter(([key])=>!s.follow_ups[key] || draft.value.values[s.follow_ups[key]]===true)
    .sort(([a],[b])=>Number(!!s.follow_ups[a])-Number(!!s.follow_ups[b]))
})
const status = computed(()=>detail.value?.cases.find(c=>c.id===draft.value?.filed)?.status)
const summary = computed(()=>draft.value?.note ?? result.value?.suggested_note ?? '')
const related = computed(() => (directory.value?.items||[]).flatMap(i=>i.steps.map((s,n)=>({i,n,s})))
  .filter(x=>x.i.document_id!==active.value?.document_id && x.s.topic===step.value?.topic))
function cancelTrial(){
  window.clearTimeout(timer)
  trial?.abort()
  trial=undefined
  checking.value=false
}
function reset(){
  cancelTrial()
  drafts.value={}
  active.value=detail.value=undefined
  error.value=''
}
function select(n:number){
  if(n===index.value && drafts.value[n]) return
  cancelTrial()
  error.value=''
  index.value=n
  drafts.value[n]??={values:{}}
}
function failure(e:unknown){
  if(signal.signal.aborted) return
  if(e instanceof ApiError && e.status===401) emit('auth-expired')
  error.value=e instanceof Error ? e.message : '读取失败，请刷新后再试'
}
async function refresh(){
  busy.value=true
  reset()
  directory.value=undefined
  dept.value=query.value=''
  try {
    directory.value=await api<Catalog>('/ontology/processes?kb_id='+encodeURIComponent(props.base),{signal:signal.signal})
  } catch(e){failure(e)} finally {busy.value=false}
}
function binding(item:Item){
  return {kb_id:props.base,document_id:item.document_id,stamp:item.stamp}
}
function readDetail(item:Item){
  const qs=new URLSearchParams(binding(item))
  return api<Detail>('/ontology/processes/detail?'+qs,{signal:signal.signal})
}
async function openItem(item:Item,n?:number){
  if(busy.value) return
  const term=query.value.trim().toLowerCase()
  const hit=item.steps.findIndex(s=>[s.name,s.topic,s.check].some(x=>x.toLowerCase().includes(term)))
  if(active.value?.document_id===item.document_id && detail.value){
    select(n??Math.max(hit,0))
    return
  }
  reset()
  active.value=item
  select(n??Math.max(hit,0))
  busy.value=true
  try{
    detail.value=await readDetail(item)
  }catch(e){failure(e)}finally{busy.value=false}
}
function payload(){
  return {...binding(active.value!),step:index.value+1,
    inputs:Object.fromEntries(Object.entries(draft.value.values).filter(([,v])=>v!=='' && v!==undefined))}
}
function invalidate(e:unknown){
  if(e instanceof ApiError && [403,404,409].includes(e.status)){
    reset()
    directory.value=undefined
  }
  failure(e)
}
async function check(){
  cancelTrial()
  if(!active.value || !step.value || draft.value.filed || busy.value) return
  const request=trial=new AbortController()
  checking.value=true
  error.value=''
  try{
    const report=await api<Trial>('/ontology/processes/trial',{...json('POST',payload()),signal:request.signal})
    if(trial===request) draft.value.result=report
  }catch(e){
    if(trial===request) invalidate(e)
  }finally{
    if(trial===request) cancelTrial()
  }
}
// Discard the old result immediately. A late response must never enable filing another set of inputs.
watch(()=>draft.value?.values, (values)=>{
  cancelTrial()
  if(!values || !step.value || draft.value.filed) return
  error.value=''
  draft.value.result=undefined
  for(const [key,trigger] of Object.entries(step.value.follow_ups)){
    if(values[trigger]!==true && key in values) delete values[key]
  }
  if(!Object.keys(payload().inputs).length) return
  checking.value=true
  timer=window.setTimeout(check,300)
},{deep:true})
async function submit(){
  if(!active.value || !step.value || !detail.value || busy.value || checking.value || draft.value.filed ||
      !result.value?.suggested_note || !summary.value.trim()) return
  busy.value=true
  error.value=''
  try{
    draft.value.requestId??=Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('')
    const item=await api<{id:string;stage:string}>('/ontology/processes/requests',{...json('POST',
      {...payload(),confirm:true,note:summary.value.trim(),request_id:draft.value.requestId}),signal:signal.signal})
    draft.value.filed=item.id
    detail.value.cases=[{id:item.id,section:step.value.name,status:item.stage==='review'?'部门审批':'待受理'},...detail.value.cases]
  }catch(e){invalidate(e)}finally{busy.value=false}
}
useLiveRefresh(async()=>{
  const current=detail.value
  if(!active.value || !current || busy.value || !directory.value?.department) return
  const cases=current.cases
  const latest=await readDetail(active.value).catch(e=>{
    if(current===detail.value && e instanceof ApiError && [401,403,404,409].includes(e.status)) invalidate(e)
  })
  if(latest && current===detail.value && current.cases===cases && !busy.value) current.cases=latest.cases
},15000)
onMounted(refresh)
onUnmounted(()=>{
  cancelTrial()
  signal.abort()
})
</script>

<template>
  <section class="catalog" aria-label="全业务流程" :aria-busy="busy">
    <header>
      <h2>全业务流程</h2>
      <span v-if="directory">{{ directory.items.length }} 项可见业务 · {{directory.items.reduce((n,i)=>n+i.steps.length,0)}} 个环节</span>
      <button type="button" :disabled="busy" @click="refresh">刷新目录</button>
    </header>
    <p class="hint">演示制度 · 填写后自动核对。只有确认提交才会发起申请，试算结果不代表审批通过。</p>
    <p v-if="directory?.stale.length" class="warn" role="alert">依据变化，已暂停 {{ directory.stale.length }} 项 · {{directory.stale.join('、')}}</p>
    <p v-if="error" class="warn" role="alert">{{error}}</p>
    <p v-if="busy" role="status">正在核对版本与权限…</p>
    <template v-if="directory?.items.length">
      <div class="filters">
        <select v-model="dept" :disabled="busy" aria-label="适用部门" @change="reset">
          <option value="">全部可见范围</option>
          <option v-for="d in departments" :key="d">{{d}}</option>
        </select>
        <input v-model="query" :disabled="busy" type="search" aria-label="检索流程与主题" placeholder="检索流程、环节或主题，如 交接" @input="reset" />
      </div>
      <div class="layout">
        <nav aria-label="业务流程目录">
          <button v-for="i in filtered" :key="i.document_id" :disabled="busy" :aria-pressed="active?.document_id===i.document_id"
            @click="openItem(i)">
            {{i.name}}<small>{{i.department||'全员'}} · {{i.steps.length}} 个环节 · {{i.rules}} 条规则</small>
          </button>
          <p v-if="!filtered.length">当前筛选下没有业务。</p>
        </nav>
        <div v-if="!active" class="intro">
          <strong>选择业务，查看依据并试算</strong>
          <p>可以从部门查到制度，从具体环节追溯原文，也可以按同一主题查看其他可见流程。</p>
          <p>部门账号可发起申请。系统按申请人所在部门分派，审批、执行和验收由相应人员办理。</p>
        </div>
        <article v-else>
          <h3>{{active.name}}</h3>
          <p class="hint">{{active.department||'全员'}} · v{{active.version}} · {{active.passages}} 个来源片段</p>
          <div class="steps">
            <button v-for="(s,n) in active.steps" :key="n" :disabled="busy" :aria-pressed="n===index" @click="select(n)">{{n+1}} {{s.name}}<span v-if="drafts[n]?.filed"> · 已提交</span><span v-else-if="drafts[n]?.result?.status==='review'" class="warn"> · 需复核</span><span v-else-if="drafts[n]?.result?.status==='unmatched'"> · 已核对</span></button>
          </div>
          <template v-if="step">
            <blockquote>{{step.citation.excerpt.replace(/^##\s+[^\r\n]+[\r\n]+/,'')}}</blockquote>
            <button class="ref" @click="emit('source',step.citation)">查看原文 · {{step.citation.location}} ↗</button>
            <form @submit.prevent>
              <label v-for="[key,spec] in fields" :key="key">
                <span>{{key}}{{spec.unit?'（'+spec.unit+'）':''}}</span>
                <select v-if="spec.kind==='boolean'" v-model="draft.values[key]" :disabled="busy||!!draft.filed">
                  <option :value="undefined">待核实</option><option :value="true">是</option><option :value="false">否</option>
                </select>
                <select v-else-if="spec.kind==='text'" v-model="draft.values[key]" :disabled="busy||!!draft.filed">
                  <option :value="undefined">待选择</option><option v-for="v in spec.choices" :key="v">{{v}}</option>
                </select>
                <input v-else v-model="draft.values[key]" :disabled="busy||!!draft.filed" type="text" inputmode="decimal" maxlength="16" placeholder="填写实际值" />
              </label>
              <p v-if="checking" role="status" class="hint">正在自动核对…</p>
              <button v-else-if="error && !result" type="button" :disabled="busy" @click="check">重新核对</button>
            </form>
            <section v-if="result" class="outcome" role="status">
              <strong>{{result.outcome}}</strong>
              <p v-if="result.missing.length">待补充 · {{result.missing.join('、')}}</p>
              <p v-if="result.matched.length">命中 · {{result.matched.join('、')}}</p>
              <template v-if="draft.filed">
                <p>已提交 · {{status||'请到工作台查看进度'}} · 申请编号 {{draft.filed}}</p>
                <button type="button" class="ref" :disabled="busy" @click="drafts[index]={values:{}}">另办一笔</button>
              </template>
              <template v-else-if="!admin && directory.department && result.suggested_note">
                <div class="caption">
                  <span>{{draft.note===undefined?'系统生成的申请说明，可修改':'已保留手写说明，请核对'}}</span>
                  <button v-if="draft.note!==undefined" type="button" class="ref" :disabled="busy" @click="draft.note=undefined">恢复自动说明</button>
                </div>
                <textarea :value="summary" @input="draft.note=($event.target as HTMLTextAreaElement).value" maxlength="800" :disabled="busy" aria-label="申请说明" />
                <p class="hint">确认后将本环节输入及说明提交给{{directory.department}}。符合条件时自动分派，进入部门审批。</p>
                <button class="primary" type="button" :disabled="!summary.trim()||busy||checking" @click="submit">确认提交业务申请</button>
              </template>
            </section>
            <details v-if="detail?.cases.length">
              <summary>近期关联申请 · {{detail.cases.length}}</summary>
              <p v-for="c in detail.cases" :key="c.id">{{c.section}} · {{c.status}} · {{c.id}}</p>
            </details>
            <details v-if="related.length">
              <summary>同一主题 · {{step.topic}}（{{related.length}} 个相关环节）</summary>
              <button v-for="x in related" class="ref" :key="x.i.document_id+x.n" :disabled="busy"
                @click="dept=query='';openItem(x.i,x.n)">{{x.i.name}} · {{x.s.name}} ↗</button>
            </details>
          </template>
        </article>
      </div>
    </template>
    <p v-else-if="directory && !busy">本空间暂无可见的已建模流程。</p>
  </section>
</template>

<style scoped>
.catalog{padding:18px;margin:14px 0;border:1px solid #cddedb;border-radius:12px;background:white;color:#203d43;font-size:14px;line-height:1.6;overflow-wrap:anywhere}
header,.filters,.steps,.caption{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
header button{margin-left:auto}
h2,h3,p{margin:0}h2{font-size:18px}h3{font-size:16px}
header span,.hint,small,.intro{color:#526a70}small{display:block;font-size:12px;margin-top:3px}
.hint,.steps,.filters,form,details,.outcome,.warn{margin:10px 0}
.warn{color:#9d421d}.layout{display:grid;grid-template-columns:minmax(210px,30%) minmax(0,1fr);gap:18px}
button,input,select,textarea{border:1px solid #cbdad7;border-radius:7px;background:white;color:inherit;font:inherit;max-width:100%;padding:7px 10px;min-width:0}
button,summary{cursor:pointer}button:disabled{opacity:.55;cursor:default}
.filters input{flex:1;min-width:150px}
nav{display:flex;flex-direction:column;gap:5px;max-height:490px;overflow-y:auto}
nav button{text-align:left;border-color:transparent;white-space:normal}
button[aria-pressed=true]{border-color:#278475;background:#e8f6f2;color:#135d50}
.primary{background:#14665b;color:white;border-color:#14665b}
.ref{color:#10675e;padding:3px 0;border:none;display:block;text-align:left}
blockquote,.outcome,.intro{margin:10px 0 5px;background:#f2f7f6;border-radius:7px;padding:12px;white-space:pre-line}
.intro{align-self:start;padding:22px}.intro p{margin-top:10px}
form label{display:grid;grid-template-columns:minmax(0,1fr) minmax(96px,30%);align-items:center;gap:10px;margin-bottom:10px}
textarea{box-sizing:border-box;width:100%;min-height:78px;margin:8px 0;display:block}.caption{margin-top:10px;justify-content:space-between}
@media(max-width:750px){.catalog{padding:12px}.layout{grid-template-columns:minmax(0,1fr);gap:12px}nav{max-height:170px}.steps button{font-size:13px;padding:5px 7px}header button{margin-left:0}}
</style>
