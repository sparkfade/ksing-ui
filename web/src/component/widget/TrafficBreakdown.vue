<template>
  <dl v-for="row in rows" :key="row.label" class="metrics">
    <div v-for="item in row.items" :key="item.label">
      <dt>{{ row.label }}{{ item.label }}</dt>
      <dd>{{ item.bytes === undefined ? '—' : fmtBytes(item.bytes) }}</dd>
    </div>
  </dl>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { fmtBytes } from '@/util/format'
import type { TrafficStat } from '@/types'

const props = defineProps<{ actual: TrafficStat | null; billed: TrafficStat | null }>()

function metrics(label: string, pair: TrafficStat | null) {
  return { label, items: [
    { label: '上行', bytes: pair?.up },
    { label: '下行', bytes: pair?.down },
    { label: '消耗', bytes: pair ? pair.up + pair.down : undefined },
  ] }
}
const rows = computed(() => [metrics('实际', props.actual), metrics('计费', props.billed)])
</script>

<style scoped>
.metrics {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  margin: 8px 0;
  padding: 10px;
  border: 1px solid var(--c-border);
  border-radius: var(--r-md);
  font-size: 12px;
  color: var(--c-text-dim);
}
.metrics dd {
  color: var(--c-text);
  font-weight: 650;
  font-size: 15px;
  margin: 4px 0 0;
  overflow-wrap: anywhere;
}
</style>
