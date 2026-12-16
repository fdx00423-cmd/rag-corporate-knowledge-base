<script setup lang="ts">
import ConditionTrace, { type Condition } from './ConditionTrace.vue'
defineProps<{plan:{
  inputs?:Record<string,string|boolean>; missing?:string[]; matched?:string[]; scope_trace?:Condition
  trace?:{name:string; priority:number; effect:string; condition:Condition}[]
}}>()
</script>
<template>
  <div class="reasoning">
    <div class="facts">
      <span v-for="(v,k) in plan.inputs" :key="k">{{k}} · {{v===true?'是':v===false?'否':v}}</span>
    </div>
    <p v-if="plan.missing?.length">尚缺必填项　{{plan.missing.join('、')}}</p>
    <details v-if="plan.scope_trace" open>
      <summary>适用范围 · {{plan.scope_trace.result===null?'待核实':plan.scope_trace.result?'适用':'不适用'}}</summary>
      <ConditionTrace :node="plan.scope_trace" />
    </details>
    <details v-for="item in plan.trace" :key="item.name" :open="plan.matched?.includes(item.name) || item.condition.result===null">
      <summary>{{item.name}} · 优先级 {{item.priority}} · {{item.effect==='review'?'复核':'豁免'}} ·
        {{plan.scope_trace && plan.scope_trace.result!==true?'范围未通过':item.condition.result===null?'待核实':item.condition.result?'命中':'未命中'}}</summary>
      <ConditionTrace :node="item.condition" />
    </details>
  </div>
</template>
<style scoped>
.reasoning{margin:12px 0;text-align:left}
.facts{display:flex;flex-wrap:wrap;gap:5px 15px;margin-bottom:10px;font-size:13px}
details{padding:9px 11px;border:1px solid #d4e5df;border-radius:6px;background:#fff;color:#24413c;margin:6px 0}
summary{font-size:13px;cursor:pointer;font-weight:600}
</style>
