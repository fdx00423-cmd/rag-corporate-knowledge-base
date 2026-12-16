<script setup lang="ts">
import { useLiveRefresh } from './liveRefresh'
import { onMounted, ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api } from './api'

interface Metrics {
  enabled: boolean; lookups: number; hits: number; misses: number; semantic_hits: number
  hit_rate: number | null; reviewed_hits: number; incorrect_hits: number; mis_hit_rate: number | null
  negative_feedback_hits: number; model_calls_avoided: number; saved_tokens: number
  measured_reference_tokens: number; estimated_reference_tokens: number; similarity: number; ttl_seconds: number
}
const metrics = ref<Metrics>()
const loading = ref(false)
const percent = (rate: number | null) => rate === null ? '暂无样本' : (rate * 100).toFixed(1) + '%'
const number = (value: number) => value.toLocaleString('zh-CN')

async function load() {
  loading.value = true
  try { metrics.value = await api<Metrics>('/admin/cache-metrics') }
  catch (error) { ElMessage.error(error instanceof Error ? error.message : '指标加载失败') }
  finally { loading.value = false }
}
useLiveRefresh(async () => {
  if (!loading.value) metrics.value = await api<Metrics>('/admin/cache-metrics')
}, 15000)
onMounted(load)
</script>

<template>
  <section class="admin-content" aria-label="缓存指标">
    <div class="gap-toolbar">
      <p class="admin-help">统计已执行缓存查找的问答。命中后复用已核验答案，省去一次生成调用。</p>
      <el-button :loading="loading" @click="load">刷新指标</el-button>
    </div>
    <template v-if="metrics">
      <div class="admin-metrics">
        <article><h2>命中率</h2><strong>{{ percent(metrics.hit_rate) }}</strong><p>{{ metrics.hits }} 次命中 / {{ metrics.lookups }} 次查找</p></article>
        <article><h2>相似命中</h2><strong>{{ metrics.semantic_hits }}</strong><p>{{ metrics.misses }} 次未命中</p></article>
        <article><h2>省去的生成调用</h2><strong>{{ metrics.model_calls_avoided }}</strong><p>约 {{ number(metrics.saved_tokens) }} 个 Token</p></article>
        <article><h2>复核样本误命中率</h2><strong>{{ percent(metrics.mis_hit_rate) }}</strong>
          <p>{{ metrics.incorrect_hits }} 次误命中 / {{ metrics.reviewed_hits }} 次人工复核</p></article>
      </div>
      <div class="admin-index">
        <h2>统计口径</h2>
        <p class="admin-help">参考原调用实际用量 {{ number(metrics.measured_reference_tokens) }} Token，
          按原提示词和输出估算 {{ number(metrics.estimated_reference_tokens) }} Token。</p>
        <p class="admin-help">有点踩或纠错的命中 {{ metrics.negative_feedback_hits }} 次。管理员可在反馈复核中确认是否误命中。</p>
        <p class="admin-help">缓存{{ metrics.enabled ? '已启用' : '已停用' }} · 相似度阈值 {{ metrics.similarity }} · 有效期 {{ metrics.ttl_seconds }} 秒。</p>
      </div>
    </template>
    <p v-else role="status">{{ loading ? '正在加载指标…' : '暂无数据' }}</p>
  </section>
</template>
