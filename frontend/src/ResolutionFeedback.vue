<script setup lang="ts">
import { ref } from 'vue'
import { ElMessage } from 'element-plus'
import { api, json, type Message } from './api'

const props = defineProps<{ room: string; messageId: number; notice: NonNullable<Message['resolution_notice']> }>()
const emit = defineEmits<{ submitted: [status: 'solved' | 'unresolved'] }>()
const editing = ref(false)
const busy = ref(false)
const parts = ref<string[]>([])
const note = ref('')

async function submit(status: 'solved' | 'unresolved') {
  if (busy.value) return
  busy.value = true
  try {
    await api('/conversations/' + encodeURIComponent(props.room) + '/gap-resolutions/' + props.messageId + '/feedback',
      json('PUT', { status, edition: props.notice.edition, parts: parts.value, note: note.value }))
    editing.value = false
    emit('submitted', status)
    ElMessage.success(status === 'solved' ? '已记录为解决' : '已交回原责任部门')
  } catch (error) {
    ElMessage.error(error instanceof Error ? error.message : '反馈未保存')
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div class="resolution-feedback">
    <el-button size="small" :disabled="busy || notice.feedback === 'solved'" @click="submit('solved')">已解决</el-button>
    <el-button size="small" :disabled="busy" @click="editing = !editing">仍未解决</el-button>
    <fieldset v-if="editing" :disabled="busy">
      <legend>哪些部分还没答到？</legend>
      <label v-for="part in notice.parts" :key="part"><input v-model="parts" type="checkbox" :value="part"> {{ part }}</label>
      <el-input v-model="note" type="textarea" maxlength="500" placeholder="也可以补充说明（选填）" aria-label="未解决的部分" />
      <el-button size="small" @click="submit('unresolved')">提交给原责任部门</el-button>
    </fieldset>
  </div>
</template>

<style scoped>
.resolution-feedback { margin-top: .65rem }
fieldset { display: grid; gap: .5rem; margin-top: .5rem; border: 1px solid #ccd7de }
</style>
