<script setup lang="ts">
import { onMounted, onUnmounted, ref } from 'vue'
import { readData, ApiError, accessLabel, type DocumentRow } from './api'

const props = defineProps<{ kbId: string; file: DocumentRow }>()
const emit = defineEmits<{ close: []; 'auth-expired': [] }>()
const loading = ref(true)
const body = ref('')
const error = ref('')
const controller = new AbortController()

onMounted(async () => {
  try {
    const result = await readData<{ text: string }>(`/kbs/${props.kbId}/documents/${props.file.id}/preview`, controller.signal)
    body.value = result.text
  } catch (cause) {
    if (controller.signal.aborted) return
    if (cause instanceof ApiError && cause.status === 401) emit('auth-expired')
    error.value = cause instanceof ApiError ? cause.message : '正文加载失败，请关闭后重试。'
  } finally {
    loading.value = false
  }
})
onUnmounted(() => controller.abort())
</script>

<template>
  <el-dialog :model-value="true" title="文档正文" width="min(840px, 94vw)" align-center
    @update:model-value="emit('close')">
    <h3 class="preview-title">{{ file.filename }}</h3>
    <p class="admin-help">{{ accessLabel(file) }}</p>
    <p v-if="loading" role="status">正在读取正文…</p>
    <p v-else-if="error" role="alert">{{ error }}</p>
    <article v-else-if="body.trim()" class="preview-body" tabindex="0" aria-label="正文">{{ body }}</article>
    <p v-else role="status">这份文档没有可显示的文字。</p>
  </el-dialog>
</template>

<style scoped>
.preview-title { margin: 0; overflow-wrap: anywhere; }
.preview-body { max-height: 60vh; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.8; padding: 12px 4px; border-top: 1px solid var(--el-border-color-light); }
</style>
