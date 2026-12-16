<script lang="ts">
export type Condition = {
  result:boolean|null; group?:string; children?:Condition[]
  field?:string; op?:string; actual?:unknown; unit?:string; expected?:unknown[]; other?:string
  proof?:{subject:string; predicate:string; target:unknown}[]
}
</script>
<script setup lang="ts">
defineProps<{ node:Condition }>()
const labels:Record<string,string> = {all:'全部满足',any:'任一满足',not:'取反',eq:'等于',ne:'不等于',
  in:'属于',between:'在闭区间内',gt:'大于',gte:'不小于',lt:'小于',lte:'不大于'}
function show(value:unknown) {
  return value == null ? '未知' : value===true ? '是' : value===false ? '否' : String(value)
}
</script>
<template>
  <div class="trace">
    <small :class="{unknown:node.result===null}">{{ node.result===null?'未知':node.result?'满足':'不满足' }}</small>
    <template v-if="node.group">
      {{ labels[node.group] }}
      <ConditionTrace v-for="(child,i) in node.children" :key="i" :node="child" />
    </template>
    <template v-else>
      {{ node.field }} {{ labels[node.op ?? ''] }} {{ node.other }} {{ node.expected?.map(show).join('、') }}{{ node.unit }}
      · 实际 {{ show(node.actual) }}{{ node.unit }}
      <div v-for="(step,i) in node.proof" :key="i" class="proof">{{step.subject}} → {{step.predicate}} → {{show(step.target)}}</div>
    </template>
  </div>
</template>
<style scoped>
.trace{border-left:2px solid #bfd9d3;padding-left:10px;margin:6px 0;font-size:13px;color:#24413c}
small{display:inline-block;font-size:12px;color:#06685b;margin-right:5px}
.unknown{color:#965108}
.proof{font-size:12px;color:#536c66;margin-top:3px}
</style>
