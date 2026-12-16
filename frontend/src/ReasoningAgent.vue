<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { api, json } from './api'
import DecisionTrace from './DecisionTrace.vue'
import type { Condition } from './ConditionTrace.vue'
import './ontologyTools.css'

type Spec = {kind:string; choices?:string[]; unit?:string}
type Table = {subject:string; fields?:Record<string,Spec>}
type Result = {
  revision:number; status:string; message:string; steps:string[]; subject?:string; department?:string; rule_id?:string
  proof?:{subject:string; predicate:string; target:string; origin?:string; number?:number}[]
  evidence:{filename:string; version:number; location:string; excerpt?:string; quote?:string}[]
  ask?:string[]
  decision?:{inputs:Record<string,string|boolean>; matched:string[]; missing:string[]; scope_trace?:Condition
    trace:{name:string; priority:number; effect:string; condition:Condition}[]}
}
const props = defineProps<{base:string; initial?:string; tables?:Table[]}>()
const emit=defineEmits<{handoff:[id:string,revision:number,values:Record<string,string|boolean>]}>()
const comparing=ref(false)
const second=ref('')
const pair=ref<{revision:number;results:Result[];departments:string[];unresolved:number[]}>()
const text = ref(props.initial ?? '')
const extra = ref<Record<string,string>>({})
const result = ref<Result>()
const error = ref('')
const busy = ref(false)
const dirty = ref(false)
const fields = computed(()=>props.tables?.find(t=>t.subject===result.value?.subject)?.fields)
const uncertain = computed(()=>!['answered','within','breach','review','exempt','unmatched','outside'].includes(result.value?.status ?? ''))
const ask = computed(()=>[...new Set([...Object.keys(extra.value), ...(result.value?.ask ?? [])])])
watch([text,second,comparing],()=>{ result.value=undefined; pair.value=undefined; extra.value={}; error.value=''; dirty.value=false })
function handoff(item:Result,revision:number) {
  if(item.status==='review' && item.rule_id && item.decision)emit('handoff',item.rule_id,revision,item.decision.inputs)
}
async function reason() {
  if (busy.value || !text.value.trim()) return
  busy.value=true
  error.value=''
  const inputs=Object.fromEntries(Object.entries(extra.value).filter(([,v])=>v).map(([k,v])=>[k,v.trim()]))
  try {
    if(comparing.value){
      pair.value=await api('/ontology/agent/compare',json('POST',{kb_id:props.base,
        goals:[{text:text.value.trim()},{text:second.value.trim()}]}))
    }else result.value=await api<Result>('/ontology/agent',json('POST',{kb_id:props.base,text:text.value.trim(),inputs}))
    dirty.value=false
  } catch(e) {
    error.value=e instanceof Error ? e.message : '推理失败，请重试'
    dirty.value=true
  } finally {busy.value=false}
}
</script>

<template>
  <section class="ontology-tool agent" aria-label="自主推理智能体" :aria-busy="busy">
    <header>
      <h3>自主推理智能体</h3><small>只读核验 · 不会派单或审批</small>
    </header>
    <form @submit.prevent="reason">
      <label>{{comparing?'方案一':'业务问题'}}
        <textarea v-model="text" aria-label="推理目标" rows="2" maxlength="512" :disabled="busy"
          placeholder="如「导轨组件的服务点在哪里？」或「差旅住宿费650元超标吗？」" />
      </label>
      <label v-if="comparing">方案二
        <textarea v-model="second" aria-label="对比目标" rows="2" :disabled="busy" maxlength="512"
          placeholder="可改变金额、例外条件，或输入另一个部门的决策事项" />
      </label>
      <template v-if="tables?.length && !comparing">
        <p class="hint">可选决策表再补充条件，也可输入「请判断采购风险复核，供应商是海棠厂，申请金额为50000元」。</p>
        <div class="controls">
          <button v-for="table in tables" :key="table.subject" type="button" :disabled="busy"
            @click="text=table.subject">{{table.subject}}</button>
        </div>
      </template>
      <div v-if="ask.length" class="row">
        <template v-for="key in ask" :key="key">
          <small v-if="key.includes('.')">请在空间建模中核实对象属性「{{key}}」。</small>
          <label v-else>{{key}}{{fields?.[key]?.unit?'（'+fields[key].unit+'）':''}}
            <select v-if="fields?.[key]?.kind==='boolean' || fields?.[key]?.choices?.length"
              :aria-label="'补充'+key" v-model="extra[key]" :disabled="busy" @change="dirty=true">
              <option value="">未知</option>
              <option v-for="v in fields[key].kind==='boolean'?['是','否']:fields[key].choices" :key="v">{{v}}</option>
            </select>
            <input v-else :aria-label="'补充'+key" v-model="extra[key]" :disabled="busy" maxlength="120"
              :placeholder="fields?.[key]?.kind==='date'?'YYYY-MM-DD':'未知'" @input="dirty=true" />
          </label>
        </template>
      </div>
      <div class="controls submit">
        <button class="primary" :disabled="!text.trim() || busy || (comparing && !second.trim())">{{busy?'正在核验…':comparing?'开始对比':ask.length?'重新推理':'开始推理'}}</button>
        <button v-if="tables" type="button" :disabled="busy" @click="comparing=!comparing">{{comparing?'返回单项推理':'比较方案'}}</button>
        <button v-if="text || second" type="button" :disabled="busy" @click="text='';second=''">清空</button>
      </div>
    </form>
    <p v-if="error" role="alert" class="problem">{{error}}</p>
    <article v-if="pair && !dirty && !busy" aria-live="polite">
      <p class="hint">同一模型 v{{pair.revision}} 分别判断，不合并审批权限。</p>
      <p v-if="pair.departments.length">需复核部门 · {{pair.departments.join('、')}}</p>
      <p v-if="pair.unresolved.length" class="notice">方案 {{pair.unresolved.join('、')}} 待核实，不能据此执行。</p>
      <div class="row">
        <section v-for="(item,i) in pair.results" :key="i" class="sheet">
          <small>方案 {{i+1}} · {{item.subject}} {{item.department}}</small>
          <h4>{{item.message}}</h4>
          <p v-if="item.ask?.length">缺少 {{item.ask.join('、')}}</p>
          <p v-for="(line,j) in item.proof" :key="j">{{line.subject}} → {{line.predicate}} → {{line.target}}</p>
          <DecisionTrace v-if="item.decision" :plan="item.decision" />
          <details v-for="(e,j) in item.evidence" :key="j">
            <summary>{{e.filename}} · v{{e.version}}</summary><p class="source">{{e.quote ?? e.excerpt}}</p>
          </details>
          <button v-if="item.status==='review'" @click="handoff(item,pair.revision)">带入方案 {{i+1}} 预览</button>
        </section>
      </div>
    </article>
    <article v-if="result && !dirty && !busy" aria-live="polite">
      <div :class="uncertain?'notice':'note'">
        <small>模型 v{{result.revision}} {{result.department?' · '+result.department:''}}</small>
        <h3>{{result.message}}</h3>
        <p v-if="result.ask?.length">尚需核实 {{result.ask.join('、')}}</p>
        <button v-if="tables && result.status==='review'" @click="handoff(result,result.revision)">带入制度判断</button>
      </div>
      <h4>执行步骤</h4>
      <ol><li v-for="(step,i) in result.steps" :key="i">{{step}}</li></ol>
      <div v-if="result.proof?.length" class="sheet">
        <p v-for="(step,i) in result.proof" :key="i">
          <small>{{step.origin || '空间模型'}} {{step.number?'['+step.number+']':''}}</small>
          {{step.subject}} → {{step.predicate}} → <b>{{step.target}}</b>
        </p>
      </div>
      <DecisionTrace v-if="result.decision" :plan="result.decision" />
      <details v-for="(item,i) in result.evidence" :key="i" class="sheet" open>
        <summary>[{{i+1}}] {{item.filename}} · v{{item.version}} · {{item.location}}</summary>
        <p class="source">{{item.quote ?? item.excerpt}}</p>
      </details>
    </article>
  </section>
</template>
<style scoped>
.submit { margin-top:12px }
ol { padding-left:22px; margin:6px 0; color:#47665f }
.agent { padding-block:6px }
</style>
