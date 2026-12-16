<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { OfficeBuilding, Refresh } from '@element-plus/icons-vue'
import { ElMessageBox } from 'element-plus'
import { api, ApiError, json, roleNames, type Knowledge, type User } from './api'
import { useLiveRefresh } from './liveRefresh'
import EnvironmentWorkOrder from './EnvironmentWorkOrder.vue'
import { orderStates, type AlarmTarget, type OrderState } from './environmentWorkOrders'

type Person = User & {active:number}
type Dept = {id:string;name:string;hours:number;parent_id:string|null}
type Entry = {id:string;department:string;title:string;details:string;label:string;kind:string;status:string;stage:string
  applicant?:string;handler?:string;peer?:string;handoff?:string;peer_view?:boolean;due?:number;overdue:boolean;escalated:number
  actions:string[];revision:number;history:{actor:string;action:string;at:number;note:string}[]}
type Device = {id:string;name:string;mode:string;location:string;last_seen:number;department:string|null
  temperature:number|null;humidity:number|null;primary_id:number|null;backup_id:number|null}
type Desk = {gap_reviews:{id:string;topic:string;revision:number;submitted_by:string;submission_note:string
  document_refs:{id:string;version:number;filename?:string}[];revalidation_reason:string|null}[];people:Person[];departments:Dept[];names:string[];items:Entry[];actions:Record<string,string>;duties:Record<string,string>
  grants:{id:string;department:string;username:string;granted_by:string;expires:number;duty:string}[]
  tickets:{id:string;revision:number;question:string;status:string;assignee_id:number;assignee:string}[]
  alerts:{kind:string;item_id:string;tier:number;department:string;created_at:number}[]
  devices:Device[];alarms:(AlarmTarget & {device_name:string;metric:string;reading:number;state:OrderState;owner:string})[]}
const props=defineProps<{user:User;books:Knowledge[]}>()
const emit=defineEmits<{space:[id:string];decisions:[];tickets:[];'auth-expired':[]}>()
const admin=props.user.role==='admin'
const manager=props.user.role==='department_manager'
const operator=props.user.role==='department_admin'
const dept=props.user.department
const title=admin?'组织架构中心':manager||operator?'部门自治工作台':'我的业务申请'
const showing=ref(false), busy=ref(false), archived=ref(false)
const data=ref<Desk>(), alarm=ref<AlarmTarget|null>(null)
const error=ref(''),message=ref(''),tab=ref(admin?'team':'queue')
const selected=ref(''),note=ref(''),preview=ref(''),executor=ref<number>()
const team=ref(admin?'':dept||'')
const file=ref<File>(), kb=ref(''),space=ref('')
const app=reactive({title:'',details:'',peer:'',handoff:'',critical:false})
const suggestedTitle=computed(()=>Array.from(app.details.trim().split(/[。！？\r\n]/,1)[0]).slice(0,60).join(''))
const org=reactive({name:'',parent_id:null as string|null,hours:24})
const grant=reactive({uid:0,duty:'business',hours:24})
const transfer=ref<Record<string,number>>({})
const gapNotes=ref<Record<string,string>>({})
function reviewGap(gap:Desk['gap_reviews'][number], action:string){
  void run(async()=>{
    await api('/admin/knowledge-gaps/'+encodeURIComponent(gap.id),json('PATCH',{action,revision:gap.revision,note:gapNotes.value[gap.id]}))
    message.value=action==='approve'?'原问题复验通过，缺口已关闭':'已退回补充'
    await load()
  })
}
const target=ref<Device>()
const teams=computed(()=>data.value?.names||[])
const members=computed(()=>data.value?.people.filter(p=>p.department===team.value && p.role!=='admin')||[])
const leaders=(name:string)=>data.value?.people.filter(p=>p.active && p.department===name && p.role==='department_manager').map(p=>p.username).join('、')
const executors=(name:string|null)=>data.value?.people.filter(p=>p.active && p.department===name && ['user','department_admin'].includes(p.role))||[]
const operators=computed(()=>members.value.filter(p=>p.active && p.role==='department_admin'))
const items=computed(()=>data.value?.items||[])
const tabs=computed(()=>[
  ...(admin?[['team','组织与授权']]:[]),
  ['queue',admin?'异常审批':'审批与执行'],
  ...(!admin&&dept?[['apply','发起申请']]:[]),
  ...(manager||operator?[['team','部门成员'],['knowledge','知识与模型'],['tickets','人工工单']]:[]),
  ...(manager||operator||admin?[['devices','设备值班']]:[]),
])
const enabledBooks=computed(()=>props.books.filter(b=>!b.deleting))
const format=(ts?:number)=>ts?new Date(ts*1000).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit'}):'—'
const path='/organization'
let generation=0
function resetDetail(){
  selected.value=preview.value=note.value=''
  executor.value=undefined
}
function pick(name:string){
  team.value=name
  const d=data.value?.departments.find(d=>d.name===name)
  org.name=name;org.parent_id=d?.parent_id||null;org.hours=d?.hours??24
  grant.uid=0
}
async function load(){
  const id=++generation
  const d=await api<Desk>(path+'/desk?archived='+archived.value)
  if(id!==generation||!showing.value)return
  data.value=d
  if(admin&&!team.value)pick(d.names[0]||'')
}
async function run(action:()=>Promise<void>){
  if(busy.value)return
  error.value=message.value=''
  busy.value=true
  try {await action()}
  catch(e){
    if(e instanceof ApiError && e.status===401){showing.value=false;emit('auth-expired')}
    error.value=e instanceof Error?e.message:'操作失败，请刷新'
  } finally {busy.value=false}
}
function refresh(){resetDetail();target.value=undefined;void run(load)}
function open(){
  data.value=undefined;showing.value=true;archived.value=false
  if(admin)team.value=''
  tab.value=admin?'team':'queue'
  kb.value=enabledBooks.value.find(b=>b.visibility==='department')?.id||enabledBooks.value[0]?.id||''
  refresh()
}
function navigate(to:string){
  error.value=message.value=''
  tab.value=to;resetDetail();target.value=undefined
  if(archived.value){archived.value=false;refresh()}
}
function mutate(route:string,options:RequestInit,success:string,after?:(result:{id:string;stage?:string})=>void){
  void run(async()=>{
    ++generation
    const result=await api<{id:string;stage?:string}>(path+route,options)
    resetDetail()
    after?.(result)
    message.value=route==='/requests'&&result.stage==='review'?'申请已提交，已自动分派给本部门管理员，待负责人审批':success
    await load()
  })
}
function apply(){
  mutate('/requests',json('POST',{...app,title:app.title||suggestedTitle.value,peer:app.peer||null,handoff:app.peer?app.handoff:null}),'申请已提交',()=>{
    Object.assign(app,{title:'',details:'',peer:'',handoff:'',critical:false})
    navigate('queue')
  })
}
function toggle(item:Entry){
  const was=selected.value
  resetDetail()
  if(was===item.id)return
  selected.value=item.id
  if(item.actions.includes('accept')){
    const candidates=executors(item.department)
    if(candidates.length===1)executor.value=candidates[0].id
  }
  if(item.due && item.kind!=='business'){
    void run(async()=>{preview.value=(await api<{content:string}>(path+'/requests/'+item.id+'/preview')).content})
  }
}
function decide(item:Entry,action:string){
  mutate('/requests/'+item.id,json('PATCH',{action,revision:item.revision,note:note.value,
    executor:['accept','assign'].includes(action)?executor.value:undefined}),'已记录办理结果')
}
async function appoint(p:Person,role:string){
  try {await ElMessageBox.confirm('将 '+p.username+' 设为'+roleNames[role as User['role']]+'，原登录和临时授权将失效。','确认岗位调整')}
  catch{return}
  mutate('/members/'+p.id,json('PATCH',{role,previous:p.role,department:p.department}),'岗位已调整')
}
function submitFile(){
  if(!file.value||!kb.value)return
  const form=new FormData()
  form.append('file',file.value);form.append('kb_id',kb.value)
  mutate('/policies',{method:'POST',body:form},'资料已送审，审核通过后进入索引队列',()=>{
    file.value=undefined;navigate('queue')
  })
}
function saveDuty(){
  if(!target.value)return
  const {id,department,primary_id,backup_id}=target.value
  mutate('/devices/'+id,json('PUT',{department,primary_id,backup_id}),'点位值班已更新',()=>{target.value=undefined})
}
function onFile(event:Event){file.value=(event.target as HTMLInputElement).files?.[0]}
useLiveRefresh(async()=>{
  if(showing.value&&!busy.value&&!selected.value&&!archived.value&&!target.value&&['queue','devices','tickets'].includes(tab.value))await load()
},15000)
</script>

<template>
  <button class="nav-item admin-nav" type="button" @click="open"><OfficeBuilding aria-hidden="true"/>{{title}}</button>
  <el-dialog v-model="showing" :title="title" width="min(1020px,96vw)" top="5vh" append-to-body destroy-on-close
    :close-on-click-modal="false" @closed="alarm=null;file=undefined;data=undefined">
    <section class="org" :aria-busy="busy">
      <header>
        <div><strong>{{admin?'全企业':dept||'未分配部门'}}</strong> · {{roleNames[user.role]}}</div>
        <button :disabled="busy" @click="refresh"><Refresh/>刷新</button>
      </header>
      <nav>
        <button v-for="[id,name] in tabs" :key="id" :aria-pressed="tab===id" :disabled="busy" @click="navigate(id)">
          {{name}}<span v-if="id==='knowledge'&&data?.gap_reviews.length">{{data.gap_reviews.length}}</span><span v-if="id==='queue'&&!archived&&items.length">{{items.length}}</span>
        </button>
      </nav>
      <p v-if="error" class="warn" role="alert">{{error}}</p>
      <p v-if="message" class="good" role="status">{{message}}</p>
      <p v-if="busy&&!data" class="empty">正在读取部门权限和待办…</p>
      <fieldset v-if="data" :disabled="busy">
        <template v-if="tab==='team'">
          <div class="split">
            <aside v-if="admin" aria-label="部门列表">
              <div class="line"><b>企业 · {{teams.length}} 个部门</b><button @click="pick('')">＋ 新建</button></div>
              <button v-for="name in teams" :key="name" :aria-pressed="team===name" @click="pick(name)">
                <strong>{{name}}</strong><small :class="{missing:!leaders(name)}">{{leaders(name)||'待任命负责人'}}</small>
              </button>
            </aside>
            <div class="body">
              <form v-if="admin" class="row" @submit.prevent="mutate('/departments',json('PUT',org),'组织信息已保存',()=>team=org.name.trim())">
                <label>部门名称<input required v-model="org.name" maxlength="80" :readonly="!!team" placeholder="填写新部门名称"></label>
                <label>上级部门<select v-model="org.parent_id"><option :value="null">企业直属</option>
                  <option v-for="d in data.departments.filter(d=>d.name!==team)" :key="d.id" :value="d.id">{{d.name}}</option>
                </select></label>
                <label>每步时限（小时）<input v-model.number="org.hours" type="number" min="1" max="168" required></label>
                <button class="accent">{{team?'保存设置':'创建部门'}}</button>
              </form>
              <template v-if="team">
                <h3>{{team}} · {{members.length}} 人</h3>
                <p v-if="!members.length" class="muted">该部门尚无成员，请在管理工作台新建账号或调整员工归属。</p>
                <p v-else-if="!leaders(team)" class="warn">暂无在职负责人，缺少独立审核人的事项将升级到平台。</p>
                <article v-for="p in members" :key="p.id" class="line">
                  <div><strong>{{p.username}}</strong><small>{{roleNames[p.role]}}{{p.active?'':' · 已停用'}}</small></div>
                  <div v-if="p.active&&(admin||manager&&p.role!=='department_manager')" class="buttons">
                    <button v-if="admin&&p.role!=='department_manager'" @click="appoint(p,'department_manager')">任命负责人</button>
                    <button v-if="p.role!=='department_admin'" @click="appoint(p,'department_admin')">设为管理员</button>
                    <button v-if="p.role!=='user'" @click="appoint(p,'user')">设为员工</button>
                  </div>
                </article>
                <h3>岗位授权与临时代理</h3>
                <form v-if="manager||admin" class="row" @submit.prevent="mutate('/grants',json('POST',grant),'岗位已授权')">
                  <label>代理人<select v-model="grant.uid"><option :value="0">选择部门管理员</option>
                    <option v-for="p in operators" :key="p.id" :value="p.id">{{p.username}}</option></select></label>
                  <label>范围<select v-model="grant.duty"><option v-for="(name,id) in data.duties" :key="id" :value="id">{{name}}</option></select></label>
                  <label>有效小时<input v-model.number="grant.hours" type="number" min="1" max="720" required></label>
                  <button :disabled="!grant.uid" class="accent">授权</button>
                </form>
                <article v-for="g in data.grants.filter(g=>g.department===team)" :key="g.id" class="line">
                  <div>{{g.username}} · {{data.duties[g.duty]}}<small>{{g.granted_by}} 授权 · {{format(g.expires)}} 到期</small></div>
                  <button v-if="manager||admin" @click="mutate('/grants/'+g.id,{method:'DELETE'},'已收回授权')">收回</button>
                </article>
                <p class="muted">代理仅限所选岗位，不能审核本人提交的事项。到期、调岗或停用后自动失效。</p>
              </template>
            </div>
          </div>
        </template>
        <template v-else-if="tab==='queue'">
          <div class="line">
            <h3>{{archived?'最近办结':admin?'升级到平台的事项':'当前事项'}} · {{items.length}}</h3>
            <button @click="archived=!archived;refresh()">{{archived?'返回待办':'查看已办'}}</button>
          </div>
          <template v-if="!archived">
            <p v-for="a in data.alerts" :key="a.kind+a.item_id" class="warn">
              {{a.department}} · {{a.kind}} {{a.item_id.slice(0,8)}} · {{format(a.created_at)}} 升级至{{a.tier===2?'平台':'部门负责人'}}
            </p>
          </template>
          <div v-if="!items.length" class="empty">
            <strong>{{archived?'暂无已办记录':!dept&&!admin?'尚未分配部门':'暂无待办事项'}}</strong>
            <p v-if="!archived">{{admin?'重大异常、缺少审核人或超时升级的事项会显示在这里。':dept?'可发起业务申请，或在此跟踪办理进度。':'请联系平台管理员分配所属部门。'}}</p>
          </div>
          <article v-for="item in items" :key="item.id" class="entry">
            <button class="summary" :aria-expanded="selected===item.id" @click="toggle(item)">
              <div><strong>{{item.title}}</strong>
                <small>{{item.label}} · {{item.department}}{{item.applicant?' · '+item.applicant:''}}
                  {{item.handler?' · 执行人 '+item.handler:''}}</small>
              </div>
              <div><b :class="{missing:item.escalated||item.overdue}">{{item.escalated?'已升级 · ':''}}{{item.status}}</b>
                <small v-if="item.due">{{format(item.due)}} {{item.overdue?'已超时':'到期'}}</small>
              </div>
              <span>{{selected===item.id?'收起':'查看'}}</span>
            </button>
            <div v-if="selected===item.id" class="body detail">
              <p class="text">{{item.details}}</p>
              <p v-if="item.peer" class="good">仅向{{item.peer}}共享「{{item.handoff}}」</p>
              <pre v-if="preview">{{preview}}</pre>
              <div class="log" v-for="(e,i) in item.history" :key="i">
                <small>{{format(e.at)}} · {{e.actor}} · {{e.action}}</small><p>{{e.note}}</p>
              </div>
              <template v-if="item.actions.length">
                <label v-if="item.actions.some(a=>['accept','assign'].includes(a))">执行人
                  <select v-model="executor"><option :value="undefined">选择本部门执行人</option>
                    <option v-for="p in executors(item.department)" :key="p.id" :value="p.id">{{p.username}}</option>
                  </select>
                </label>
                <label>办理意见<textarea v-model.trim="note" rows="2" maxlength="500" placeholder="填写理由、核实依据或执行结果"></textarea></label>
                <div class="buttons">
                  <button v-for="action in item.actions" :key="action" :class="{accent:['approve','accept','submit'].includes(action)}"
                    :disabled="!note||(['accept','assign'].includes(action)&&!executor)||(action==='approve'&&item.kind!=='business'&&!preview)"
                    @click="decide(item,action)">
                    {{action==='approve'&&item.kind!=='business'?'审核并发布':action==='approve'&&item.stage==='verify'?'验收完成':data.actions[action]}}
                  </button>
                </div>
              </template>
            </div>
          </article>
        </template>
        <form v-else-if="tab==='apply'" class="body form" @submit.prevent="apply">
          <h3>{{dept}} · 业务申请</h3>
          <p class="muted">普通员工提交本部门常规申请时，若有唯一在职管理员和独立负责人，系统自动指定管理员执行并送审。会签、重大事项等由人工受理。</p>
          <label>申请说明<textarea v-model.trim="app.details" required rows="4" maxlength="3000" placeholder="说明需求、依据与交付要求"></textarea></label>
          <label>事项名称<input v-model.trim="app.title" maxlength="120" :placeholder="suggestedTitle||'默认使用申请说明的首句，可另填'"></label>
          <label>会签部门<select v-model="app.peer"><option value="">仅本部门</option>
            <option v-for="name in teams.filter(n=>n!==dept)" :key="name">{{name}}</option>
          </select></label>
          <label v-if="app.peer">对外共享的交接摘要<textarea v-model.trim="app.handoff" required maxlength="500" rows="3" placeholder="会签方只能查看此摘要，请填写必要信息"></textarea></label>
          <label class="check"><input type="checkbox" v-model="app.critical">重大异常，同时上报平台</label>
          <div><button class="accent" :disabled="!(app.title||suggestedTitle)||!app.details||!!app.peer&&!app.handoff">提交申请</button></div>
        </form>
        <div v-else-if="tab==='knowledge'" class="body form">
          <template v-if="data.gap_reviews.length">
            <h3>待复核知识缺口 · {{data.gap_reviews.length}}</h3>
            <article v-for="g in data.gap_reviews" :key="g.id" class="body">
              <b>{{g.topic}} · {{g.submitted_by}}</b><p>{{g.submission_note}}</p>
              <small v-for="doc in g.document_refs" :key="doc.id">依据 {{doc.filename||'原文已变更'}} · 版本 {{doc.version}}</small>
              <p v-if="g.revalidation_reason" class="warn">{{g.revalidation_reason}}</p>
              <label>复核意见<input v-model.trim="gapNotes[g.id]" maxlength="500"></label>
              <div class="buttons">
                <button class="accent" :disabled="!gapNotes[g.id]" @click="reviewGap(g,'approve')">复核并按原权限复验</button>
                <button :disabled="!gapNotes[g.id]" @click="reviewGap(g,'return')">退回补充</button>
              </div>
            </article>
          </template>
          <h3>部门资料送审</h3>
          <p class="muted">审核通过后开始索引。即使选择公共空间，资料仍仅对{{dept}}及平台管理员可见。</p>
          <form class="body" @submit.prevent="submitFile">
            <label>业务空间<select v-model="kb" required>
              <option v-for="b in enabledBooks" :key="b.id" :value="b.id">{{b.name}} · {{b.department||'公共空间'}}</option>
            </select></label>
            <label>选择文件<input type="file" required accept=".pdf,.md,.markdown,.txt,.docx,.xlsx" @change="onFile"></label>
            <div><button class="accent" :disabled="!file||!kb">提交资料审核</button></div>
          </form>
          <hr>
          <h3>部门专属空间</h3>
          <p class="muted">在专属空间编辑业务对象、规则和 AI 草稿。提交后可在审批与执行中跟踪模型版本。</p>
          <form v-if="manager" class="row" @submit.prevent="mutate('/spaces',json('POST',{name:space}),'空间已创建',r=>{space='';kb=r.id;emit('space',r.id)})">
            <label>空间名称<input v-model.trim="space" maxlength="80" required></label><button>创建部门空间</button>
          </form>
          <div><button @click="showing=false;emit('decisions')">进入决策与执行 →</button></div>
        </div>
        <template v-else-if="tab==='tickets'">
          <div class="line"><h3>未结工单 · {{data.tickets.length}}</h3>
            <button v-if="operator" @click="showing=false;emit('tickets')">进入工单处理 →</button></div>
          <p v-if="!data.tickets.length" class="empty">当前没有等待接单或答复的工单。</p>
          <article v-for="t in data.tickets" :key="t.id" class="line">
            <div><strong>{{t.question}}</strong><small>{{t.id.slice(0,8)}} · {{t.status==='pending'?'待接单':'办理中'}} · {{t.assignee||'未分派'}}</small></div>
            <div class="buttons" v-if="manager">
              <select v-model="transfer[t.id]" aria-label="转派给"><option :value="undefined">选择管理员</option>
                <option v-for="p in operators.filter(p=>p.id!==t.assignee_id)" :key="p.id" :value="p.id">{{p.username}}</option>
              </select>
              <button :disabled="!transfer[t.id]" @click="mutate('/tickets/'+t.id,json('PATCH',{uid:transfer[t.id],revision:t.revision}),'工单已转派',()=>transfer={})">转派</button>
            </div>
          </article>
        </template>
        <template v-else-if="tab==='devices'">
          <h3>待处理报警 · {{data.alarms.length}}</h3>
          <article v-for="a in data.alarms" :key="a.id" class="line">
            <div><strong>{{a.device_name}} · {{a.reading}}{{a.metric==='temperature'?'℃':'%RH'}}</strong>
              <small>{{a.id.slice(0,8)}} · {{orderStates[a.state]}} · {{a.owner||'待派工'}}</small></div>
            <button @click="alarm=a">查看维修单</button>
          </article>
          <h3>监测点位 · {{data.devices.length}}</h3>
          <p v-if="!data.devices.length" class="empty">暂无授权点位。平台管理员可在组织架构中心设置点位归属。</p>
          <article v-for="d in data.devices" :key="d.id">
            <div class="line">
              <div><strong>{{d.name}}</strong> · {{d.location}} · {{d.mode==='live'?'实测':'模拟'}}
                <small>{{d.department||'待分配部门'}} · 主值 {{data.people.find(p=>p.id===d.primary_id)?.username||'未设'}} · 备值 {{data.people.find(p=>p.id===d.backup_id)?.username||'未设'}}</small>
              </div>
              <div><b>{{d.temperature??'—'}} ℃　{{d.humidity??'—'}} %RH</b><small>上报 {{format(d.last_seen)}}</small></div>
              <button v-if="admin||manager" @click="target=target?.id===d.id?undefined:{...d}">{{target?.id===d.id?'取消':'设置值班'}}</button>
            </div>
            <form v-if="target&&target.id===d.id" class="row" @submit.prevent="saveDuty">
              <label v-if="admin">责任部门<select v-model="target.department" required @change="target.primary_id=target.backup_id=null">
                <option v-for="name in teams" :key="name">{{name}}</option>
              </select></label>
              <label>主值<select v-model="target.primary_id"><option :value="null">不设主值</option>
                <option v-for="p in executors(target.department)" :key="p.id" :value="p.id">{{p.username}}</option></select></label>
              <label>备值<select v-model="target.backup_id"><option :value="null">不设备值</option>
                <option v-for="p in executors(target.department)" :key="p.id" :value="p.id">{{p.username}}</option></select></label>
              <button class="accent">保存值班</button>
              <small>更换主值会清除原通知邮箱，邮件提醒需在环境监测中重新配置。</small>
            </form>
          </article>
        </template>
      </fieldset>
      <EnvironmentWorkOrder :alarm="alarm" @close="alarm=null" @changed="refresh" @auth-expired="emit('auth-expired')" />
    </section>
  </el-dialog>
</template>

<style scoped>
.org{color:#193438;font-size:14px;line-height:1.55;overflow-wrap:anywhere}
.org fieldset{border:0;margin:0;padding:14px 3px;max-height:65dvh;overflow:auto;min-width:0}
.org header,.line,.buttons,.row,.org nav,.summary{display:flex;align-items:center;flex-wrap:wrap;gap:10px}
.org header,.line,.summary{justify-content:space-between}
.org header{background:#edf6f2;padding:10px 16px;border-radius:10px;color:#28554d}
.org nav{border-bottom:1px solid #d7e5e1;gap:2px;padding:10px 0}
.org button,.org select,.org input,.org textarea{font:inherit;padding:7px 12px;color:inherit;background:white;border:1px solid #cadcd6;border-radius:7px;min-width:0;max-width:100%}
.org button{cursor:pointer;color:#086e61;font-weight:600}
.org button:hover:not(:disabled),.org button[aria-pressed=true]{background:#e3f2ec;color:#075347}
.org button.accent{background:#08796c;color:#fff;border-color:#08796c}
.org button.accent:hover:not(:disabled){background:#115e55;color:#fff}
.org button:disabled{opacity:.5;cursor:default}
.org button svg{width:15px;vertical-align:-2px;margin-right:5px}
.org nav button,.org aside button{border:0}
.org nav span{margin-left:7px;color:#984318}
.org h3{font-size:16px;line-height:1.4;margin:10px 0}
.org article{border-bottom:1px solid #e2ebe7;padding:12px 4px}
.org small,.muted,.empty{display:block;color:#5f756f;font-size:13px}
.org small{margin-top:4px}
.org .missing,.warn{color:#a04b1c}
.warn,.good{padding:9px 12px;background:#fff4e8;margin:8px 0;border-radius:7px}
.good{background:#e6f6ec;color:#10604f}
.empty{padding:44px 16px;text-align:center}
.empty strong{font-size:16px;color:#294c45;display:block;margin-bottom:7px}
.split{display:flex;gap:22px;align-items:flex-start}
.split aside{flex:0 0 215px;padding-right:14px;border-right:1px solid #dce7e3;display:grid;gap:4px}
.split aside>button{text-align:left;display:flex;justify-content:space-between;gap:5px;align-items:center;flex-wrap:wrap}
.split aside small{margin:0;font-weight:400}
.body{display:grid;gap:12px;flex:1;min-width:0;grid-template-columns:minmax(0,1fr)}
.org label{display:grid;font-size:13px;font-weight:600;gap:4px;min-width:0}
.org label.check{display:flex;align-items:center}
.org label>*{font-size:14px;font-weight:400}
.org textarea{resize:vertical}
.row{background:#f4f8f7;padding:14px;align-items:flex-end;border-radius:10px}
.row label{flex:1 1 122px}
.row small{width:100%}
.org .entry{padding:0}
.org .summary{width:100%;display:grid;grid-template-columns:1fr auto auto;text-align:left;border:0;color:#1e3935;padding:14px 8px}
.summary span,.summary b{font-size:13px;color:#08796c}
.detail{padding:14px;background:#f5f8f7}
.org pre,.text{white-space:pre-wrap;overflow-wrap:anywhere}
.org pre{padding:14px;background:white;max-height:35vh;overflow:auto;font-size:14px;line-height:1.7}
.log{border-left:2px solid #bddacf;padding-left:12px}
.form{max-width:720px;margin:0 auto}
.org hr{border:0;border-top:1px solid #dce7e3;width:100%}
@media(max-width:720px){
  .form{gap:8px}
  .form h3{margin-block:4px}
  .split{display:block}
  .split aside{display:flex;flex-wrap:wrap;max-height:154px;overflow:auto;border:0;margin-bottom:12px;padding:0}
  .split aside .line{width:100%}
  .split aside>button{font-size:13px;padding:6px}
  .split aside small{display:none}
  .org nav button{padding:7px;font-size:13px}
  .org fieldset{max-height:calc(90dvh - 210px)}
  .org .summary{grid-template-columns:1fr auto}
  .summary span{display:none}
}
</style>
