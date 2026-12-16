<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { ElMessageBox } from 'element-plus'
import { Connection, Search, Refresh } from '@element-plus/icons-vue'
import { api, ApiError, json, type Citation, type Knowledge } from './api'
import ReasoningAgent from './ReasoningAgent.vue'
import ProcessCatalog from './ProcessCatalog.vue'

type Triple = { subject:string; predicate:string; target:string }
type Edge = Triple & {
  id:string; subject_id:string; target_id:string; origin:'manual'|'inferred'|'document'|'retention'|'model'|'process'
  scalar?:boolean; automatic?:boolean
  tasks?:{id:string; case_ref:string; state:string}[]
  citation?:Citation; quote?:string; proof?:(Triple & {citation?:Citation})[]; rule_id?:string
}
type Result = { links:Edge[]; limit:number; more:boolean; predicates:string[]; skipped:number; question?:string[]; warning?:string }
const props = defineProps<{ space:Knowledge; admin:boolean }>()
const emit = defineEmits<{ source:[item:Citation]; decision:[id:string, task?:string]; ask:[q:string]; documents:[]; 'auth-expired':[] }>()
const draft = ref('')
const search = ref('')
const start = ref(0)
const result = ref<Result>()
const active = ref('')
const loading = ref(false)
const failure = ref('')
const editing = ref(false)
const reasoning = ref(false)
const catalog = ref(false)
const subject = ref('')
const predicate = ref('')
const target = ref('')
const request = new AbortController()
defineExpose({ refresh: () => load(search.value, start.value, focus.value?.label) })
const visibility = computed(() => props.space.visibility === 'public' ? '全体员工' :
  props.space.visibility === 'admin' ? '仅总管理员' : props.space.department + '及总管理员')
const origins = { manual:'人工发布', model:'空间模型', inferred:'模型推理', document:'文档候选', retention:'条款候选', process:'演示流程' }
const entities = computed(() => {
  const entries = new Map<string, { id:string; label:string; count:number; outgoing:boolean }>()
  function add(id:string, label:string, outgoing:boolean) {
    const entry = entries.get(id) ?? { id, label, count:0, outgoing:false }
    entry.count++
    entry.outgoing ||= outgoing
    entries.set(id, entry)
  }
  for (const link of result.value?.links ?? []) {
    add(link.subject_id, link.subject, true)
    if (!link.scalar) add(link.target_id, link.target, false)
  }
  return [...entries.values()].sort((a,b) => Number(b.outgoing)-Number(a.outgoing) || b.count-a.count)
})
const focus = computed(() => entities.value.find(e => e.id === active.value) ?? entities.value[0])
const adjacent = computed(() => result.value?.links.filter(e =>
  e.subject_id === focus.value?.id || e.target_id === focus.value?.id) ?? [])
const normalize = (value:string) => value.trim().normalize('NFKC').toLowerCase().replace(/\s+/g, ' ')
function report(e:unknown) {
  if (request.signal.aborted) return
  if (e instanceof ApiError && e.status === 401) emit('auth-expired')
  failure.value = e instanceof Error ? e.message : '操作失败，请重试'
}
async function load(term = draft.value.trim(), offset = 0, preferred = '') {
  if (loading.value || request.signal.aborted) return
  loading.value = true
  failure.value = ''
  draft.value = search.value = term
  start.value = offset
  result.value = undefined
  try {
    const qs = new URLSearchParams({ kb_id:props.space.id, q:term, offset:String(offset) })
    result.value = await api<Result>('/ontology/objects?' + qs, {signal:request.signal})
    active.value = entities.value.find(o => normalize(o.label) === normalize(preferred || result.value?.question?.[0] || term))?.id ?? ''
  } catch (err) { report(err) }
  finally { loading.value = false }
}
function edit(from = '') {
  subject.value = from
  predicate.value = result.value?.predicates[0] ?? ''
  target.value = ''
  editing.value = true
  failure.value = ''
}
async function change(body:RequestInit, path:string, preferred:string) {
  if (loading.value || request.signal.aborted) return
  loading.value = true
  failure.value = ''
  try {
    await api(path, { ...body, signal:request.signal })
    editing.value = false
  } catch (err) { report(err); return }
  finally { loading.value = false }
  await load(preferred, 0, preferred)
}
async function retract(edge:Edge) {
  try {
    await ElMessageBox.confirm('撤回后，依赖这条关系的推理结果会同步消失。', edge.subject + ' · ' + edge.predicate + ' · ' + edge.target,
      { confirmButtonText:'确认撤回', cancelButtonText:'取消', type:'warning' })
  } catch { return }
  await change({ method:'DELETE' }, '/ontology/links/' + edge.id + '?kb_id=' + encodeURIComponent(props.space.id), edge.subject)
}
function submit() {
  const data = { kb_id:props.space.id, subject:subject.value.trim(), predicate:predicate.value, target:target.value.trim() }
  void change(json('POST', data), '/ontology/links', data.subject)
}
onMounted(() => load())
onUnmounted(() => request.abort())
</script>

<template>
  <section class="objects-home" aria-label="业务对象与关系" :aria-busy="loading">
    <form class="tools" @submit.prevent="load()">
      <label class="search"><Search /><input v-model="draft" type="search" maxlength="120" aria-label="查询业务对象"
        placeholder="搜索对象或提问，如「导轨组件的服务点在哪里？」" /></label>
      <button class="primary" :disabled="loading">查询</button>
      <button type="button" :disabled="loading" aria-label="刷新关系" @click="load(search,start,focus?.label)"><Refresh /></button>
      <button type="button" :aria-expanded="reasoning" @click="reasoning=!reasoning">{{reasoning?'收起推理':'自主推理'}}</button>
      <button type="button" :aria-expanded="catalog" @click="catalog=!catalog">{{catalog?'收起流程':'全业务流程'}}</button>
      <button v-if="admin" type="button" :disabled="!result || loading" @click="edit()">＋ 建立关系</button>
    </form>
    <ReasoningAgent v-if="reasoning" :base="space.id" :initial="draft" />
    <ProcessCatalog v-if="catalog" :key="space.id" :base="space.id" :admin="admin" @source="emit('source',$event)" @auth-expired="emit('auth-expired')" />
    <form v-if="editing && admin" class="editor-panel" @submit.prevent="submit">
      <h3>建立业务关系</h3>
      <div class="fields">
        <label>主体<input v-model="subject" list="entity-names" required maxlength="80" placeholder="如 采购申请" /></label>
        <label>关系<select v-model="predicate" required><option v-for="p in result?.predicates" :key="p">{{ p }}</option></select></label>
        <label>客体<input v-model="target" list="entity-names" required maxlength="80" placeholder="如 采购部" /></label>
      </div>
      <datalist id="entity-names"><option v-for="o in entities" :key="o.id" :value="o.label" /></datalist>
      <p>发布后可见范围为<strong>{{ visibility }}</strong>。同一空间内同名对象会合并，请核对名称和编号。</p>
      <div class="actions">
        <button class="primary" :disabled="loading || !subject.trim() || !target.trim()">发布关系</button>
        <button type="button" :disabled="loading" @click="editing=false">取消</button>
      </div>
    </form>
    <p v-if="failure" class="warning" role="alert">{{ failure }}</p>
    <p v-if="loading" role="status">正在核验关系和来源…</p>
    <template v-if="result">
      <p v-if="result.warning" class="warning" role="alert">{{result.warning}}</p>
      <div class="stats">
        <span v-if="result.question">{{ result.question.join(' · ') }}</span>
        <span>本页 {{ entities.length }} 个对象 · {{ result.links.length }} 条关系</span>
        <button v-if="search" class="link" @click="load('')">查看全部</button>
        <span v-if="result.skipped" class="warning">{{ result.skipped }} 条关系无法核验，已隐藏</span>
      </div>
      <div v-if="focus" class="browser">
        <nav aria-label="对象目录">
          <button v-for="item in entities" :key="item.id" :aria-pressed="item.id===focus.id" @click="active=item.id">
            <span>{{ item.label }}</span><small>{{ item.count }}</small>
          </button>
        </nav>
        <article>
          <header>
            <div class="title"><Connection /><h2>{{ focus.label }}</h2></div>
            <div class="actions">
              <button class="link" @click="load(focus.label)">查找全部关联</button>
              <button v-if="admin" class="link" @click="edit(focus.label)">关联新对象</button>
              <button class="link" @click="emit('ask', focus.label + '有哪些制度要求？')">查制度</button>
            </div>
          </header>
          <div v-for="edge in adjacent" :key="edge.id" class="edge">
            <div class="triple">
              <button :disabled="edge.subject_id===focus.id" @click="active=edge.subject_id">{{ edge.subject }}</button>
              <span>{{ edge.predicate }}</span>
              <button :disabled="edge.scalar || edge.target_id===focus.id" @click="active=edge.target_id">{{ edge.target }}</button>
            </div>
            <div class="meta">
              <small :class="edge.origin">{{ edge.automatic?'自动追溯 · '+edge.proof?.length+' 步':origins[edge.origin] }}</small>
              <button v-if="edge.citation" class="link" @click="emit('source', edge.citation)">
                {{ edge.citation.filename }} · v{{ edge.citation.version }} · {{ edge.citation.location }} ↗
              </button>
              <button v-if="edge.rule_id" class="primary" @click="emit('decision', edge.rule_id)">判断与派发</button>
              <button v-if="admin && edge.origin==='manual'" class="link" @click="retract(edge)">撤回</button>
            </div>
            <div v-if="edge.tasks" class="meta">
              <span>关联执行记录</span>
              <button v-for="task in edge.tasks" :key="task.id" class="link" @click="emit('decision','',task.id)">
                {{ task.case_ref }} · {{ task.state }} ↗
              </button>
            </div>
            <p v-if="edge.quote" class="quote">{{ edge.quote }}</p>
            <ol v-if="edge.proof">
              <li v-for="(step,i) in edge.proof" :key="i">
                {{ step.subject }} → {{ step.predicate }} → {{ step.target }}
                <button v-if="step.citation" class="link" @click="emit('source', step.citation)">
                  {{ step.citation.filename }} · {{ step.citation.location }} ↗
                </button>
              </li>
            </ol>
          </div>
          <p v-if="adjacent.some(e=>e.citation)" class="note">文档候选从原文提取，请核对适用时间、例外和其他条款。</p>
        </article>
      </div>
      <div v-else-if="!editing" class="empty">
        <Connection />
        <h2>{{ search ? '未找到匹配的关系' : '当前页暂无可见关系' }}</h2>
        <p v-if="admin">可直接建立关系，或在资料中写入「采购申请 | 需要 | 报价清单」这样的三列记录。</p>
        <p v-else>可以查看可访问的资料，或从知识问答查找制度原文。</p>
        <div class="actions">
          <button @click="emit('documents')">查看文档</button>
          <button @click="emit('ask', search)">进入知识问答</button>
        </div>
      </div>
      <div v-if="start || result.more" class="pager">
        <button :disabled="!start" @click="load(search,start-result.limit)">上一页</button>
        <span>第 {{ start/result.limit+1 }} 页</span>
        <button :disabled="!result.more" @click="load(search,start+result.limit)">下一页</button>
      </div>
    </template>
  </section>
</template>

<style scoped>
.objects-home{padding:22px clamp(16px,4vw,50px);overflow-wrap:anywhere;font-size:14px;color:#24413c}
.tools,.actions,.stats,.meta,.title,.pager{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.search{display:flex;align-items:center;gap:10px;flex:1;min-width:200px;padding:0 13px;border:1px solid #b9d3cb;border-radius:8px;background:#fbfdfc}
.search:focus-within{outline:2px solid #08796c}
svg{width:17px;height:17px;flex:none}
input,select,button{border:1px solid #ccded8;border-radius:7px;background:white;color:inherit;font:inherit;min-width:0;padding:9px 12px}
.search input{flex:1;background:none;border:0;padding-inline:0;outline:none}
button{cursor:pointer;display:inline-flex;align-items:center;justify-content:center;min-height:38px}
button:enabled:hover{background:#edf8f5;border-color:#6fb9ac}
button:disabled{cursor:default;opacity:.6}
.primary,.primary:enabled:hover{background:#08796c;border-color:#08796c;color:white}
.primary:enabled:hover{background:#075c53}
.link{border:none;background:none;color:#08796c;padding:3px;min-height:26px;font-size:13px;text-align:left}
.stats,.note,.quote,.editor-panel p,.empty p,ol,.pager{font-size:13px;color:#58736c;line-height:1.75}
.stats{margin:12px 0}
.browser{display:grid;grid-template-columns:minmax(175px,26%) minmax(0,1fr);align-items:start;border:1px solid #d8e6e1;border-radius:12px;overflow:hidden}
nav{padding:8px;overflow:auto;max-height:64vh;background:#f7faf9}
nav button{width:100%;text-align:left;justify-content:space-between;background:transparent;border:none;padding:11px;gap:10px}
nav button[aria-pressed=true]{background:#dcefe9;color:#075b51;font-weight:650}
nav small{color:#65857c;font-variant-numeric:tabular-nums}
article{border-left:1px solid #d8e6e1;min-width:0;max-height:64vh;overflow:auto}
header{padding:16px 22px;background:#f2faf7;display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap}
.title svg{color:#08796c;width:24px;height:24px}
h2{font-size:20px}
.edge,.note{padding:18px 22px;border-top:1px solid #e5eee9}
.triple{display:grid;grid-template-columns:minmax(0,1fr) minmax(80px,.75fr) minmax(0,1fr);align-items:center;gap:8px}
.triple button{color:#08796c;background:#f8fcfb;font-weight:600}
.triple button:disabled{opacity:1;border-color:#c2dbd2;background:#e6f4ef;color:#154b40}
.triple span{position:relative;text-align:center;font-size:12px;padding:4px 7px;color:#476a63;border-bottom:1px solid #82b4a7}
.triple span:after{content:'';position:absolute;right:-1px;bottom:-4px;border:4px solid transparent;border-left:7px solid #82b4a7;border-right:0}
.meta{margin-top:12px;gap:8px}
.meta small{background:#f5f0e5;color:#826326;padding:3px 7px;border-radius:4px}
.meta .inferred{background:#eeebff;color:#62519c}
.meta .manual{background:#e3f4ed;color:#126b56}
.meta .primary{margin-left:auto;min-height:30px;font-size:13px;padding:5px 10px}
.quote{margin-top:6px}
ol{margin:8px 0 0;padding-left:22px}
.editor-panel,.empty{margin:16px 0;padding:20px;border-radius:10px;background:#f4f9f7}
.editor-panel h3{margin:0 0 12px}
.fields{display:grid;grid-template-columns:1fr .8fr 1fr;gap:10px}
.fields label{display:grid;gap:6px;min-width:0}
.editor-panel p,.empty p{margin:10px 0}
.empty{text-align:center;padding:48px 14px}
.empty svg{height:36px;width:36px;margin-bottom:10px;color:#08796c}
.empty .actions,.pager{justify-content:center}
.pager,.warning,[role=status]{margin-top:14px}
.warning{color:#995619}
@media(max-width:950px){
  .browser,.fields{grid-template-columns:minmax(0,1fr)}
  nav{display:flex;gap:4px;overflow-x:auto}
  nav button{flex:none;width:auto;max-width:200px}
  article{border:none;max-height:none}
  header,.edge,.note{padding:12px}
  .triple{gap:4px;grid-template-columns:minmax(0,1fr) minmax(66px,.75fr) minmax(0,1fr)}
  .triple button{padding:7px 4px;font-size:13px}
  .search{min-width:100%}
  .search input{font-size:13px}
}
</style>
