<template>
  <p v-if="error" role="status" class="error">{{ error }} <Button small @click="refresh">重试</Button></p>
  <Spinner v-if="!data && !error" text="读取用量与连接…" />
  <template v-if="data">
    <div class="row wrap">
      <Badge :color="statusLabels[data.status].color">{{ statusLabels[data.status].text }}</Badge>
      <div class="spacer"></div>
      <small class="muted">{{ new Date(data.as_of * 1000).toLocaleTimeString() }} 更新</small>
      <Button small :loading="busy" @click="refresh">刷新</Button>
    </div>

    <section class="usage-overview">
      <h4>本周期计费用量</h4>
      <div class="amount"><strong>{{ fmtBytes(used) }}</strong> / {{ data.traffic_limit ? fmtBytes(data.traffic_limit) : '不限量' }}</div>
      <div v-if="data.traffic_limit" class="meter"><i :style="{ width: pct + '%' }"></i></div>
      <div class="metrics">
        <div>上传<strong>{{ fmtBytes(data.traffic.up) }}</strong></div>
        <div>下载<strong>{{ fmtBytes(data.traffic.down) }}</strong></div>
        <div>剩余额度<strong>{{ data.traffic_limit ? fmtBytes(Math.max(0, data.traffic_limit - used)) : '不限量' }}</strong></div>
      </div>
      <p class="muted">按节点倍率计费 · {{ data.reset_day ? `每月 ${data.reset_day} 日重置` : '不自动重置' }}
        <template v-if="data.since"> · 上次重置 {{ fmtTime(data.since) }}</template>
      </p>
      <p class="muted">到期时间：{{ data.expire_at ? fmtTime(data.expire_at) : '永久有效' }}</p>
    </section>

    <section>
      <h4>当前连接 <Badge color="dim">{{ data.connected.length }} 个节点</Badge></h4>
      <div v-for="n in data.connected" :key="n.sid" class="connected">
        <strong>{{ n.name }}</strong><code>{{ n.sid }}</code>
        <small class="muted">上报于 {{ fmtTime(n.at) }}</small>
      </div>
      <p v-if="!data.connected.length" class="muted">暂无节点上报该用户的活动连接。</p>
    </section>

    <section>
      <h4>各节点累计实际流量</h4>
      <p class="muted">按实际传输量排序，不乘倍率，不随额度重置。</p>
      <div class="table-wrap" v-if="data.nodes.length">
        <table class="tbl">
          <thead><tr><th>节点</th><th>上传</th><th>下载</th><th>合计</th></tr></thead>
          <tbody><tr v-for="n in data.nodes" :key="n.sid">
            <td>{{ n.name }}<small class="node-id">{{ n.sid }}</small></td>
            <td>{{ fmtBytes(n.up) }}</td><td>{{ fmtBytes(n.down) }}</td><td>{{ fmtBytes(n.up + n.down) }}</td>
          </tr></tbody>
        </table>
      </div>
      <p v-else class="muted">暂无流量记录。</p>
      <p class="lifetime">历史累计计费 <strong>{{ fmtBytes(data.lifetime.up + data.lifetime.down) }}</strong>
        <small>↑ {{ fmtBytes(data.lifetime.up) }}　↓ {{ fmtBytes(data.lifetime.down) }}</small>
      </p>
    </section>
  </template>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import Badge from '@/component/ui/Badge.vue'
import Button from '@/component/ui/Button.vue'
import Spinner from '@/component/ui/Spinner.vue'
import { fmtBytes, fmtTime } from '@/util/format'
import { ApiError, get } from '@/util/request'
import { statusLabels } from '@/util/userStatus'
import type { UserUsage } from '@/types'

const props = defineProps<{ name: string }>()
const data = ref<UserUsage>()
const error = ref('')
const busy = ref(false)
const used = computed(() => (data.value?.traffic.up ?? 0) + (data.value?.traffic.down ?? 0))
const pct = computed(() => Math.min(100, 100 * used.value / (data.value?.traffic_limit || 1)))
let timer: ReturnType<typeof setInterval>
async function refresh() {
  if (busy.value || document.hidden) return
  busy.value = true
  try {
    data.value = await get<UserUsage>(`/api/users/${encodeURIComponent(props.name)}/usage`)
    error.value = ''
  } catch (e) {
    if (e instanceof ApiError && e.status === 404) data.value = undefined
    error.value = (e as Error).message + (data.value ? '（保留上次数据）' : '')
  } finally {
    busy.value = false
  }
}
onMounted(() => {
  void refresh()
  timer = setInterval(refresh, 10_000)
  document.addEventListener('visibilitychange', refresh)
})
onUnmounted(() => {
  clearInterval(timer)
  document.removeEventListener('visibilitychange', refresh)
})
</script>

<style scoped>
section { margin: 18px 0; }
h4 { margin: 0 0 10px; font-size: 14px; }
p { margin: 8px 0; font-size: 13px; }
.usage-overview { border: 1px solid var(--c-border); border-radius: var(--r-md); padding: 18px; background: var(--c-inset); }
.amount { color: var(--c-text-dim); margin-bottom: 10px; }
.amount strong { font-size: 27px; color: var(--c-text); }
.metrics { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; margin: 16px 0; font-size: 12px; color: var(--c-text-dim); }
.metrics strong { display: block; color: var(--c-text); font-size: 15px; margin-top: 4px; }
.connected, .lifetime { display: flex; align-items: baseline; flex-wrap: wrap; gap: 8px; padding: 8px 0; }
.connected { border-bottom: 1px dashed var(--c-border); }
.connected code, .node-id, .lifetime small { color: var(--c-text-dim); }
.node-id { display: block; }
.error { color: var(--c-red); }
</style>
