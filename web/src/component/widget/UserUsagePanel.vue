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

    <section v-if="!error" aria-label="当前连接">
      <div class="row wrap">
        <h4 class="detail-heading">当前连接 <Badge color="dim">{{ data.connected.length }} 个节点</Badge></h4>
        <Button small :aria-expanded="showConnections" @click="showConnections = !showConnections">
          {{ showConnections ? '收起当前连接' : '查看当前连接' }}
        </Button>
      </div>
      <p v-if="data.connected.length" class="muted">速率为采样间隔内的实际平均速度；客户端 IP 为节点看到的连接来源。</p>
      <article v-for="n in data.connected" :key="n.sid" class="connected">
        <div class="row wrap">
          <strong>{{ n.name }}</strong><code>{{ n.sid }}</code>
          <small class="muted">上报于 {{ new Date(n.at * 1000).toLocaleTimeString() }}</small>
        </div>
        <dl class="connection-rate">
          <div><dt>当前上行</dt><dd>{{ fmtRate(n.rate?.up) }}</dd></div>
          <div><dt>当前下行</dt><dd>{{ fmtRate(n.rate?.down) }}</dd></div>
        </dl>
        <div class="client-sources">
          <span class="muted">客户端 IP</span>
          <code v-for="ip in n.client_ips" :key="ip" class="client-ip">{{ ip }}</code>
          <span v-if="!n.client_ips?.length" class="muted">暂无可用 IP</span>
        </div>
      </article>
      <p v-if="!data.connected.length" class="muted">暂无节点上报该用户的活动连接。</p>
      <UserConnectionsPanel v-if="showConnections" :name="props.name" />
    </section>

    <section class="usage-overview">
      <h4>本周期计费用量</h4>
      <div class="amount"><strong>{{ fmtBytes(used) }}</strong> / {{ data.traffic_limit ? fmtBytes(data.traffic_limit) : '不限量' }}</div>
      <div v-if="data.traffic_limit" class="meter"><i :style="{ width: pct + '%' }"></i></div>
      <p>剩余额度：<strong>{{ data.traffic_limit ? fmtBytes(Math.max(0, data.traffic_limit - used)) : '不限量' }}</strong></p>
      <p class="muted">按节点倍率计费 · {{ data.reset_day ? `每月 ${data.reset_day} 日重置` : '不自动重置' }}
        <template v-if="data.since"> · 上次重置 {{ fmtTime(data.since) }}</template>
      </p>
      <p class="muted">到期时间：{{ data.expire_at ? fmtTime(data.expire_at) : '永久有效' }}</p>
    </section>

    <section aria-label="流量消耗明细">
      <div class="row wrap">
        <h4 class="detail-heading">流量消耗明细</h4>
        <div class="spacer"></div>
        <div class="row" role="group" aria-label="统计范围">
          <Button small :aria-pressed="scope === 'period'" :variant="scope === 'period' ? 'primary' : 'default'"
            @click="selection = 'period'">本周期</Button>
          <Button small :aria-pressed="scope === 'lifetime'" :variant="scope === 'lifetime' ? 'primary' : 'default'"
            @click="selection = 'lifetime'">历史累计</Button>
        </div>
      </div>
      <TrafficBreakdown :actual="scope === 'lifetime' ? data.actual_lifetime : data.actual"
        :billed="scope === 'lifetime' ? data.lifetime : data.traffic" />
      <p class="muted">实际为节点原始传输量；计费按每次上报时的倍率计算。消耗 = 上行 + 下行。</p>
      <p v-if="scope === 'period' && data.actual === null" class="muted">上次重置未记录实际流量的起始值，下次重置后可查看完整周期数据。</p>
    </section>

    <section>
      <div class="row wrap">
        <h4 class="detail-heading">访问日志</h4>
        <Button small :aria-expanded="showAccess" @click="showAccess = !showAccess">{{ showAccess ? '收起访问日志' : '查看访问日志' }}</Button>
      </div>
      <UserAccessPanel v-if="showAccess" :name="props.name" />
    </section>

    <section aria-label="各节点累计流量">
      <h4>各节点累计流量</h4>
      <p class="muted">按实际消耗排序。每个节点分别显示实际与计费累计，不随额度重置。</p>
      <p v-if="!data.nodes.length" class="muted">暂无节点流量记录。</p>
      <article v-for="n in data.nodes" :key="n.sid" class="node-usage" :aria-label="`${n.name} · ${n.sid}`">
        <div class="row wrap">
          <h5>{{ n.name }}</h5><code class="node-id">{{ n.sid }}</code>
          <Badge v-if="n.billing_partial" color="yellow">{{ n.billed ? '计费仅含已记录部分' : '无按节点计费记录' }}</Badge>
        </div>
        <TrafficBreakdown :actual="n" :billed="n.billed" />
      </article>
      <p v-if="data.unattributed_billing.up || data.unattributed_billing.down" class="muted">
        未归属节点的计费：上行 {{ fmtBytes(data.unattributed_billing.up) }} · 下行 {{ fmtBytes(data.unattributed_billing.down) }}
        · 消耗 {{ fmtBytes(data.unattributed_billing.up + data.unattributed_billing.down) }}。这部分已计入用户历史总额。
      </p>
    </section>
  </template>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import Badge from '@/component/ui/Badge.vue'
import Button from '@/component/ui/Button.vue'
import Spinner from '@/component/ui/Spinner.vue'
import TrafficBreakdown from '@/component/widget/TrafficBreakdown.vue'
import UserAccessPanel from '@/component/widget/UserAccessPanel.vue'
import UserConnectionsPanel from '@/component/widget/UserConnectionsPanel.vue'
import { fmtBytes, fmtRate, fmtTime } from '@/util/format'
import { ApiError, get } from '@/util/request'
import { statusLabels } from '@/util/userStatus'
import type { UserUsage } from '@/types'

const props = defineProps<{ name: string }>()
const data = ref<UserUsage>()
const error = ref('')
const busy = ref(false)
const showAccess = ref(false)
const showConnections = ref(false)
const selection = ref<'period' | 'lifetime'>()
const scope = computed(() => selection.value ?? (data.value?.actual === null ? 'lifetime' : 'period'))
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
  timer = setInterval(refresh, 5_000)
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
.detail-heading { margin: 0; }
.node-usage { margin: 12px 0; padding: 12px; border-radius: var(--r-md); background: var(--c-card); border: 1px solid var(--c-border); }
.node-usage h5 { margin: 0; font-size: 13px; overflow-wrap: anywhere; }
.connected { padding: 10px 0; border-bottom: 1px dashed var(--c-border); }
.connected code, .node-id { color: var(--c-text-dim); }
.connection-rate { display: flex; flex-wrap: wrap; gap: 6px 22px; margin: 8px 0; font-size: 13px; }
.connection-rate div { display: flex; gap: 8px; }
.connection-rate dt { color: var(--c-text-dim); }
.connection-rate dd { margin: 0; font-variant-numeric: tabular-nums; }
.client-sources { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 12px; }
.connected .client-ip { padding: 2px 6px; border: 1px solid var(--c-border); border-radius: 5px; overflow-wrap: anywhere; }
.node-id { font-size: 12px; }
.error { color: var(--c-red); }
</style>
