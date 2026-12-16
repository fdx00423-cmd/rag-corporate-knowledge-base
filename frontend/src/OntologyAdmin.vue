<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, shallowRef } from 'vue'
import { api, ApiError, downloadFile, type Knowledge } from './api'

type Entity = { id: string; label: string; kind: string; properties: { label: string; value: string }[] }
type Step = { from: string; relation: string; to: string }
type Link = Step & { proof: Step[] }
interface Report {
  nodes: Entity[]; links: Link[]; valid: boolean; inferred: number; pageSize: number; page: number
  more: string[]; skipped: string[]; violations: { id: string; field: string; reason: string }[]
  catalog: { name: string; fields: { name: string; target: string; steps: string[] }[] }[]
}
const props = defineProps<{ space: Knowledge }>()
const emit = defineEmits<{ 'auth-expired': [] }>()
const base = computed(() => props.space.id)
const report = shallowRef<Report>()
const loading = ref(false)
const error = ref('')
const selected = ref('')
const kind = ref('')
const query = ref('')
const derived = ref(false)
const showModel = ref(false)
const cancel = new AbortController()
const index = computed(() => new Map(report.value?.nodes.map(n => [n.id, n])))
const current = computed(() => index.value.get(selected.value))
const adjacent = computed(() => report.value?.links.filter(e =>
  (e.from === selected.value || e.to === selected.value) && (!derived.value || e.proof.length)
).sort((a,b) => b.proof.length - a.proof.length) ?? [])
const entities = computed(() => {
  const text = query.value.trim().toLowerCase()
  return report.value?.nodes.filter(n => (!kind.value || n.kind === kind.value) &&
    [n.label,n.id,...n.properties.map(p => p.value)].some(value => value.toLowerCase().includes(text))) ?? []
})
const reasons: Record<string,string> = {
  MinCount: '缺少必填值', MaxCount: '超出允许数量', In: '取值不在允许范围', MinInclusive: '数值过小',
  Closed: '属性未定义', Class: '关联类型错误', Datatype: '数据类型错误', MinLength: '内容为空', Or: '组合不符合规则', Pattern: '格式错误',
}
const endpoint = (page: number) => '/admin/ontology?' + new URLSearchParams({ kb_id: base.value, page: String(page) })
function explain(err: unknown) {
  if (cancel.signal.aborted) return
  if (err instanceof ApiError && [401,403].includes(err.status)) {
    report.value = undefined
    emit('auth-expired')
  }
  error.value = err instanceof Error ? err.message : '请求失败，请重试'
}
function focusNode(id: string) {
  selected.value = id
  derived.value = false
}
async function load(page = 1) {
  loading.value = true
  error.value = ''
  report.value = undefined
  try {
    const options = { signal: cancel.signal }
    if (!base.value) return
    const data = await api<Report>(endpoint(page), options)
    report.value = data
    kind.value = query.value = ''
    const longest = data.links.reduce<Link | undefined>((best, link) =>
      link.proof.length > (best?.proof.length ?? 0) ? link : best, undefined)
    focusNode(longest?.from ?? data.nodes.find(n => n.kind === '知识库')?.id ?? '')
  } catch (err) { explain(err) }
  finally { loading.value = false }
}
async function save(format: 'model'|'facts') {
  if (!report.value) return
  error.value = ''
  try {
    const page = report.value.page
    await downloadFile(endpoint(page) + '&export=' + format,
      format === 'model' ? '企业知识库本体.ttl' : '本体实例-' + base.value + '-' + page + '.ttl')
  } catch (err) { explain(err) }
}
onMounted(() => load())
onUnmounted(() => cancel.abort())
</script>

<template>
  <section class="admin-content ontology" aria-label="业务本体" :aria-busy="loading">
    <div class="tools">
      <strong>本体模型与实例校验</strong>
      <el-button :loading="loading" @click="load(report?.page ?? 1)">刷新</el-button>
      <div class="spacer"></div>
      <el-button :disabled="!report" @click="save('model')">导出模型</el-button>
      <el-button :disabled="!report?.valid" @click="save('facts')">导出本页实例</el-button>
    </div>
    <p v-if="error" role="alert" class="warn">{{ error }}</p>
    <p v-if="loading" role="status">正在读取业务关系并校验约束…</p>
    <template v-if="report">
      <div class="summary">
        <strong>{{ report.nodes.length }} 个对象</strong>
        <span>{{ report.links.length - report.inferred }} 条直接关系</span>
        <span>{{ report.inferred }} 条推理关系</span>
        <span :class="{warn: !report.valid}">{{ report.valid ? '本页约束校验通过' : '校验未通过，已停用推理和实例导出' }}</span>
        <button class="link" @click="showModel = !showModel">{{ showModel ? '查看业务实例' : '查看模型定义' }} →</button>
      </div>
      <p v-if="report.skipped.length" class="warn">已跳过 {{ report.skipped.length }} 次异常片段读取（{{ [...new Set(report.skipped)].join('、') }}）。</p>
      <div v-for="(issue,i) in report.violations" :key="i" class="warn">
        <button class="link" @click="showModel = false; focusNode(issue.id)">{{ index.get(issue.id)?.label || issue.id }}</button>
        · {{ issue.field }} · {{ reasons[issue.reason] ?? issue.reason }}
      </div>
      <div v-if="showModel" class="model">
        <p>共 {{ report.catalog.length }} 类对象。展开查看属性、关系目标和推理路径。</p>
        <details v-for="type in report.catalog" :key="type.name">
          <summary>{{ type.name }} · 本页 {{ report.nodes.filter(n => n.kind === type.name).length }} 个</summary>
          <p v-if="!type.fields.length">仅含标识与名称</p>
          <p v-for="f in type.fields" :key="f.name">{{ f.name }} → {{ f.target }}
            <span v-if="f.steps.length"> · 推理依据为 {{ f.steps.join(' → ') }}</span>
          </p>
        </details>
      </div>
      <template v-else>
        <div class="explorer">
          <aside>
            <select v-model="kind" aria-label="对象类型">
              <option value="">全部类型</option>
              <option v-for="type in report.catalog" :key="type.name" :value="type.name">{{ type.name }}</option>
            </select>
            <input v-model="query" type="search" placeholder="搜索本页名称、编号或属性" aria-label="搜索本页对象" />
            <div class="objects">
              <button v-for="n in entities" :key="n.id" :aria-pressed="selected === n.id" @click="focusNode(n.id)">
                <small>{{ n.kind }}</small>{{ n.label }}
              </button>
              <p v-if="!entities.length">本页没有匹配的对象</p>
            </div>
          </aside>
          <article v-if="current">
            <span class="type">{{ current.kind }}</span>
            <h2>{{ current.label }}</h2>
            <small>{{ current.id }}</small>
            <p v-if="current.kind === '保管条款候选'" class="warn">按句式提取，需核对原文及适用条件，未写入问答规则。</p>
              <p v-if="current.kind === '业务关系候选'" class="warn">请核对原文和适用条件。可在「决策与执行」查看限值及已发布的决策表。</p>
            <dl v-if="current.properties.length">
              <template v-for="p in current.properties" :key="p.label"><dt>{{ p.label }}</dt><dd>{{ p.value }}</dd></template>
            </dl>
            <div class="tools heading"><strong>关联对象</strong>
              <label><input type="checkbox" v-model="derived" /> 仅看推理关系</label>
            </div>
            <p v-if="!adjacent.length">本页没有符合条件的关系。</p>
            <div v-for="e in adjacent" :key="e.from + e.relation + e.to" class="edge">
              <button class="link" @click="focusNode(e.from)">{{ index.get(e.from)?.label }}</button>
              <span> → {{ e.relation }} → </span>
              <button class="link" @click="focusNode(e.to)">{{ index.get(e.to)?.label }}</button>
              <details v-if="e.proof.length" :open="e === adjacent[0]">
                <summary>{{ e.proof.length }} 步推理依据</summary>
                <ol>
                  <li v-for="step in e.proof" :key="step.relation">
                    <button class="link" @click="focusNode(step.from)">{{ index.get(step.from)?.label }}</button>
                    → {{ step.relation }} →
                    <button class="link" @click="focusNode(step.to)">{{ index.get(step.to)?.label }}</button>
                  </li>
                </ol>
              </details>
            </div>
          </article>
        </div>
        <div class="tools footer">
          <el-button :disabled="report.page <= 1" @click="load(report.page - 1)">上一页</el-button>
          <span>第 {{ report.page }} 页</span>
          <el-button :disabled="!report.more.length" @click="load(report.page + 1)">下一页</el-button>
          <small>每类来源每页最多 {{ report.pageSize }} 条，关联对象可能跨页重复。{{ report.more.length ? report.more.join('、') + '还有后续记录。' : '' }}</small>
        </div>
      </template>
    </template>
  </section>
</template>

<style scoped>
.ontology { font-size:14px; line-height:1.65; overflow-wrap:anywhere }
.tools,.summary { display:flex; flex-wrap:wrap; align-items:center; gap:10px; margin-bottom:16px }
.spacer { flex:1 }
.tools .el-button { margin:0 }
select,input[type="search"] { min-width:0; max-width:100%; padding:8px 10px; background:white; border:1px solid #c9dbd5; border-radius:7px; color:inherit; font:inherit }
.tools select { width: min(260px,100%) }
.summary { background:#eef7f3; padding:13px 16px; gap:10px 22px; border-radius:9px; color:#205f55 }
.summary button { margin-left:auto }
.link { border:0; background:none; cursor:pointer; color:#066d60; font-weight:600; padding:0; overflow-wrap:anywhere; text-align:left }
.link:hover { text-decoration:underline }
.warn { color:#994812; margin:8px 0 }
.explorer { display:grid; grid-template-columns:minmax(200px,28%) minmax(0,1fr); gap:24px }
aside { display:flex; flex-direction:column; gap:8px; min-width:0 }
.objects,article { max-height:58vh; overflow-y:auto }
.objects button { display:block; text-align:left; width:100%; background:white; padding:9px 12px; border:0; border-bottom:1px solid #edf1ef; cursor:pointer; color:inherit; overflow-wrap:anywhere }
.objects button:hover,.objects button[aria-pressed=true] { background:#e3f2eb; color:#075e50; border-radius:6px }
small,dt,label { color:#59736e; font-size:13px }
.objects small { display:block; font-size:12px }
article { padding:0 14px 8px 0 }
.type { font-weight:600; color:#08796c }
h2 { font-size:20px; line-height:1.5 }
dl { display:grid; grid-template-columns:100px 1fr; gap:6px; margin:14px 0 }
dd { margin:0 }
.heading { justify-content:space-between; margin:18px 0 5px }
.edge,.model details { border-top:1px solid #e2ebe8; padding:12px 0 }
.edge span { color:#536a67 }
details { margin-top:6px; font-size:13px; color:#49675f }
summary { cursor:pointer; font-weight:600; color:#335b52 }
ol { margin:6px 0; padding-left:24px; line-height:2 }
.model p { margin:6px 0 }
.footer { margin:16px 0 0 }
@media(max-width:850px) {
  .explorer { grid-template-columns:minmax(0,1fr); gap:14px }
  .objects { max-height:175px }
  article { max-height:none; padding:0 }
  .spacer { display:none }
}
</style>
