<script setup lang="ts">
defineProps<{ title: string; status: string; finished: boolean }>()
</script>

<template>
  <li class="desk-record">
    <div class="record-heading">
      <strong>{{ title }}</strong>
      <span class="record-status" :class="{ finished }">{{ status }}</span>
    </div>
    <div class="record-meta"><slot name="meta" /></div>
    <div v-if="$slots.details" class="record-details"><slot name="details" /></div>
    <div v-if="$slots.action" class="record-action"><slot name="action" /></div>
  </li>
</template>

<style scoped>
.desk-record { display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: center; gap: 6px 14px; padding: 14px 4px; border-bottom: 1px solid #dce7e2; overflow-wrap: anywhere; }
.record-heading, .record-meta, .record-details { grid-column: 1; }
.record-heading, .record-meta { display: flex; align-items: baseline; flex-wrap: wrap; gap: 5px 12px; }
.record-heading strong { color: #213d37; font-size: 15px; }
.record-status { font-size: 12px; color: #825118; background: #faf2e7; padding: 2px 7px; border-radius: 5px; }
.record-status.finished { color: #306657; background: #e9f3ef; }
.record-meta, .record-details { color: #536b64; font-size: 13px; line-height: 1.6; font-variant-numeric: tabular-nums; }
.record-action { grid-column: 2; grid-row: 1 / span 2; }
@media (max-width: 560px) { .record-action { grid-column: 1; grid-row: auto; } }
</style>
