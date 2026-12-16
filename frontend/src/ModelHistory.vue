<script setup lang="ts">
import {onBeforeUnmount,onMounted,ref} from 'vue'
import {api,json} from './api'

const sections={types:'类型',objects:'对象',paths:'路径',decisions:'决策表'}
const actions={added:'新增',removed:'移除',changed:'变更'}
type Edition={revision:number;actor:string;created_at:string;restored_from:number|null}
type Preview={target:number;changes:Record<keyof typeof sections,Record<keyof typeof actions,string[]>>
  bindings:{subject:string;filename:string;version:number;quote:string}[]
  analysis:{conflicts:{subject:string;rules:string[]}[];partial:string[]}}
const props=defineProps<{base:string;revision:number;editing:boolean}>()
const emit=defineEmits<{restored:[]}>()
const offset=ref(0)
const history=ref<{items:Edition[];more:boolean}>()
const preview=ref<Preview>()
const busy=ref(false)
const error=ref('')
let active=true
onBeforeUnmount(()=>{active=false})
async function run(action:()=>Promise<void>){
  if(busy.value)return
  busy.value=true
  error.value=''
  preview.value=undefined
  try{await action()}
  catch(e){error.value=e instanceof Error?e.message:'操作失败，请重新扫描'}
  finally{busy.value=false}
}
function load(start:number){
  void run(async()=>{
    history.value=await api('/ontology/domain/versions?kb_id='+encodeURIComponent(props.base)+'&offset='+start)
    offset.value=start
  })
}
function restore(target:number,confirm=false){
  if(confirm && (props.editing || preview.value?.target!==target || preview.value.analysis.conflicts.length))return
  void run(async()=>{
    const data=await api<Preview>('/ontology/domain/restore',json('POST',{kb_id:props.base,revision:props.revision,target,confirm}))
    if(confirm){if(active)emit('restored')}
    else preview.value=data
  })
}
onMounted(()=>load(0))
</script>
<template>
  <details v-if="revision" class="sheet" :aria-busy="busy">
    <summary>模型版本与恢复</summary>
    <p class="hint">恢复会发布新版本，保留历史版本和任务记录。原文和权限按当前状态重新校验。</p>
    <p v-if="editing" class="notice">请先处理空间建模中的编辑或操作，再确认恢复。</p>
    <p v-if="error" class="problem" role="alert">{{error}}</p>
    <template v-if="history">
      <p v-if="!history.items.length">尚无历史快照。下次发布变更时将保存当前版本。</p>
      <div v-for="item in history.items" :key="item.revision" class="controls">
        <span>v{{item.revision}} · {{item.actor}} · {{new Date(item.created_at).toLocaleString('zh-CN',{hour12:false})}}
          <template v-if="item.restored_from"> · 恢复自 v{{item.restored_from}}</template>
        </span>
        <button v-if="item.revision<revision" :disabled="busy" @click="restore(item.revision)">预览恢复 v{{item.revision}}</button>
        <small v-else>{{item.revision===revision?'当前版本':'已有更新，请重新扫描'}}</small>
      </div>
      <div class="controls" v-if="offset || history.more">
        <button :disabled="busy || !offset" @click="load(offset-10)">上一组版本</button>
        <button :disabled="busy || !history.more" @click="load(offset+10)">下一组版本</button>
      </div>
    </template>
    <div v-if="preview" class="note">
      <h4>将 v{{preview.target}} 的内容发布为 v{{revision+1}}</h4>
      <template v-for="(section,key) in sections" :key="key">
        <template v-for="(action,op) in actions" :key="op">
          <p v-if="preview.changes[key][op].length">{{action}}{{section}} · {{preview.changes[key][op].join('、')}}</p>
        </template>
      </template>
      <details class="sheet" v-for="binding in preview.bindings" :key="binding.subject">
        <summary>{{binding.subject}} · {{binding.filename}} · v{{binding.version}}</summary>
        <p class="source">{{binding.quote}}</p>
      </details>
      <p v-for="(c,i) in preview.analysis.conflicts" :key="i" class="problem">{{c.subject}} 存在冲突 · {{c.rules.join('、')}}</p>
      <p v-if="preview.analysis.partial.length" class="notice">部分组合未覆盖，请核对 {{preview.analysis.partial.join('、')}}</p>
      <button class="primary" :disabled="busy || editing || !!preview.analysis.conflicts.length" @click="restore(preview.target,true)">确认恢复为新版本</button>
    </div>
  </details>
</template>
