<template>
  <div class="access-panel">
    <p v-if="result" class="muted">保留 {{ result.retention_days }} 天 · {{ result.enabled ? '收集中' : '已暂停收集' }}。
      只记录目标域名或 IP；次数按连接统计，不等于网页浏览次数。</p>
    <div class="row wrap" role="group" aria-label="访问日志视图">
      <Button small :variant="view === 'sites' ? 'primary' : 'default'" :aria-pressed="view === 'sites'" @click="setView('sites')">站点次数</Button>
      <Button small :variant="view === 'events' ? 'primary' : 'default'" :aria-pressed="view === 'events'" @click="setView('events')">连接日志</Button>
    </div>
    <form class="access-filters row wrap" @submit.prevent="applyFilters">
      <Select v-model="node" label="节点" :options="nodeOptions" />
      <Input v-model="site" label="目标域名或 IP" placeholder="请输入完整域名或 IP" />
      <Button small type="submit" :loading="loading">查询</Button>
    </form>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <Spinner v-else-if="loading" text="读取访问记录…" />
    <p v-else-if="!result?.rows.length" class="muted">没有符合条件的访问记录。</p>
    <div v-else class="table-wrap">
      <table class="tbl">
        <thead>
          <tr><th>节点</th><th>目标</th><th v-if="view === 'sites'">连接次数</th><th>{{ view === 'sites' ? '最近连接' : '连接时间' }}</th></tr>
        </thead>
        <tbody>
          <tr v-for="(entry, i) in result.rows" :key="i">
            <td>{{ nodeNames.get(entry.node) || entry.node }}</td>
            <td class="site"><code>{{ entry.site }}</code></td>
            <td v-if="view === 'sites'">{{ entry.count }}</td>
            <td class="mono">{{ new Date(entry.at).toLocaleString() }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-if="page > 1 || result?.has_more" class="row access-pages">
      <Button small :disabled="page === 1 || loading" @click="move(-1)">上一页</Button>
      <span class="muted">第 {{ page }} 页</span>
      <Button small :disabled="!result?.has_more || loading" @click="move(1)">下一页</Button>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import Button from '@/component/ui/Button.vue'
import Input from '@/component/ui/Input.vue'
import Select from '@/component/ui/Select.vue'
import Spinner from '@/component/ui/Spinner.vue'
import { post } from '@/util/request'

type View = 'sites' | 'events'
interface AccessResult {
  enabled: boolean
  retention_days: number
  nodes: { sid: string; name: string }[]
  rows: { node: string; site: string; at: number; count?: number }[]
  has_more: boolean
}

const props = defineProps<{ name: string }>()
const view = ref<View>('sites')
const node = ref('')
const site = ref('')
const page = ref(1)
const loading = ref(false)
const error = ref('')
const result = ref<AccessResult>()
const nodeNames = computed(() => new Map(result.value?.nodes.map(n => [n.sid, n.name])))
const nodeOptions = computed(() => [
  { label: '全部节点', value: '' },
  ...(result.value?.nodes.map(n => ({ label: n.name, value: n.sid })) ?? []),
])
let filters = { node: '', site: '' }
let request: AbortController | undefined

async function load() {
  request?.abort()
  const current = new AbortController()
  request = current
  loading.value = true
  error.value = ''
  try {
    const data = await post<AccessResult>(`/api/users/${encodeURIComponent(props.name)}/access`,
      { view: view.value, page: page.value, ...filters }, current.signal)
    if (!current.signal.aborted) result.value = data
  } catch (e) {
    if (!current.signal.aborted) error.value = (e as Error).message
  } finally {
    if (!current.signal.aborted) loading.value = false
  }
}

function setView(value: View) {
  view.value = value
  page.value = 1
  void load()
}
function applyFilters() {
  filters = { node: node.value, site: site.value.trim() }
  page.value = 1
  void load()
}
function move(step: number) {
  page.value += step
  void load()
}

onMounted(load)
onUnmounted(() => request?.abort())
</script>

<style scoped>
.access-panel { margin-top: 10px; }
.access-filters { align-items: end; margin: 10px 0; }
.access-pages { margin-top: 10px; }
.site { white-space: normal; overflow-wrap: anywhere; max-width: 480px; }
.error { color: var(--c-red); }
</style>
