<script setup lang="ts">
import { ref, watch } from 'vue'
import { type FeedbackSource } from './api'
import { useAutoSearch } from './autoSearch'

const props = defineProps<{ path: string }>()
const selected = defineModel<FeedbackSource[]>({ required: true })
const query = ref('')
const showAll = ref(false)
watch(() => props.path, () => { query.value = ''; showAll.value = false })
const { rows: results, loading, searched, errorMessage, search } = useAutoSearch<FeedbackSource>(
  () => props.path && (query.value.trim() || showAll.value)
    ? props.path + '?q=' + encodeURIComponent(query.value.trim()) : '',
)
function submit() {
  if (!query.value.trim() && !showAll.value) showAll.value = true
  else void search()
}

function add(source: FeedbackSource) {
  if (selected.value.length < 8 && !selected.value.some(item => item.chunk_id === source.chunk_id)) {
    selected.value = [...selected.value, source]
  }
}
</script>

<template>
  <div class="source-picker">
    <div v-for="item in selected" :key="item.chunk_id" class="source-choice">
      <span>{{ item.filename }} · {{ item.location }} · 版本 {{ item.version }}</span>
      <el-button link type="danger" @click="selected = selected.filter(ref => ref.chunk_id !== item.chunk_id)">移除</el-button>
    </div>
    <div class="source-search">
      <el-input v-model="query" placeholder="按文档名或原文关键词查找" maxlength="100" aria-label="引用搜索关键词"
        @input="showAll = false" @keydown.enter.prevent="submit" />
      <el-button :loading="loading" @click="submit">查找引用</el-button>
    </div>
    <p v-if="errorMessage" role="alert">{{ errorMessage }}</p>
    <p v-else-if="searched && !results.length" role="status">未找到匹配引用</p>
    <div v-if="results.length" class="source-results">
      <div v-for="item in results" :key="item.chunk_id" class="source-choice">
        <span><strong>{{ item.filename }} · {{ item.location }}</strong><br>{{ item.excerpt }}</span>
        <el-button link type="primary" :disabled="selected.length >= 8 || selected.some(ref => ref.chunk_id === item.chunk_id)"
          @click="add(item)">添加</el-button>
      </div>
    </div>
  </div>
</template>
