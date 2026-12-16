<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { api, json, type FeedbackSource, type Reaction } from './api'
import SourcePicker from './SourcePicker.vue'

const props = defineProps<{ conversation: string; messageId: number; reaction: Reaction; unavailable: boolean;
  originalAnswer: string; originalSources: FeedbackSource[] }>()
const current = ref<Reaction>(props.reaction)
watch(() => props.reaction, value => { current.value = value })
const path = computed(() => '/conversations/' + props.conversation + '/messages/' + props.messageId)
const busy = ref(false)
const dialog = ref(false)
const answer = ref('')
const references = ref<FeedbackSource[]>([])
const version = ref<number>()
const unavailableProposal = ref(false)
const replacements = ref<FeedbackSource[]>([])

async function act(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  try { await action() } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '反馈保存失败')
  } finally { busy.value = false }
}

function react(value: 'up' | 'down') {
  return act(async () => {
    const reaction = current.value === value ? 'none' : value
    await api(path.value + '/feedback', json('PUT', { reaction }))
    current.value = reaction
  })
}

function openCorrection() {
  return act(async () => {
    const saved = await api<{ answer: string | null; citations: FeedbackSource[]; version?: number; unavailable?: boolean; replacements?: FeedbackSource[] } | null>(
      path.value + '/correction',
    )
    answer.value = saved?.answer ?? (props.unavailable ? '' : props.originalAnswer)
    references.value = saved?.citations ?? [...props.originalSources]
    version.value = saved?.version
    replacements.value = saved?.replacements || []
    unavailableProposal.value = !!saved?.unavailable
    dialog.value = true
  })
}

function save() {
  return act(async () => {
    const result = await api<{ version: number }>(path.value + '/correction', json('PUT', {
      answer: answer.value.trim(), citations: references.value.map(({ document_id, chunk_id, version }) => ({ document_id, chunk_id, version })),
    }))
    version.value = result.version
    dialog.value = false
    ElMessage.success('纠错已提交，等待管理员复核')
  })
}
</script>

<template>
  <div class="answer-feedback">
    <button v-if="!unavailable || current === 'up'" type="button" class="feedback-button"
      :aria-pressed="current === 'up'" :disabled="busy" @click="react('up')">{{ current === 'up' ? '取消点赞' : '点赞' }}</button>
    <button v-if="!unavailable || current === 'down'" type="button" class="feedback-button"
      :aria-pressed="current === 'down'" :disabled="busy" @click="react('down')">{{ current === 'down' ? '取消点踩' : '点踩' }}</button>
    <button type="button" class="feedback-button" :disabled="busy" @click="openCorrection">纠错</button>
    <el-dialog v-model="dialog" title="提交纠错" width="min(680px, 94vw)">
      <form class="editor" @submit.prevent="save">
        <p class="admin-help">{{ version ? '当前提案版本 ' + version : '提交后由管理员复核。' }}</p>
        <p v-if="unavailableProposal" class="evidence-notice">部分引用已失效，请核对替代原文或手动查找。</p>
        <label :for="'correction-answer-' + messageId">建议答案</label>
        <el-input :id="'correction-answer-' + messageId" v-model="answer" type="textarea" maxlength="4000" :rows="4" />
        <section v-if="unavailableProposal" aria-label="替代引用">
          <strong>按原题推荐的替代引用</strong>
          <p v-if="!replacements.length">未找到可核验的候选原文。</p>
          <div v-for="item in replacements" :key="item.chunk_id" class="source-choice">
            <div>{{ item.filename }} · 版本 {{ item.version }} · {{ item.location }}<p>{{ item.excerpt }}</p></div>
            <el-button native-type="button" :disabled="references.length >= 8 || references.some(r=>r.chunk_id===item.chunk_id)"
              @click="references=[...references,item]">{{ references.some(r=>r.chunk_id===item.chunk_id) ? '已选用' : '选用替代引用' }}</el-button>
          </div>
        </section>
        <strong>正确引用</strong>
        <SourcePicker v-model="references" :path="path + '/correction-sources'" />
        <div class="editor-actions">
          <el-button type="primary" native-type="submit" :loading="busy" :disabled="!answer.trim() && !references.length">提交纠错</el-button>
        </div>
      </form>
    </el-dialog>
  </div>
</template>
