<script setup lang="ts">
import {ref} from 'vue'
import {canAdd, kinds, numeric, parts, type Fields, type Model} from './domainForm'
defineProps<{fields:Fields;model:Model}>()
const field=ref('')
</script>
<template>
  <section class="properties">
    <div v-for="(spec,k) in fields" :key="k" class="line">
      <b>{{k}}</b>
      <select :aria-label="k+'类型'" :value="spec.kind" @change="fields[k]={kind:($event.target as HTMLSelectElement).value,required:spec.required}">
        <option v-for="(label,key) in kinds" :key="key" :value="key">{{label}}</option>
      </select>
      <input v-if="numeric(spec.kind)" :aria-label="k+'单位'" v-model.trim="spec.unit" @change="!spec.unit && delete spec.unit" placeholder="单位（可选）" />
      <select v-if="spec.kind==='ref'" v-model="spec.to" :aria-label="k+'引用类型'">
        <option v-for="(_,kind) in model.types" :key="kind">{{kind}}</option>
      </select>
      <input v-if="spec.kind==='text'" :aria-label="k+'枚举'" :value="spec.choices?.join('，')" placeholder="枚举用逗号分隔"
        @change="spec.choices=parts(($event.target as HTMLInputElement).value)" />
      <label><input type="checkbox" v-model="spec.required" /> 必填</label>
      <button class="minor" :aria-label="'删除字段'+k" @click="delete fields[k]">移除</button>
    </div>
    <div class="line">
      <input v-model.trim="field" placeholder="新字段名称" aria-label="新字段名称" maxlength="48" />
      <button :disabled="!canAdd(field,fields)" @click="fields[field]={kind:'text'};field=''">＋ 添加字段</button>
    </div>
  </section>
</template>
