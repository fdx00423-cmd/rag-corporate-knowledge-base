<script setup lang="ts">
import {computed, onMounted, ref} from 'vue'
import {api} from './api'
import './ontologyTools.css'

const labels={same:'判断一致',changed:'结论变化',basis:'依据变化',blocked:'待核实'}
type State=keyof typeof labels
type Item={key:string; subject:string; closed:string; original:string; current:string; state:State
  source_version:number; inputs:Record<string,string>}
type Replay={revision:number; checked_at:string; counts:Record<State,number>; items:Item[]; more:boolean
  invalid:string[]; impacted_sources:number; open_affected:number}
const props=defineProps<{base:string}>()
const emit=defineEmits<{governance:[]}>()
const report=ref<Replay>()
const busy=ref(false)
const error=ref('')
const term=ref('')
const state=ref('')
const rows=computed(()=>report.value?.items.filter(r=>(!state.value || r.state===state.value) &&
  r.subject.includes(term.value.trim())))
async function refresh(force=false){
  if(busy.value)return
  busy.value=true
  error.value=''
  report.value=undefined
  try{
    report.value=await api<Replay>('/ontology/rechecks?kb_id='+encodeURIComponent(props.base)+'&force='+force,{method:'POST'})
  }catch(e){error.value=e instanceof Error?e.message:'回放失败，请刷新'}
  finally{busy.value=false}
}
onMounted(refresh)
</script>

<template>
  <section aria-label="本地业务回放" :aria-busy="busy">
    <header>
      <h4>已验收案例 · 本地回放</h4>
      <button :disabled="busy" @click="refresh(true)">{{busy?'正在重算…':'重新回放'}}</button>
    </header>
    <p class="hint">仅在本空间重算，隐藏单号、人员、引用对象和文本输入。金额和数量仍可见。历史结论只用于比较变化，不参与准确率统计。</p>
    <p v-if="error" class="problem" role="alert">{{error}}</p>
    <template v-if="report">
      <small>当前模型 v{{report.revision}} · {{new Date(report.checked_at).toLocaleString('zh-CN',{hour12:false})}}</small>
      <div v-if="report.invalid.length || report.impacted_sources" class="notice">
        <p>有 {{report.invalid.length}} 张表的依据失效，{{report.impacted_sources}} 份对象来源变化，可能影响 {{report.open_affected}} 条未结任务。</p>
        <button @click="emit('governance')">核查影响范围</button>
      </div>
      <p v-if="!report.items.length" class="note">暂无已验收案例。任务验收后会自动纳入回放。</p>
      <template v-else>
        <div class="numbers">
          <div v-for="(label,key) in labels" :key="key"><b>{{report.counts[key]}}</b>{{label}}</div>
        </div>
        <div class="row">
          <label>筛选事项<input v-model="term" maxlength="60" placeholder="如 采购风险复核" /></label>
          <label>回放结果<select v-model="state"><option value="">全部</option>
            <option v-for="(label,key) in labels" :key="key" :value="key">{{label}}</option>
          </select></label>
        </div>
        <p v-if="report.more" class="hint">本次仅展示最近验收的 100 条案例。</p>
        <p v-if="!rows?.length" class="hint">没有匹配的案例。</p>
        <details v-for="item in rows" :key="item.key" :class="item.state==='same'?'sheet':'notice'"
          :open="item.state!=='same'">
          <summary>{{labels[item.state]}} · {{item.subject}} · {{item.closed}}</summary>
          <p>当时 {{item.original}}　→　当前 {{item.current}}</p>
          <p>{{Object.entries(item.inputs).map(([key,v])=>key+' '+v).join('，')}}</p>
          <small>匿名编号 {{item.key}} · 验收依据 v{{item.source_version}}</small>
        </details>
      </template>
    </template>
  </section>
</template>
