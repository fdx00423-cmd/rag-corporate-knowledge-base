<script setup lang="ts">
import { ref } from 'vue'
import { api, json } from './api'
import { cases, entry, parseSuite, statuses, type Case, type Entry, type Suite } from './evaluationSuite'
import './ontologyTools.css'
import LocalReplay from './LocalReplay.vue'

type Metrics = {labelled:number; correct:number; evidence_expected:number; evidence_exact:number
  false_positive:number; false_negative:number; positives:number; negatives:number; undecided:number}
type Summary = {name:string; total:number; scored:number; passed:number; resolved:number; changed:number; regressions:number}
type Run = {id:string; created_at:string; revision:number; summary:Summary}
type Report = Run & {suite:Suite; previous?:string; metrics?:Metrics; results:{id:string; status:string; message:string; passed:boolean|null
  changed?:boolean; regressed?:boolean; mismatch:string[]; matched:string[]; evidence:{filename:string; version:number}[]}[]}
const props=defineProps<{base:string; departmental?:boolean; active:boolean}>()
const emit=defineEmits<{governance:[]}>()
const mode=ref<'edit'|'history'|'report'|'replay'>('edit')
const rate=(num:number,den:number)=>den?num+' / '+den+'（'+(num*100/den).toFixed(1)+'%）':'—'
const title=ref('业务回归')
const employee=ref(false)
const department=ref('')
const rows=ref<Entry[]>([entry({id:'B01',text:''})])
const result=ref<Report>()
const runs=ref<{items:Run[]; more:boolean}>()
const offset=ref(0)
const busy=ref(false)
const error=ref('')
const endpoint='/ontology/evaluations'
const query='?kb_id='+encodeURIComponent(props.base)
const file=ref<HTMLInputElement>()
const format=(date:string)=>new Date(date).toLocaleString('zh-CN',{hour12:false})
async function run(fn:()=>Promise<void>){
  if(busy.value)return
  error.value=''
  busy.value=true
  try {await fn()}
  catch(e){error.value=e instanceof Error?e.message:'操作失败，请重试'}
  finally{busy.value=false}
}
function add(){
  let i=rows.value.length+1
  while(rows.value.some(r=>r.id==='B'+String(i).padStart(2,'0')))i++
  rows.value.push(entry({id:'B'+String(i).padStart(2,'0'), text:''}))
}
function load(suite:Suite){
  title.value=suite.name
  employee.value=suite.view==='employee'
  department.value=suite.department ?? ''
  rows.value=suite.cases.map(entry)
  error.value=''
  mode.value='edit'
}
function samples(){
  void run(async()=>{
    const data=await api<{cases:Case[]}>(endpoint+'/samples'+query)
    if(!data.cases.length)throw Error('本空间还没有已验收的执行记录。')
    const list=rows.value.filter(r=>r.text.trim())
    if(list.length+data.cases.length>30)throw Error('合并后超过 30 题，请先导出原题集再分批运行。')
    const keys=new Set(list.map(r=>r.id))
    for(const item of data.cases){
      while(keys.has(item.id))item.id+='-1'
      keys.add(item.id)
      list.push(entry(item))
    }
    rows.value=list
  })
}
function suite():Suite {
  if(!title.value.trim())throw Error('请先填写题集名称。')
  return {name:title.value.trim(),cases:cases(rows.value),
    ...(employee.value?{view:'employee',department:department.value.trim() || null}:{})}
}
function evaluate(){
  void run(async()=>{
    result.value=await api<Report>(endpoint,json('POST',{...suite(),kb_id:props.base}))
    mode.value='report'
  })
}
function history(start=0){
  void run(async()=>{
    runs.value=await api(endpoint+query+'&offset='+start)
    offset.value=start
    mode.value='history'
  })
}
function view(id:string){
  void run(async()=>{
    result.value=await api<Report>(endpoint+'/'+id+query)
    mode.value='report'
  })
}
function read(){
  const chosen=file.value?.files?.[0]
  if(!chosen)return
  if(file.value)file.value.value=''
  void run(async()=>{
    if(chosen.size>2*1024*1024)throw Error('请选择 2 MiB 以内的题集或报告。')
    const data=parseSuite(await chosen.text())
    if(!rows.value.some(r=>r.text.trim()) || window.confirm('导入会替换当前编辑区的题目，继续吗？'))load(data)
  })
}
function download(report?:Report){
  void run(async()=>{
    const data=report ?? suite()
    const url=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}))
    const link=document.createElement('a')
    link.href=url
    link.download=report?'业务评测-'+report.id+'.json':'业务评测题集.json'
    link.click()
    setTimeout(()=>URL.revokeObjectURL(url),1000)
  })
}
</script>
<template>
  <section class="ontology-tool evaluation" aria-label="真实业务评测中心" :aria-busy="busy">
    <header>
      <h3>真实业务评测中心</h3>
      <div class="controls">
        <button v-if="!departmental" :aria-pressed="mode==='replay'" :disabled="busy" @click="mode='replay';error=''">本地回放</button>
        <button :aria-pressed="mode==='edit'" :disabled="busy" @click="mode='edit';error=''">编辑题集</button>
        <button :aria-pressed="mode==='history'" :disabled="busy" @click="history()">评测历史</button>
        <button v-if="result" :aria-pressed="mode==='report'" :disabled="busy" @click="mode='report';error=''">查看报告</button>
      </div>
    </header>
    <p v-if="error" role="alert" class="problem">{{error}}</p>
    <p v-if="busy" role="status">正在核对评测数据…</p>
    <LocalReplay v-if="mode==='replay' && active" :base="base" @governance="emit('governance')" />
    <fieldset v-else-if="mode==='edit'" :disabled="busy">
      <p class="hint">回放本空间当前模型和可见资料。未填预期的题只记录结果。题目与报告对空间建模人员可见，请先脱敏。</p>
      <div class="row">
        <label>题集名称<input v-model="title" maxlength="80" /></label>
        <label>评测视角<select v-model="employee"><option :value="false">{{departmental?'本部门':'总管理员'}}</option><option :value="true">普通员工 · 关系与限值</option></select></label>
        <label v-if="employee">员工部门<input v-model="department" maxlength="128" placeholder="留空只读公共资料" /></label>
      </div>
      <div class="controls">
        <button @click="samples">加入已办结样本</button>
        <button @click="file?.click()">导入 JSON</button>
        <input ref="file" type="file" accept=".json" hidden @change="read" />
        <button @click="download()">导出题集</button>
      </div>
      <details v-for="(row,i) in rows" :key="i" class="sheet" :open="rows.length===1 || i===rows.length-1">
        <summary>{{row.id || '第 '+(i+1)+' 题'}} · {{row.text || '填写业务问题'}} · {{statuses[row.status] || '未标注'}}</summary>
        <div class="row">
          <label>题号<input v-model="row.id" maxlength="64" /></label>
          <label>预期结论<select v-model="row.status">
            <option value="">未标注 · 不计分</option>
            <option v-for="(label,key) in statuses" :key="key" :value="key">{{label}}</option>
          </select></label>
        </div>
        <label>业务问题或决策表名称
          <textarea v-model="row.text" rows="2" maxlength="512" placeholder="如「导轨组件的服务点在哪里？」或「采购风险复核，供应商=海棠厂，申请金额=50000元」" />
        </label>
        <div class="row" v-if="row.status">
          <label v-if="row.status==='answered'">预期答案 · 每行一项<textarea v-model="row.answers" rows="2" /></label>
          <div>
            <label>核验文件名 · 可选，含扩展名，每行一个<textarea v-model="row.documents" :disabled="row.noDocuments" rows="2" /></label>
            <label class="controls"><input type="checkbox" v-model="row.noDocuments" style="width:auto" />预期没有文档引用</label>
          </div>
        </div>
        <details :open="!!row.inputs">
          <summary>决策表输入字段 · 可选</summary>
          <label><textarea v-model="row.inputs" rows="3" aria-label="输入字段 JSON" placeholder="可直接在问题后写 字段=值，或在此填写 JSON 对象，数值用字符串。" /></label>
        </details>
        <button v-if="rows.length>1" @click="rows.splice(i,1)">移除此题</button>
      </details>
      <div class="controls">
        <button :disabled="rows.length>=30" @click="add">添加题目</button>
        <button class="primary" @click="evaluate">运行评测</button>
        <small>{{rows.length}} / 30 题 · 不产生派单</small>
      </div>
    </fieldset>
    <template v-else-if="mode==='history' && runs">
      <p v-if="!runs.items.length" class="note">本空间暂无评测记录。</p>
      <button class="past sheet" v-for="item in runs.items" :key="item.id" :disabled="busy" @click="view(item.id)">
        <b>{{item.summary.name}} · v{{item.revision}}</b>
        <span>{{item.summary.total}} 题 · {{item.summary.scored?'符合预期 '+item.summary.passed+'/'+item.summary.scored:'未标注'}}</span>
        <small>{{format(item.created_at)}}</small>
      </button>
      <div class="controls" v-if="offset || runs.more">
        <button :disabled="!offset || busy" @click="history(offset-10)">上一页</button>
        <button :disabled="!runs.more || busy" @click="history(offset+10)">下一页</button>
      </div>
    </template>
    <template v-else-if="mode==='report' && result">
      <h4>{{result.summary.name}} · 模型 v{{result.revision}}</h4>
      <small>{{format(result.created_at)}} · {{result.suite.view==='employee'?(result.suite.department||'公共')+'员工':departmental?'本部门':'总管理员'}}视角</small>
      <div class="numbers">
        <div><b>{{result.summary.resolved}} / {{result.summary.total}}</b>得到明确结论</div>
        <div><b>{{result.summary.scored?result.summary.passed+' / '+result.summary.scored:'—'}}</b>符合人工预期</div>
        <div><b>{{result.summary.total-result.summary.scored}}</b>未标注</div>
        <div><b>{{result.previous?result.summary.regressions:'—'}}</b>由通过变为失败</div>
      </div>
      <p v-if="result.previous" class="hint">与同题集、同视角上次运行相比，{{result.summary.changed}} 题的结论、命中规则或依据发生变化。</p>
      <p v-else class="hint">本题集在此视角下首次运行。仅比较填写的预期，不推算业务准确率。</p>
      <details v-if="result.metrics" class="sheet">
        <summary>判断与证据明细</summary>
        <p>结论与预期相符 {{rate(result.metrics.correct,result.metrics.labelled)}} · 引用文件集合完全匹配 {{rate(result.metrics.evidence_exact,result.metrics.evidence_expected)}}</p>
        <p>误报 {{rate(result.metrics.false_positive,result.metrics.negatives)}} · 漏报 {{rate(result.metrics.false_negative,result.metrics.positives)}} · 未能判断 {{result.metrics.undecided}} 题</p>
        <small>仅对标注题统计。复核和越界视为阳性，豁免、未命中、不适用和符合限值视为阴性。未决结果单列。缺少相应标注时显示横线。</small>
      </details>
      <div class="controls">
        <button @click="load(result.suite)" :disabled="busy">载入题集复测</button>
        <button @click="download(result)" :disabled="busy">导出报告</button>
        <button v-if="result.previous" :disabled="busy" @click="view(result.previous)">查看上次报告</button>
      </div>
      <details v-for="(r,i) in result.results" :key="r.id" :class="r.passed===false?'problem':r.passed?'note':'sheet'" :open="r.passed===false">
        <summary>{{r.id}} · {{r.regressed?'回退':r.passed===null?'未标注':r.passed?'通过':'未通过'}} · {{r.message}}</summary>
        <p>{{result.suite.cases[i].text}}</p>
        <p v-if="result.suite.cases[i].inputs">{{JSON.stringify(result.suite.cases[i].inputs)}}</p>
        <p v-if="result.suite.cases[i].expected">预期 {{statuses[result.suite.cases[i].expected!.status]}}
          {{result.suite.cases[i].expected?.answers?.join('、')}} {{result.suite.cases[i].expected?.documents?.join('、')}}</p>
        <p v-if="r.mismatch.length">差异项 · {{r.mismatch.join('、')}}</p>
        <p v-if="r.matched.length">命中规则 · {{r.matched.join('、')}}</p>
        <p v-if="r.changed">与上次结果有变化</p>
        <p v-for="(source,j) in r.evidence" :key="j">{{source.filename}} · v{{source.version}}</p>
      </details>
    </template>
  </section>
</template>
<style scoped>
fieldset { min-width:0; border:0; padding:0; margin:0 }
details details { margin:10px 0; font-size:13px; color:#416760 }
.past { display:flex; justify-content:space-between; width:100%; gap:8px; flex-wrap:wrap; text-align:left }
</style>
