<script setup lang="ts">
import { computed, ref } from 'vue'
import { ApiError, accessLabel, type Citation, type DocumentRow } from './api'
import { useAutoSearch } from './autoSearch'

const props = defineProps<{ kbId: string; files: DocumentRow[]; active: boolean; removedDocumentIds: ReadonlySet<string> }>()
const emit = defineEmits<{ 'open-source': [citation: Citation]; 'auth-expired': [] }>()
const query = ref('')
const collapsed = ref(false)
const { rows: matches, loading, searched, errorMessage, search } = useAutoSearch<Citation>(
  () => props.active && !collapsed.value && query.value.trim()
    ? '/kbs/' + props.kbId + '/search?q=' + encodeURIComponent(query.value.trim()) : '',
  error => { if (error instanceof ApiError && error.status === 401) emit('auth-expired') },
  () => JSON.stringify(props.files.filter(file => file.status === 'ready')
    .map(file => [file.id, file.version, file.classification, file.department])),
)
const results = computed(() => matches.value.filter(item => !props.removedDocumentIds.has(item.document_id)))
const documentCount = computed(() => new Set(results.value.map(item => item.document_id)))

function submit() {
  if (collapsed.value) collapsed.value = false
  else void search()
}
</script>

<template>
  <section class="document-search" aria-label="多文档原文检索">
    <form class="search-form" @submit.prevent="submit">
      <el-input v-model="query" clearable maxlength="2000" placeholder="输入原文关键词或已发布的工单问题" aria-label="原文关键词" @input="collapsed = false" />
      <el-button type="primary" native-type="submit" :loading="loading" :disabled="!query.trim()">检索原文</el-button>
    </form>
    <p v-if="errorMessage" role="alert">{{ errorMessage }}</p>
    <template v-if="searched">
      <p class="admin-help" role="status">{{ results.length ? '命中 ' + documentCount + ' 份文档、' + results.length + ' 个片段（最多显示30条）。' : '未找到有权访问的匹配原文。请换一个关键词，或等待文档索引完成。' }}</p>
      <div class="search-results">
        <button v-for="item in results" :key="item.chunk_id" type="button" class="search-result" @click="emit('open-source', item)">
          <strong>{{ item.filename }} · {{ item.location }}</strong>
          <small>{{ accessLabel(item) }} · 查看原文 ↗</small>
          <span>{{ item.excerpt }}</span>
        </button>
      </div>
      <el-button v-if="results.length" text @click="collapsed = true">收起检索结果</el-button>
    </template>
  </section>
</template>

<style scoped>
.document-search { margin: 20px 0; }
.search-form { display: flex; gap: 12px; }
.search-results { display: grid; gap: 10px; max-height: 440px; overflow: auto; }
.search-result { display: grid; gap: 8px; padding: 16px; border: 1px solid #dce5e0; border-radius: 8px; background: #fff; text-align: left; color: inherit; cursor: pointer; font: inherit; }
.search-result:hover { background: #f2f7f4; }
.search-result small { color: #536b5b; }
.search-result span { font-size: 13px; line-height: 1.7; white-space: pre-wrap; display: -webkit-box; -webkit-line-clamp: 4; -webkit-box-orient: vertical; overflow: hidden; }
</style>
