<script setup lang="ts">
import {computed,onMounted,ref,watch} from 'vue'
import {api,json} from './api'
import {binding,type Model,type Source,type Review,type Alignment,type Repair} from './domainForm'
import ModelForm from './ModelForm.vue'
import DraftInbox from './DraftInbox.vue'
import example from './domain-example.json?raw'

type Report={pending?:string;revision:number;objects:number;paths:number;decisions:number;bindings:(Source & {subject:string})[]
  alignments?:Alignment[]
  analysis:{checked:number;partial:string[];conflicts:{subject:string;priority:number;rules:string[];inputs:Record<string,string|boolean>}[]}}
const props=defineProps<{base:string;departmental?:boolean;spaceName:string;repair?:Repair}>()
const emit=defineEmits<{published:[subject?:string];pending:[]}>()
const revision=ref<number>()
const model=ref<Model>({})
const saved=ref('')
const raw=ref('')
const mode=ref<'inbox'|'form'|'raw'>('inbox')
const review=ref<Review>()
const key=ref<string|string[]>('')
const checked=ref(false)
const staged=ref(false)
const busy=ref(false)
const message=ref('')
const report=ref<Report>()
const search=ref('')
const page=ref(0)
const results=ref<{items:Source[];more:boolean}>()
const selected=ref('')
const current=computed(()=>mode.value==='raw'?raw.value:JSON.stringify(model.value,null,2))
const changed=computed(()=>!!key.value||current.value!==saved.value)
defineExpose({changed,busy})
const choices=computed(()=>{
  try {return Object.keys(JSON.parse(current.value)?.decisions??{})}
  catch {return []}
})
const bound=computed(()=>{
  try {return JSON.parse(current.value)?.decisions?.[selected.value]?.source?.chunk_id}
  catch {return undefined}
})
watch(choices, keys=>{if(!keys.includes(selected.value))selected.value=keys[0]??''})
watch(current,()=>{report.value=undefined;message.value='';checked.value=false},{flush:'sync'})
async function run(fn:()=>Promise<void>){
  if(busy.value)return
  busy.value=true;message.value=''
  try {await fn()}
  catch(e){message.value=e instanceof Error?e.message:'请求失败'}
  finally {busy.value=false}
}
async function load(){
  const data=await api<{revision:number;definition:Model}>('/ontology/domain?kb_id='+encodeURIComponent(props.base))
  staged.value=false
  revision.value=data.revision
  model.value=data.definition
  saved.value=JSON.stringify(data.definition,null,2)
  mode.value='inbox'
  key.value='';review.value=undefined;report.value=undefined;results.value=undefined
}
function open(id:string|string[],data:Review){
  key.value=id;review.value=data;mode.value='form'
  model.value=data.definition
  selected.value=Object.keys(data.definition.decisions??{})[0]??''
  results.value=undefined;report.value=undefined;checked.value=false
}
function edit(next:'form'|'raw'){
  if(next===mode.value)return
  if(next==='raw')raw.value=JSON.stringify(model.value,null,2)
  else if(mode.value==='raw'){
    if(raw.value!==JSON.stringify(model.value,null,2)&&!report.value){
      message.value='切换到表单前，请先校验修改后的 JSON。'
      return
    }
    model.value=JSON.parse(raw.value)
  }
  message.value=''
  mode.value=next
}
function find(start=0){
  void run(async()=>{
    const qs=new URLSearchParams({kb_id:props.base,q:search.value.trim(),offset:String(start)})
    results.value=await api('/ontology/domain/sources?'+qs)
    page.value=start
  })
}
function bind(row:Source){
  try {
    const data:Model=JSON.parse(current.value)
    if(!selected.value||!data.decisions)return
    data.decisions[selected.value].source=binding(row)
    if(mode.value==='raw')raw.value=JSON.stringify(data,null,2)
    else model.value=data
    results.value=undefined
  }catch{message.value='请先核对决策表的 JSON 结构。'}
}
function submit(validate:boolean){
  void run(async()=>{
    const submitted=current.value
    const payload={kb_id:props.base,revision:revision.value,definition:JSON.parse(submitted),
      ...(Array.isArray(key.value)?{draft_ids:key.value}:{draft_id:key.value||undefined})}
    const data=await api<Report>('/ontology/domain?validate_only='+validate,json('PUT',payload))
    if(submitted!==current.value)return
    if(validate)report.value=data
    else {
      const name=selected.value
      await load()
      if(data.pending) emit('pending')
      else emit('published',name)
    }
  })
}
onMounted(()=>run(async()=>{
  await load()
  const batch=props.repair
  if(!batch)return
  const tables=model.value.decisions
  if(batch.revision!==revision.value || !tables || batch.repairs.some(r=>!tables[r.subject])){
    message.value='模型已变更，请返回治理中心重新扫描。'
    return
  }
  for(const item of batch.repairs)tables[item.subject].source=binding(item.source)
  staged.value=true
  selected.value=batch.repairs[0].subject
  mode.value='form'
}))
</script>

<template>
  <section class="domain" aria-label="空间建模">
    <header>
      <b>{{spaceName}} · {{revision?'模型 v'+revision:'尚未发布模型'}}</b>
      <button :aria-pressed="mode==='inbox'" :disabled="busy" @click="run(load)">{{changed?'放弃修改并返回草稿列表':'AI 草稿'}}</button>
      <button :aria-pressed="mode==='form'" :disabled="busy||revision===undefined" @click="edit('form')">可视化编辑</button>
      <button :aria-pressed="mode==='raw'" :disabled="busy||revision===undefined" @click="edit('raw')">JSON 编辑</button>
      <button v-if="saved==='{}' && !key" :disabled="busy||changed" @click="model=JSON.parse(example);mode='form'">载入采购示例</button>
    </header>
    <DraftInbox v-if="mode==='inbox' && revision!==undefined" :base="base" @review="open"/>
    <template v-else-if="revision!==undefined">
      <p v-if="staged && changed && !review" class="notice">已载入制度绑定建议，请校验模型并逐项复核原文。尚未发布。</p>
      <p v-if="review?.contributions" class="notice">融合审核 · {{review.contributions.length}} 份资料　核对下方对象与原文，校验后可查看与已发布模型的匹配。确认后将同时处理所有选中草稿。</p>
      <p v-else-if="review" class="notice">审核 AI 草稿 · {{review.sources[0]?.filename}}　仅合并新定义，同名冲突会阻止发布。未保存的编辑在关闭时丢失。</p>
      <p v-else>正在编辑空间当前模型，发布将整份替换。对象和关系对空间读者可见。关闭前请保留草稿副本。</p>
      <fieldset :disabled="busy">
        <div class="editor">
          <div>
            <ModelForm v-if="mode==='form'" :model="model" v-model:selected="selected"/>
            <label v-else>模型定义 · JSON
              <textarea v-model="raw" spellcheck="false" aria-label="模型定义" />
            </label>
          </div>
          <aside>
            <template v-if="review">
              <div class="block" v-if="review.contributions">
                <b>各份草稿的原始内容</b>
                <p v-for="(doc,i) in review.contributions" :key="i">{{doc.filename}} · {{[...doc.objects,...doc.decisions].join('、')||'类型定义'}}</p>
                <p v-for="(m,i) in review.alignments" :key="i">{{m.filename}} · {{m.incoming}} 合入 {{m.existing}}{{m.fields.length?' · '+m.fields.join('、'):''}}</p>
              </div>
              <b>原文与审核提示</b>
              <p v-if="review.narrow" class="notice">资料可见范围小于本空间，请勿公开对象和类型。可在权限匹配的空间建模。</p>
              <p v-if="review.skipped" class="notice">{{review.skipped}} 个片段未通过完整段落核验，未参与抽取。请核对上下文。</p>
              <p v-for="(note,i) in review.notes" :key="i">AI 提示 · {{note}}</p>
            </template>
            <label v-if="choices.length">绑定制度的决策表
              <select v-model="selected"><option v-for="name in choices" :key="name">{{name}}</option></select>
            </label>
            <form v-if="!review && choices.length" @submit.prevent="find()">
              <input v-model="search" aria-label="制度关键词" placeholder="文件名或段落关键词" maxlength="120" />
              <button>查找原文</button>
            </form>
            <div v-if="results||review" class="results">
              <p v-if="results&&!results.items.length">本页没有可核验的完整段落。</p>
              <section v-for="row in review?.sources??results?.items" :key="row.chunk_id" :class="{bound:row.chunk_id===bound}">
                <small>{{row.filename}} · v{{row.version}} · {{row.location}}</small>
                <p>{{row.quote}}</p>
                <button v-if="selected" :disabled="row.chunk_id===bound" @click="bind(row)">{{row.chunk_id===bound?'已绑定当前表':'绑定这段原文'}}</button>
              </section>
              <button v-if="results&&page" @click="find(page-30)">上一页</button>
              <button v-if="results?.more" @click="find(page+30)">下一页</button>
            </div>
            <p v-if="!choices.length&&!review">只建对象也能发布。决策表需要一段完整制度原文。</p>
            <button class="publish" :disabled="!current.trim()" @click="submit(true)">校验模型</button>
            <div v-if="report" class="verified">
              <b>{{report.analysis.conflicts.length?'发现规则冲突':'校验通过'}} · {{report.objects}} 个对象，{{report.paths}} 条路径，{{report.decisions}} 张决策表</b>
              <p v-for="(m,i) in report.alignments" :key="i">已有对象 · {{m.incoming}} 合入 {{m.existing}}，{{m.fields.join('、')||'未补充属性'}}</p>
              <p v-for="(c,i) in report.analysis.conflicts" :key="i" role="alert">
                {{c.subject}} · 优先级 {{c.priority}} 的「{{c.rules.join('」与「')}}」结论冲突，请调整条件或优先级。<br>
                复现输入 · {{Object.entries(c.inputs).map(([k,v])=>k+' = '+(v===true?'是':v===false?'否':v)).join('，')||'留空'}}
              </p>
              <p v-if="report.analysis.partial.length" class="notice">部分组合未覆盖 · {{report.analysis.partial.join('、')}}。请人工核对字段间比较及其他输入。</p>
              <p v-else-if="report.analysis.checked">已试算 {{report.analysis.checked}} 组输入，检查同级复核与豁免是否同时生效。</p>
              <p v-for="row in report.bindings.filter(r=>!key||choices.includes(r.subject))" :key="row.subject"><b>{{row.subject}}</b> · {{row.filename}} v{{row.version}} · {{row.location}}<br>{{row.quote}}</p>
              <label v-if="review" class="confirm"><input type="checkbox" v-model="checked" /> 我已核对原文、适用范围、例外、责任部门和对象公开范围</label>
              <p v-else>请确认业务条件与制度一致。受影响的未完成任务需重新核查。</p>
              <button class="publish" :disabled="!changed || (!!review&&!checked) || !!report.analysis.conflicts.length" @click="submit(false)">{{departmental?'提交负责人审核':'确认发布模型'}}</button>
            </div>
            <p v-if="message" role="alert">{{message}}</p>
          </aside>
        </div>
      </fieldset>
    </template>
    <p v-if="busy" role="status">正在核对模型与来源…</p>
    <p v-if="message && mode==='inbox'" role="alert">{{message}}</p>
  </section>
</template>

<style>
.domain{font-size:14px;line-height:1.6;overflow-wrap:anywhere}
.domain header,.domain form,.domain .line{display:flex;align-items:center;gap:7px;flex-wrap:wrap;margin:8px 0}
.domain header b{margin-right:auto}
.domain fieldset{border:none;padding:0;margin:0;min-width:0}
.domain .editor{display:grid;grid-template-columns:minmax(0,1.75fr) minmax(0,1fr);gap:16px;align-items:start}
.domain aside{position:sticky;top:8px;min-width:0}
.domain :is(textarea,button,input,select){box-sizing:border-box;font:inherit;color:inherit;border:1px solid #bfd5d0;border-radius:7px;padding:7px 10px;background:white;min-width:0;max-width:100%}
.domain :is(select,input:not([type=checkbox])){width:100%;font-weight:400;flex:1 1 102px}
.domain .line>b{flex:1 1 92px}
.domain label{display:grid;gap:6px;font-weight:600}
.domain .line label,.domain .confirm{display:flex;align-items:center;font-weight:400;font-size:13px}
.domain .line label{white-space:nowrap}
.domain .line label input[type=number]{width:76px;flex:none}
.domain .line select[aria-label="条件类型"]{flex:0 1 146px;color:#126859;font-weight:550}
.domain .rule-entry>.line:first-child input[aria-label="规则名称"]{font-weight:600}
.domain input[type=checkbox]{flex:none;accent-color:#08796c}
.domain textarea{min-height:400px;width:100%;resize:vertical;background:#f6faf9;font:13px/1.6 Consolas,monospace;tab-size:2}
.domain details,.domain .block{border:1px solid #d5e4df;background:#fff;padding:10px 12px;margin:10px 0;border-radius:9px}
.domain summary,.domain button{cursor:pointer;color:#08685e;font-weight:600}
.domain .minor{border:0;font-size:13px;padding:4px;background:transparent;color:#955037}
.domain button[aria-pressed=true]{background:#e6f6f0;border-color:#78b5a9}
.domain .publish{color:white;background:#08796c}
.domain button:disabled{opacity:.55;cursor:default}
.domain .results{max-height:39vh;overflow:auto;margin:12px 0}
.domain .results section,.domain .verified{background:#f1f7f5;padding:12px;border-radius:8px;margin:8px 0}
.domain .results .bound,.domain .verified{background:#e4f4ee;border:1px solid #84bfaa}
.domain p,.domain small{font-size:13px;color:#496660;margin:9px 0}
.domain .notice{color:#805013;background:#fff6e8;padding:10px;border-radius:8px}
.domain [role=alert]{color:#a03921}
@media(max-width:760px){.domain .editor{grid-template-columns:minmax(0,1fr)}.domain textarea{min-height:230px}.domain aside{position:static}.domain header b{width:100%}.domain details,.domain .block{padding:8px}}
</style>
