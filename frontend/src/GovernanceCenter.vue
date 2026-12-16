<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { api } from './api'
import type { Repair } from './domainForm'
import ModelHistory from './ModelHistory.vue'
import './ontologyTools.css'

const impacts={objects:'受影响对象',links:'字段与关系',paths:'关联路径',rules:'可能受影响的决策表'}
type Issue = {kind:string; level:string; subject:string; message:string; inputs?:Record<string,boolean|string>
  impact?:Record<keyof typeof impacts,string[]>}
type Scan = {revision:number; page:number; more:boolean; objects:number; tables:number; tasks:number; links:number; checked:number
  processes:number; steps:number; process_rules:number
  issues:Issue[]; repairs:Repair['repairs']}
const names:Record<string,string> = {origin:'对象来源变化',source:'依据失效',rule:'执行受阻',task:'任务变化',path:'路径缺失',
  multiple:'关系多值',partial:'覆盖不全',conflict:'规则冲突',unverified:'原文待核实'}
const props = defineProps<{base:string;departmental?:boolean;editing:boolean}>()
const emit = defineEmits<{stage:[data:Repair]; open:[to:'model'|'queue'];restored:[]}>()
const report = ref<Scan>()
const busy = ref(false)
const error = ref('')
const filter = ref('')
const issues = computed(()=>report.value?.issues.filter(i=>!filter.value || i.level===filter.value))
const errors = computed(()=>report.value?.issues.filter(i=>i.level==='error').length ?? 0)
async function scan(page=1){
  if (busy.value) return
  busy.value=true
  error.value=''
  filter.value=''
  report.value=undefined
  try { report.value=await api('/ontology/governance?kb_id='+encodeURIComponent(props.base)+'&page='+page) }
  catch(e){ error.value=e instanceof Error ? e.message : '扫描失败，请重试' }
  finally { busy.value=false }
}
onMounted(()=>scan())
</script>
<template>
  <section class="ontology-tool governance" aria-label="本体自动治理中心" :aria-busy="busy">
    <header>
      <h3>本体自动治理中心</h3>
      <button :disabled="busy" @click="scan()">{{busy?'正在核验…':'重新扫描'}}</button>
    </header>
    <p v-if="error" role="alert" class="problem">{{error}}</p>
    <template v-if="report">
      <small>模型 v{{report.revision}} · {{report.objects}} 个对象 · {{report.tables}} 张表 · 同级规则试算 {{report.checked}} 组</small>
      <p v-if="report.processes">已核验 {{report.processes}} 个流程、{{report.steps}} 个环节和 {{report.process_rules}} 条演示规则。可在「业务对象 → 全业务流程」逐项试算。</p>
      <div class="controls" v-if="report.more || report.page>1">
        <small>文档关系和未结任务按页核查 · 第 {{report.page}} 页</small>
        <button :disabled="report.page===1" @click="scan(report.page-1)">上一页</button>
        <button :disabled="!report.more" @click="scan(report.page+1)">下一页</button>
      </div>
      <div class="numbers">
        <div><b>{{errors}}</b>需处理</div><div><b>{{report.issues.length-errors}}</b>提醒</div>
        <div><b>{{report.links}}</b>文档关系候选</div><div><b>{{report.tasks}}</b>核查未结任务</div>
      </div>
      <ModelHistory v-if="!departmental" :base="base" :revision="report.revision" :editing="editing" @restored="emit('restored')" />
      <div v-if="report.repairs.length" class="note">
        <h4>可更新 {{report.repairs.length}} 处制度绑定</h4>
        <p>同一文件的新版本中只有一个段落与原文完全相同。请核对新版适用范围与例外，载入后仍需校验并确认发布。</p>
        <details v-for="item in report.repairs" :key="item.subject" class="sheet">
          <summary>{{item.subject}} · {{item.source.filename}} · v{{item.old_version}} → v{{item.source.version}}</summary>
          <p>{{item.source.location}}</p><p class="source">{{item.source.quote}}</p>
        </details>
        <button class="primary" @click="emit('stage',{revision:report.revision,repairs:report.repairs})">载入修复建议</button>
      </div>
      <p v-if="!report.issues.length" class="note">本次检查范围内未发现问题。</p>
      <div v-else class="controls">
        <button v-for="(label,key) in {'':'全部',error:'需处理',warning:'提醒'}" :key="key"
          :aria-pressed="filter===key" @click="filter=key">{{label}}</button>
      </div>
      <article v-for="(item,i) in issues" :key="i" :class="item.level==='error'?'problem':'notice'">
        <b>{{names[item.kind]}} · {{item.subject}}</b>
        <p>{{item.message}}</p>
        <div v-if="item.impact">
          <template v-for="(label,key) in impacts" :key="key">
            <p v-if="item.impact[key].length">{{label}} · {{item.impact[key].join('、')}}</p>
          </template>
        </div>
        <p v-if="item.inputs">复现输入　{{Object.entries(item.inputs).map(([k,v])=>k+' = '+(v===true?'是':v===false?'否':v)).join('，') || '留空'}}</p>
        <button v-if="item.kind==='task'" @click="emit('open','queue')">查看执行记录</button>
        <button v-else-if="['origin','source','conflict','path'].includes(item.kind)" @click="emit('open','model')">打开空间建模</button>
      </article>
      <p class="hint">进入本页时自动检查。扫描不修改模型、原文或任务。</p>
    </template>
  </section>
</template>
