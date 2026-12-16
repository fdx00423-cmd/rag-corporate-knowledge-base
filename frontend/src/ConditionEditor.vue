<script setup lang="ts">
import { computed } from 'vue'
import { fieldSpec, leaf, numeric, options, parts, type Fields, type Model, type Node } from './domainForm'
const node=defineModel<Node>({required:true})
const props=defineProps<{model:Model;fields:Fields;depth:number}>()
const group=computed(()=>node.value.all?'all':node.value.any?'any':node.value.not?'not':'leaf')
const children=computed(()=>node.value.all??node.value.any??[])
const spec=computed(()=>fieldSpec(props.model,props.fields,node.value.field??'')??{kind:'text'})
const choices=computed(()=>options(props.model,spec.value))
const ops:Record<string,string>={eq:'等于',ne:'不等于',gt:'大于',gte:'大于等于',lt:'小于',lte:'小于等于',in:'属于列表',between:'在闭区间内'}
const allowed=computed(()=>numeric(spec.value.kind)||spec.value.kind==='date'?Object.keys(ops):['eq','ne','in'])
function change(kind:string) {
  const items=children.value.length ? children.value : [node.value.not??node.value]
  node.value=kind==='leaf'?leaf(props.fields):kind==='not'?{not:items.length===1?items[0]:node.value}:
    kind==='all'?{all:items}:{any:items}
}
function toggleValue(other:boolean) {
  const {field,op}=node.value
  node.value=other?{field,op,other:''}:{field,op,value:op==='in'||op==='between'?[]:spec.value.kind==='boolean'?true:''}
}
function list(text:string) {
  node.value.value=parts(text).map(s=>spec.value.kind!=='boolean'?s:s==='是'||s==='true'?true:s==='否'||s==='false'?false:s)
}
</script>
<template>
  <div class="condition">
    <div class="line">
      <select aria-label="条件类型" :value="group" @change="change(($event.target as HTMLSelectElement).value)">
        <option value="leaf">单项比较</option>
        <template v-if="depth<8">
          <option value="all">全部满足 · 且</option>
          <option value="any">任一满足 · 或</option>
          <option value="not">取反 · 非</option>
        </template>
      </select>
      <button v-if="group==='all'||group==='any'" @click="children.push(leaf(fields))">＋ 子条件</button>
      <slot />
    </div>
    <ConditionEditor v-if="node.not" v-model="node.not" :fields="fields" :model="model" :depth="depth+1" />
    <template v-else-if="group!=='leaf'">
      <ConditionEditor v-for="(_,i) in children" :key="i" v-model="children[i]" :fields="fields" :model="model" :depth="depth+1">
        <button v-if="children.length>1" class="minor" @click="children.splice(i,1)">移除条件</button>
      </ConditionEditor>
    </template>
    <template v-else>
      <div class="line">
        <input v-model.trim="node.field" aria-label="比较字段" placeholder="选择字段或属性路径" list="available-fields"
          @change="node.op='eq';toggleValue(false)" />
        <select v-model="node.op" aria-label="运算符" @change="toggleValue(false)">
          <option v-for="op in allowed" :key="op" :value="op">{{ops[op]}}</option>
        </select>
      </div>
      <div class="line">
        <template v-if="node.op==='in'||node.op==='between'">
          <input :key="node.op" aria-label="比较列表" :value="Array.isArray(node.value)?node.value.join('，'):''"
            :placeholder="node.op==='between'?'下界，上界':'多个取值用逗号分开'" @change="list(($event.target as HTMLInputElement).value)" />
        </template>
        <template v-else>
          <select aria-label="比较方式" :value="node.other==null?'constant':'other'" @change="toggleValue(($event.target as HTMLSelectElement).value==='other')">
            <option value="constant">固定值</option><option value="other">另一字段</option>
          </select>
          <input v-if="node.other!=null" v-model.trim="node.other" aria-label="另一字段" list="available-fields" />
          <select v-else-if="spec.kind==='boolean'" v-model="node.value" aria-label="比较值">
            <option :value="true">是</option><option :value="false">否</option>
          </select>
          <select v-else-if="choices" v-model="node.value" aria-label="比较值">
            <option v-for="v in choices" :key="v">{{v}}</option>
          </select>
          <input v-else v-model="node.value" aria-label="比较值" :type="spec.kind==='date'?'date':'text'" placeholder="比较值" />
        </template>
        <span v-if="spec.unit">{{spec.unit}}</span>
      </div>
    </template>
  </div>
</template>
<style scoped>
.condition{border-left:2px solid #8bbbb1;background:#f4faf8;margin:8px 0 0;padding:3px 5px 4px 10px}
.condition .condition{background:#fff;border-left-color:#99b0d4}
.condition .condition .condition{background:#f4faf8;border-left-color:#d5b88d}
@media(max-width:600px){.condition{padding:3px 0 3px 5px}}
</style>
