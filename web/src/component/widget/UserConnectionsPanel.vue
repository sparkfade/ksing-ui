<template>
  <div class="connection-details">
    <div class="row wrap">
      <p class="muted">只显示节点当前观测到的连接。目标为域名或 IP；客户端 IP 是节点看到的连接来源。</p>
      <div class="spacer"></div>
      <Button small :loading="loading" @click="refresh(true)">刷新连接</Button>
    </div>
    <p v-if="error" class="error" role="alert">{{ error }}</p>
    <Spinner v-else-if="!data" text="读取当前连接…" />
    <template v-else>
      <p v-if="!data.nodes.length" class="muted">暂无节点上报该用户的活动连接。</p>
      <article v-for="node in data.nodes" :key="node.sid" class="connection-node" :aria-label="`当前连接 · ${node.name}`">
        <div class="row wrap">
          <h5>{{ node.name }}</h5><code>{{ node.sid }}</code>
          <small class="muted">上报于 {{ new Date(node.at * 1000).toLocaleTimeString() }}</small>
          <Badge v-if="node.truncated" color="yellow">仅显示部分连接</Badge>
        </div>
        <p v-if="node.connections === null" class="muted">节点未上报连接明细，请确认 HTTPS Agent 已升级且核心连接 API 可用。</p>
        <p v-else-if="!node.connections.length" class="muted">当前快照中没有可显示的连接。</p>
        <template v-else>
          <div class="table-wrap">
            <table class="tbl" aria-label="按客户端 IP 汇总的速率">
              <thead><tr><th>客户端 IP</th><th>连接数</th><th>当前上行</th><th>当前下行</th></tr></thead>
              <tbody>
                <tr v-for="source in node.sources" :key="source.ip">
                  <td><code>{{ source.ip || '未知来源' }}</code></td>
                  <td>{{ source.count }}</td>
                  <td class="mono">{{ fmtRate(source.rate?.up) }}</td>
                  <td class="mono">{{ fmtRate(source.rate?.down) }}
                    <small v-if="source.partial && source.rate" class="muted">（仅含已采样连接）</small>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
          <div class="table-wrap">
            <table class="tbl" aria-label="当前连接列表">
              <thead><tr><th>目标</th><th>客户端 IP</th><th>上行</th><th>下行</th><th>操作</th></tr></thead>
              <tbody>
                <tr v-for="connection in node.connections" :key="connection.id">
                  <td class="target"><code>{{ destination(connection) }}</code>
                    <small v-if="connection.network" class="muted"> {{ connection.network.toUpperCase() }}</small>
                  </td>
                  <td><code>{{ connection.client_ip || '未知来源' }}</code></td>
                  <td class="mono">{{ fmtRate(connection.rate?.up) }}</td>
                  <td class="mono">{{ fmtRate(connection.rate?.down) }}</td>
                  <td>
                    <Button small variant="danger" :loading="sending === connection.id"
                      :disabled="!!sending || waiting.has(`${node.sid}/${connection.id}`)"
                      @click="disconnect(node, connection)">
                      {{ waiting.has(`${node.sid}/${connection.id}`) ? '等待节点处理' : '断开连接' }}
                    </Button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </template>
      </article>
      <div v-if="data.actions.length" class="action-results" aria-label="断开连接结果">
        <h5>断开连接结果</h5>
        <p v-for="action in data.actions.slice(0, 8)" :key="action.request" role="status">
          {{ action.node_name }} · {{ new Date(action.at * 1000).toLocaleTimeString() }} · {{ actionLabels[action.status] }}
        </p>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import Badge from '@/component/ui/Badge.vue'
import Button from '@/component/ui/Button.vue'
import Spinner from '@/component/ui/Spinner.vue'
import { confirmDialog } from '@/util/confirm'
import { fmtRate } from '@/util/format'
import { get, post } from '@/util/request'
import { toast } from '@/util/toast'
import type { TrafficStat } from '@/types'

const actionLabels = {
  queued: '等待 Agent 下次上报',
  sent: '已下发，等待节点回执',
  closed: '节点已处理，连接已断开或已结束',
  gone: '连接已自然结束',
  failed: '节点未能确认或断开该连接',
  expired: '未下发，请刷新后重试',
  unknown: '未收到节点回执，请刷新确认',
  cancelled: '节点或用户分配已变更',
}
interface Connection {
  id: string
  client_ip: string
  site: string
  port: number
  network: string
  rate: TrafficStat | null
}
interface NodeSnapshot {
  sid: string
  name: string
  at: number
  truncated: boolean
  sources: { ip: string; count: number; partial: boolean; rate: TrafficStat | null }[]
  connections: Connection[] | null
}
interface Snapshot {
  nodes: NodeSnapshot[]
  actions: { request: string; connection: string; sid: string; node_name: string; at: number; status: keyof typeof actionLabels }[]
}

const props = defineProps<{ name: string }>()
const url = `/api/users/${encodeURIComponent(props.name)}/connections`
const data = ref<Snapshot>()
const error = ref('')
const loading = ref(false)
const sending = ref('')
const waiting = computed(() => new Set(data.value?.actions.filter(a => a.status === 'queued' || a.status === 'sent')
  .map(a => `${a.sid}/${a.connection}`)))
let read: AbortController | undefined
let mounted = true
let timer: ReturnType<typeof setInterval>

function destination(connection: Connection) {
  if (!connection.site) return '未知目标'
  const host = connection.site.includes(':') && connection.port ? `[${connection.site}]` : connection.site
  return connection.port ? `${host}:${connection.port}` : host
}

async function refresh(force = false) {
  if (!mounted || document.hidden || (read && !force)) return
  read?.abort()
  const current = new AbortController()
  read = current
  loading.value = true
  try {
    const result = await get<Snapshot>(url, current.signal)
    if (!current.signal.aborted) {
      data.value = result
      error.value = ''
    }
  } catch (e) {
    if (!current.signal.aborted) error.value = (e as Error).message
  } finally {
    if (read === current) {
      read = undefined
      loading.value = false
    }
  }
}

async function disconnect(node: NodeSnapshot, connection: Connection) {
  if (sending.value) return
  sending.value = connection.id
  try {
    const confirmed = await confirmDialog(`断开 ${node.name} 上到 ${destination(connection)} 的这条连接？\n客户端仍可重新连接。`)
    if (!mounted || !confirmed) return
    await post(`${url}/close`, { sid: node.sid, connection: connection.id })
    if (mounted) toast('断开请求已提交，等待节点处理', 'info')
  } catch (e) {
    if (mounted) toast((e as Error).message, 'error')
  } finally {
    sending.value = ''
    void refresh(true)
  }
}

function poll() { void refresh() }
onMounted(() => {
  poll()
  timer = setInterval(poll, 5_000)
  document.addEventListener('visibilitychange', poll)
})
onUnmounted(() => {
  mounted = false
  read?.abort()
  clearInterval(timer)
  document.removeEventListener('visibilitychange', poll)
})
</script>

<style scoped>
.connection-details { margin-top: 12px; }
.connection-details p { margin: 6px 0; font-size: 13px; }
.connection-node, .action-results {
  padding: 12px; margin: 10px 0; border: 1px solid var(--c-border); border-radius: var(--r-md);
}
.connection-node h5, .action-results h5 { margin: 0; font-size: 13px; }
.table-wrap { margin-top: 10px; }
.target { white-space: normal; overflow-wrap: anywhere; min-width: 140px; max-width: 380px; }
.error { color: var(--c-red); }
</style>
