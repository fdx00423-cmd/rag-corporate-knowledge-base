<script setup lang="ts">
import {onMounted,onBeforeUnmount,ref} from 'vue'
import {api,json,type DocumentRow} from './api'
import type {Review} from './domainForm'

type Job={id:string;state:string;document_id:string;filename:string;version:number;error?:string}
const props=defineProps<{base:string}>()
const emit=defineEmits<{review:[key:string|string[],data:Review]}>()
const chosen=ref<string[]>([])
const state:Record<string,string>={queued:'等待索引或建模',running:'正在抽取',ready:'待审核',failed:'未生成',approved:'已发布',discarded:'已丢弃'}
const documents=ref<DocumentRow[]>([])
const selected=ref('')
const items=ref<Job[]>([])
const page=ref(0)
const more=ref(false)
const busy=ref(false)
const error=ref('')
const removing=ref('')
const request=new AbortController()
const endpoint='/ontology/domain/drafts'
const query='?kb_id='+encodeURIComponent(props.base)
let timer:number|undefined
function schedule() {
  clearTimeout(timer)
  if(!request.signal.aborted && items.value.some(j=>j.state==='queued'||j.state==='running'))
    timer=window.setTimeout(()=>load(page.value),3000)
}
async function run(fn:()=>Promise<void>){
  if(busy.value)return
  busy.value=true;error.value=''
  try { await fn() }
  catch(e) {error.value=e instanceof Error?e.message:'读取草稿失败'}
  finally {busy.value=false;schedule()}
}
async function refresh(offset:number){
  const data=await api<{items:Job[];more:boolean}>(endpoint+query+'&offset='+offset,{signal:request.signal})
  items.value=data.items;more.value=data.more;page.value=offset
}
function load(offset=0){
  void run(async()=>{
    await refresh(offset)
    documents.value=(await api<DocumentRow[]>('/kbs/'+encodeURIComponent(props.base)+'/documents',{signal:request.signal})).filter(d=>d.status==='ready')
  })
}
function queue(id:string){
  const doc=documents.value.find(d=>d.id===id)
  if(!doc)return
  void run(async()=>{
    await api(endpoint,json('POST',{kb_id:props.base,document_id:id,version:doc.version}))
    await refresh(0)
  })
}
function open(job:Job){
  void run(async()=>{
    const draft=await api<Review>(endpoint+'/'+job.id+query,{signal:request.signal})
    emit('review',job.id,draft)
  })
}
function fuse(){
  void run(async()=>{
    const keys=[...chosen.value]
    const data=await api<Review>('/ontology/domain/fusion',{
      ...json('POST',{kb_id:props.base,draft_ids:keys}),signal:request.signal})
    emit('review',keys,data)
  })
}
function discard(job:Job){
  if(removing.value!==job.id){removing.value=job.id;return}
  void run(async()=>{
    await api(endpoint+'/'+job.id+query,{method:'DELETE'})
    chosen.value=chosen.value.filter(k=>k!==job.id)
    removing.value=''
    await refresh(page.value)
  })
}
onMounted(()=>load())
onBeforeUnmount(()=>{request.abort();clearTimeout(timer)})
</script>

<template>
  <section aria-label="建模草稿列表">
    <div class="block">
      <b>从已上传的资料生成草稿</b>
      <p>可核验的原文段落会交给已配置的聊天模型，用于提取对象、关系、适用范围、复核条件和例外。确认发布前仅总管理员可见。</p>
      <div class="line">
        <select v-model="selected" aria-label="选择建模资料">
          <option value="">选择已完成索引的文档</option>
          <option v-for="d in documents" :key="d.id" :value="d.id">{{d.filename}} · v{{d.version}}</option>
        </select>
        <button class="publish" :disabled="busy||!selected" @click="queue(selected)">生成 AI 草稿</button>
      </div>
    </div>
    <div class="line"><b>建模记录</b><button :disabled="busy" @click="load(page)">刷新进度</button></div>
    <template v-if="chosen.length || items.some(j=>j.state==='ready')">
      <p>勾选最多 8 份草稿，按勾选顺序合并同名对象及别名。只选一份也可补充已发布对象的属性。</p>
      <div class="line">
        <button class="publish" :disabled="busy||!chosen.length" @click="fuse">融合审核（{{chosen.length}}）</button>
        <button v-if="chosen.length" :disabled="busy" @click="chosen=[]">清空选择</button>
      </div>
    </template>
    <p role="alert" v-if="error">{{error}}</p>
    <p v-if="!items.length && !busy">暂无草稿。批量上传时也可以勾选「索引完成后生成 AI 建模草稿」。</p>
    <div v-for="job in items" :key="job.id" class="job">
      <div class="line">
        <input v-if="job.state==='ready'" type="checkbox" v-model="chosen" :value="job.id"
          :aria-label="'选择融合 '+job.filename" :disabled="busy||(chosen.length>=8&&!chosen.includes(job.id))" />
        <b>{{job.filename}} · v{{job.version}}</b>
        <span>{{state[job.state]}}</span>
        <button v-if="job.state==='ready'" :disabled="busy" class="publish" @click="open(job)">审核草稿</button>
        <button v-if="job.state==='failed'" :disabled="busy||!documents.some(d=>d.id===job.document_id)" @click="queue(job.document_id)">重新提取</button>
        <button v-if="!['approved','discarded'].includes(job.state)" class="minor" :disabled="busy" @click="discard(job)">
          {{removing===job.id?'确认丢弃':'丢弃'}}</button>
      </div>
      <p v-if="job.error">{{job.error}}</p>
    </div>
    <button v-if="page" :disabled="busy" @click="load(page-20)">上一页</button>
    <button v-if="more" :disabled="busy" @click="load(page+20)">下一页</button>
  </section>
</template>
<style scoped>
.job{border-top:1px solid #d7e5e0;padding:6px 0}
.job b{flex:1 1 170px}
.job span{color:#536c68;font-size:13px}
</style>
