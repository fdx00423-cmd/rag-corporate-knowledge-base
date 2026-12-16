<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import ConditionEditor from './ConditionEditor.vue'
import PropertyForm from './PropertyForm.vue'
import {canAdd,leaf,options,parts,type Model} from './domainForm'
const props=defineProps<{model:Model}>()
const selected=defineModel<string>('selected',{required:true})
const name=ref('')
const category=ref('decisions')
const kind=ref('')
const table=computed(()=>props.model.decisions?.[selected.value])
const proposal=computed(()=>category.value==='decisions'?'决策表':category.value==='types'?'对象类型':category.value==='objects'?'对象':'路径')
const canCreate=computed(()=>canAdd(name.value,props.model[category.value as keyof Model]) &&
  (['decisions','types'].includes(category.value)||kind.value in (props.model.types??{})))
function add(){
  if(!canCreate.value)return
  const m=props.model, k=name.value
  if(category.value==='types'){
    m.types??={}
    m.types[k]={}
    kind.value=k
  } else if(category.value==='objects'){
    m.objects??={}
    m.objects[k]={type:kind.value,values:{}}
  } else if(category.value==='paths'){
    m.paths??={}
    m.paths[k]={start:kind.value,steps:[]}
  } else {
    m.decisions??={}
    m.decisions[k]={source:{},department:'',rules:[],inputs:{}}
    selected.value=k
  }
  name.value=''
}
const names=computed(()=>Object.keys(props.model.decisions??{}))
watch(names, keys=>{if(!keys.includes(selected.value))selected.value=keys[0]??''},{immediate:true})
const fields=computed(()=>{
  const out:string[]=[]
  for(const [field,spec] of Object.entries(table.value?.inputs??{})){
    out.push(field)
    if(!spec.to)continue
    for(const k of Object.keys(props.model.types?.[spec.to]??{}))out.push(field+'.'+k)
    for(const [path,chain] of Object.entries(props.model.paths??{})){
      if(chain.start===spec.to)out.push(field+'.'+path)
    }
  }
  return out
})
function newRule(){
  const t=table.value
  if(t)t.rules.push({name:'复核条件'+(t.rules.length+1),priority:10,effect:'review',when:leaf(t.inputs)})
}
const rename=ref('')
watch(selected,()=>rename.value='')
function renameTable(){
  const all=props.model.decisions
  if(!all||!canAdd(rename.value,all))return
  all[rename.value]=all[selected.value]
  delete all[selected.value]
  selected.value=rename.value
}
</script>
<template>
  <div class="model-form">
    <div class="line">
      <select v-model="category" aria-label="新增项目类型">
        <option value="decisions">决策表</option><option value="types">对象类型</option>
        <option value="objects">对象</option><option value="paths">关系路径</option>
      </select>
      <select v-if="['objects','paths'].includes(category)" v-model="kind" aria-label="所属类型">
        <option disabled value="">选择起点类型</option>
        <option v-for="(_,type) in model.types" :key="type">{{type}}</option>
      </select>
      <input v-model.trim="name" aria-label="新增项目名称" :placeholder="proposal+'名称'" maxlength="48" />
      <button :disabled="!canCreate" @click="add">＋ 新增{{proposal}}</button>
    </div>
    <details v-if="Object.keys(model.types??{}).length || Object.keys(model.objects??{}).length || Object.keys(model.paths??{}).length" :open="!table">
      <summary>对象模型 · {{Object.keys(model.types??{}).length}} 类 · {{Object.keys(model.objects??{}).length}} 个对象 · {{Object.keys(model.paths??{}).length}} 条路径</summary>
      <details v-for="(specs,type) in model.types" :key="type">
        <summary>{{type}} · {{Object.keys(specs).length}} 个属性</summary>
        <PropertyForm :model="model" :fields="specs"/>
        <button class="minor" @click="delete model.types![type]">移除类型</button>
      </details>
      <div v-for="(obj,key) in model.objects" :key="key" class="block">
        <div class="line"><b>{{key}} · {{obj.type}}</b>
          <input :value="obj.aliases?.join('，')" placeholder="别名（可选）" @change="obj.aliases=parts(($event.target as HTMLInputElement).value)"/>
          <button class="minor" @click="delete model.objects![key]">移除对象</button>
        </div>
        <div v-for="(spec,field) in model.types?.[obj.type]" :key="field" class="line">
          <span>{{field}}{{spec.required?' *':''}}</span>
          <select v-if="spec.kind==='boolean'||options(model,spec)" :aria-label="String(field)" :value="obj.values?.[field]"
            @change="(obj.values??={})[field]=spec.kind==='boolean'?($event.target as HTMLSelectElement).value==='true':($event.target as HTMLSelectElement).value">
            <template v-if="spec.kind==='boolean'"><option value="true">是</option><option value="false">否</option></template>
            <option v-for="v in options(model,spec)" :key="v">{{v}}</option>
          </select>
          <input v-else :value="obj.values?.[field]" :aria-label="String(field)" :type="spec.kind==='date'?'date':'text'"
            @change="(obj.values??={})[field]=($event.target as HTMLInputElement).value"/>
          <button v-if="!spec.required && obj.values && field in obj.values" class="minor" @click="delete obj.values[field]">清除</button>
        </div>
      </div>
      <div class="line" v-for="(path,key) in model.paths" :key="key">
        <b>{{key}} · 从{{path.start}}出发</b>
        <input :value="path.steps.join('，')" placeholder="依次填写引用名，用逗号分隔" @change="path.steps=parts(($event.target as HTMLInputElement).value)" />
        <button class="minor" @click="delete model.paths![key]">移除路径</button>
      </div>
    </details>
    <template v-if="table">
      <div class="line">
        <b>当前决策表</b>
        <select aria-label="当前决策表" v-model="selected"><option v-for="key in names" :key="key">{{key}}</option></select>
        <button class="minor" @click="delete model.decisions![selected]">移除表</button>
      </div>
      <details>
        <summary>修改表名</summary>
        <div class="line"><input placeholder="新表名" v-model.trim="rename"/><button :disabled="!canAdd(rename,model.decisions)" @click="renameTable">改名</button></div>
      </details>
      <div class="line">
        <b>责任部门</b><input v-model.trim="table.department" aria-label="责任部门" placeholder="按制度填写完整部门名"/>
      </div>
      <details :open="!table.rules.length">
        <summary>输入字段 · {{Object.keys(table.inputs).length}} 项</summary>
        <PropertyForm :fields="table.inputs" :model="model"/>
      </details>
      <datalist id="available-fields"><option v-for="f in fields" :key="f" :value="f"/></datalist>
      <div class="block">
        <div class="line"><b>适用范围</b>
          <button v-if="!table.applies" @click="table.applies=leaf(table.inputs)">＋ 设置范围</button>
          <button v-else class="minor" @click="delete table.applies">移除范围</button>
        </div>
        <ConditionEditor v-if="table.applies" v-model="table.applies" :model="model" :fields="table.inputs" :depth="1" />
        <small v-else>当前没有额外范围限制</small>
      </div>
      <p>优先级数值越大越优先。豁免条件未核实时，可能阻止派单。</p>
      <section class="block rule-entry" v-for="(r,i) in table.rules" :key="selected+i">
        <div class="line">
          <input aria-label="规则名称" v-model.trim="r.name" placeholder="规则名称" />
          <select aria-label="处理方式" v-model="r.effect"><option value="review">部门复核</option><option value="exempt">豁免</option></select>
          <label>优先级 <input aria-label="优先级" type="number" min="0" max="9999" v-model.number="r.priority" /></label>
          <button class="minor" @click="table.rules.splice(i,1)">移除规则</button>
        </div>
        <ConditionEditor v-model="r.when" :model="model" :fields="table.inputs" :depth="1"/>
      </section>
      <button @click="newRule" :disabled="!fields.length">＋ 添加规则</button>
    </template>
    <p v-else-if="!Object.keys(model.types??{}).length">先选择项目类型并填写名称，或打开 AI 草稿开始审核。</p>
  </div>
</template>
