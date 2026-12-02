<template>
  <div class="page">
    <div class="page-head">
      <h2>分流规则</h2>
      <div class="spacer"></div>
      <Button variant="primary" :disabled="saving" @click="openAdd()">添加规则</Button>
    </div>
    <p class="page-sub">规则按顺序匹配，越靠前优先级越高；未命中规则的流量走默认出口。</p>

    <div class="grid2">
      <div class="card">
        <h3 class="card-title">全局默认出口</h3>
        <div class="row">
          <span class="muted">当前生效:</span>
          <Badge :color="data.effective_final === 'reject' ? 'red' : data.effective_final === 'direct' ? 'dim' : 'cyan'">
            {{ data.effective_final }}
          </Badge>
          <Badge v-if="!data.final" color="dim">继承设置</Badge>
        </div>
        <div class="toolbar" style="margin-top: 12px">
          <Select v-model="finalPick" :options="outboundOptions" class="field" />
          <Button small variant="primary" :loading="finalSaving" @click="saveFinal()">保存</Button>
          <Button v-if="data.final" small :loading="finalSaving" @click="clearFinal()">恢复默认</Button>
        </div>
      </div>

      <div class="card">
        <h3 class="card-title">用户专属出口</h3>
        <Empty v-if="!userFinalEntries.length" text="无专属出口，用户走全局默认" />
        <div v-for="[u, o] in userFinalEntries" :key="u" class="uf-row">
          <Badge color="green">{{ u }}</Badge>
          <span class="muted">→</span>
          <Badge :color="o === 'reject' ? 'red' : o === 'direct' ? 'dim' : 'cyan'">{{ o }}</Badge>
          <div class="spacer"></div>
          <Button small variant="danger" @click="delUserFinal(u)">删除</Button>
        </div>
        <div class="toolbar" style="margin-top: 12px">
          <Select v-model="ufUser" :options="availableUsers" class="field" />
          <Select v-model="ufOutbound" :options="outboundOptions" class="field" />
          <Button small variant="primary" :loading="finalSaving" @click="addUserFinal">添加</Button>
        </div>
      </div>
    </div>

    <div class="card">
      <h3 class="card-title">规则优先级<span class="sub">{{ visibleRules.length }} 条</span></h3>
      <div class="toolbar scope-picker">
        <Select v-model="nodeFilter" label="服务器节点视图" :disabled="saving"
          :options="[...serverOptions, { label: '全部规则 · 基础顺序', value: '' }]" />
        <Button v-if="nodeFilter && data.node_orders[nodeFilter]" small :disabled="saving" @click="reorder({ reset: true })">恢复基础顺序</Button>
      </div>
      <p class="muted scope-note">{{ nodeFilter ? '包含此节点的专属规则和共享规则。上移、下移只调整本节点的顺序。' : '基础顺序对未单独排序的节点生效。' }}</p>
      <Spinner v-if="loading" />
      <Empty v-else-if="!visibleRules.length" text="此视图暂无分流规则">
        <Button small variant="primary" @click="openAdd()">添加第一条规则</Button>
      </Empty>
      <div v-else class="rule-list">
        <div v-for="({ r, index }, pos) in visibleRules" :key="index" class="rule-card">
          <span class="idx mono muted">{{ pos + 1 }}</span>
          <div class="rule-cond">
            <strong v-if="!r.rule_set?.length && !condText(r).length" class="chip">全部流量</strong>
            <span v-if="!r.nodes?.length" class="chip">所有节点</span>
            <span v-for="s in r.rule_set" :key="'s' + s" class="chip purple">{{ s }}</span>
            <span v-for="u in r.users" :key="'u' + u" class="chip green">👤 {{ u }}</span>
            <span v-for="n in r.nodes" :key="'n' + n" class="chip">⛁ {{ serverName(n) }}</span>
            <span v-for="t in condText(r)" :key="t" class="chip">{{ t }}</span>
          </div>
          <Badge v-if="r.action === 'reject'" color="red">拒绝</Badge>
          <Badge v-else :color="r.outbound === 'direct' ? 'dim' : 'cyan'">{{ r.outbound }}</Badge>
          <Badge v-if="r.dns" color="purple">dns:{{ r.dns }}</Badge>
          <div class="row rule-acts">
            <Button small :disabled="saving || pos === 0" aria-label="上移" @click="reorder({ index, dir: -1 })">↑</Button>
            <Button small :disabled="saving || pos === visibleRules.length - 1" aria-label="下移" @click="reorder({ index, dir: 1 })">↓</Button>
            <Button small :disabled="saving" @click="openEdit(index)">编辑</Button>
            <Button small variant="danger" :disabled="saving" @click="delRule(index, pos)">删除</Button>
          </div>
        </div>
      </div>
    </div>

    <Drawer v-model:visible="editorVisible" :title="editing ? '编辑分流规则' : '添加规则'" width="500px">
      <p class="muted" style="margin: 0 0 14px; font-size: 12.5px">
        匹配条件可全部留空：所选节点、用户范围内，所有走到这条规则的流量均执行该动作。
        {{ editing ? '修改内容对它的所有生效节点有效，排序不变。' : '规则追加到列表末尾。' }}
      </p>
      <p v-if="editing?.stale" class="muted" role="status">列表已变化，当前草稿未保存。请重新打开该规则后编辑。</p>

      <div class="form-grid">
        <div class="fw">
          <span class="lbl">规则集</span>
          <div v-if="form.rule_set.length" style="margin-bottom: 6px">
            <span v-for="s in form.rule_set" :key="s" class="chip purple">
              {{ s }}
              <b class="x" @click="form.rule_set = form.rule_set.filter((x) => x !== s)">×</b>
            </span>
          </div>
          <input v-model="setSearch" class="rs-input" placeholder="搜索规则集，如 geosite-cn" @input="searchSets" />
          <div v-if="setResults.length" class="rs-list">
            <div
              v-for="r in setResults"
              :key="r.tag"
              class="rs-item"
              :title="r.downloaded ? '已下载' : '未下载, 点击自动下载'"
              @click="pickSet(r)"
            >
              <span class="mono">{{ r.tag }}</span>
              <Badge color="dim">{{ r.source }}</Badge>
              <Badge :color="r.downloaded ? 'green' : 'yellow'">{{ r.downloaded ? '已下载' : '未下载' }}</Badge>
            </div>
          </div>
          <div v-else-if="setSearch.trim() && !setSearching" class="rs-empty">
            <span class="muted">无匹配规则集</span>
            <Button v-if="!setIndexed" small :loading="setBuilding" @click="buildSetIndex">构建规则集清单</Button>
          </div>
        </div>

        <Input v-model="form.domain" label="域名" hint="逗号分隔" placeholder="example.com, google.com" />
        <Input v-model="form.domain_suffix" label="域名后缀" hint="逗号分隔" placeholder="google.com, youtube.com" />
        <Input v-model="form.domain_keyword" label="域名关键字" hint="逗号分隔" placeholder="google" />
        <Input v-model="form.domain_regex" textarea :rows="2" label="域名正则" hint="一行一个表达式" placeholder="^.*\.google\..*$" />
        <Input v-model="form.ip_cidr" label="IP CIDR" hint="逗号分隔" placeholder="91.108.0.0/16" />
        <Input v-model="form.port" label="端口" hint="逗号分隔数字" placeholder="80, 443" />

        <div class="fw2">
          <MultiSelect v-model="form.users" :options="userNames" label="生效用户" hint="不选 = 所有用户" />
        </div>

        <div class="fw2">
          <MultiSelect v-model="form.nodes" :options="serverOptions" label="生效节点" hint="不选 = 所有节点" />
        </div>

        <Select v-model="form.action" label="动作" :options="[
          { label: 'route 转发到出站', value: 'route' },
          { label: 'reject 拒绝', value: 'reject' },
        ]" />
        <Select v-if="form.action === 'route'" v-model="form.outbound" label="出站" :options="directAndNodes" />
        <Select v-model="form.dns" label="DNS 分流" :options="DNS_OPTIONS" />
      </div>

      <template #footer>
        <Button :disabled="saving" @click="editorVisible = false">取消</Button>
        <Button variant="primary" :loading="saving" :disabled="editing?.stale" @click="saveRule">
          {{ editing ? '保存修改' : '添加' }}
        </Button>
      </template>
    </Drawer>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import { useRoute } from 'vue-router'
import Badge from '@/component/ui/Badge.vue'
import Button from '@/component/ui/Button.vue'
import Drawer from '@/component/ui/Drawer.vue'
import Empty from '@/component/ui/Empty.vue'
import Input from '@/component/ui/Input.vue'
import MultiSelect from '@/component/ui/MultiSelect.vue'
import Select from '@/component/ui/Select.vue'
import Spinner from '@/component/ui/Spinner.vue'
import { ApiError, del as httpDel, get, post, put } from '@/util/request'
import { confirmDialog } from '@/util/confirm'
import { condText, DNS_OPTIONS, routeRuleBody, ruleForm } from '@/util/routeRule'
import { toast } from '@/util/toast'
import type { NodeInfo, RoutesData, RulesetItem, ServerItem, UserInfo } from '@/types'

const route = useRoute()

const data = ref<RoutesData>({ rules: [], rule_versions: [], order_version: '', node_orders: {}, final: null, user_final: {}, effective_final: 'direct' })
const nodeFilter = ref('')
const visibleRules = computed(() => {
  const { rules, node_orders } = data.value
  const sid = nodeFilter.value
  const indices = node_orders[sid] ?? rules.flatMap((r, i) =>
    !sid || !r.nodes?.length || r.nodes.includes(sid) ? [i] : [])
  return indices.map(index => ({ index, r: rules[index] }))
})
const nodes = ref<Record<string, NodeInfo>>({})
const servers = ref<ServerItem[]>([])
const userNames = ref<string[]>([])
const loading = ref(true)
const saving = ref(false)
const finalSaving = ref(false)
const finalPick = ref('direct')
const ufUser = ref('')
const ufOutbound = ref('direct')

const editorVisible = ref(false)
const editing = ref<{ index: number; version: string; stale?: boolean }>()
const setSearch = ref('')
const setResults = ref<RulesetItem[]>([])
const setSearching = ref(false)
const setIndexed = ref(true)
const setBuilding = ref(false)
const form = reactive(ruleForm())

const serverOptions = computed(() =>
  servers.value.map((s) => ({ label: `${s.name} (${s.sid})`, value: s.sid }))
    .sort((a, b) => a.label.localeCompare(b.label, 'zh-CN')),
)

function serverName(sid: string): string {
  return servers.value.find((s) => s.sid === sid)?.name ?? sid
}

const outboundOptions = computed(() => [
  { label: 'direct 直连', value: 'direct' },
  { label: 'reject 拒绝', value: 'reject' },
  ...Object.keys(nodes.value).sort().map((t) => ({ label: `节点: ${t}`, value: t })),
])

const directAndNodes = computed(() => [
  { label: 'direct 直连', value: 'direct' },
  ...Object.keys(nodes.value).sort().map((t) => ({ label: `节点: ${t}`, value: t })),
])

const userFinalEntries = computed(() => Object.entries(data.value.user_final).sort())

const availableUsers = computed(() => {
  const used = new Set(Object.keys(data.value.user_final))
  const list = userNames.value.filter((u) => !used.has(u))
  return list.length ? list : ['（无可用用户）']
})

let searchTimer: ReturnType<typeof setTimeout> | undefined
let formRevision = 0

async function load() {
  loading.value = true
  try {
    const [rc, nd, sv, us] = await Promise.all([
      get<RoutesData>('/api/routes'),
      get<Record<string, NodeInfo>>('/api/nodes'),
      get<ServerItem[]>('/api/servers'),
      get<UserInfo[]>('/api/users'),
    ])
    data.value = rc
    nodes.value = nd
    servers.value = sv
    userNames.value = us.map((u) => u.name)
    finalPick.value = rc.final || rc.effective_final
    const avail = userNames.value.filter((u) => !(u in rc.user_final))
    ufUser.value = avail[0] || ''
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    loading.value = false
  }
}

async function saveFinal() {
  finalSaving.value = true
  try {
    await post('/api/routes/final', { outbound: finalPick.value })
    toast('默认出口已保存', 'success')
    load()
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    finalSaving.value = false
  }
}

async function clearFinal() {
  finalSaving.value = true
  try {
    await httpDel('/api/routes/final', {})
    toast('已恢复为设置中的默认出口', 'success')
    load()
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    finalSaving.value = false
  }
}

async function addUserFinal() {
  if (!availableUsers.value.includes(ufUser.value)) {
    toast('请选择用户', 'error')
    return
  }
  finalSaving.value = true
  try {
    await post('/api/routes/final', { outbound: ufOutbound.value, user: ufUser.value })
    toast('专属出口已添加', 'success')
    load()
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    finalSaving.value = false
  }
}

async function delUserFinal(user: string) {
  if (!(await confirmDialog(`删除用户「${user}」的专属出口？`))) return
  try {
    await httpDel('/api/routes/final', { user })
    toast('已删除', 'success')
    load()
  } catch (e) {
    toast((e as Error).message, 'error')
  }
}

async function reorder(change: { index: number; dir: -1 | 1 } | { reset: true }) {
  saving.value = true
  try {
    await post('/api/routes/move', { ...change, node: nodeFilter.value, order_version: data.value.order_version })
    await load()
  } catch (e) {
    toast((e as Error).message, 'error')
    if (e instanceof ApiError && e.status === 409) await load()
  } finally {
    saving.value = false
  }
}

async function delRule(index: number, pos: number) {
  const version = data.value.rule_versions[index]
  if (!(await confirmDialog(`删除当前视图第 ${pos + 1} 条规则？它将从所有生效节点移除。`))) return
  saving.value = true
  try {
    await httpDel(`/api/routes/${index}`, { version })
    toast('已删除', 'success')
    await load()
  } catch (e) {
    toast((e as Error).message, 'error')
    if (e instanceof ApiError && (e.status === 409 || e.status === 404)) await load()
  } finally {
    saving.value = false
  }
}

function openEditor(values: ReturnType<typeof ruleForm>) {
  formRevision++
  clearTimeout(searchTimer)
  Object.assign(form, values)
  setSearch.value = ''
  setResults.value = []
  setSearching.value = false
  editorVisible.value = true
}

function openAdd(preset?: string) {
  editing.value = undefined
  openEditor(ruleForm({ rule_set: preset ? [preset] : [], nodes: nodeFilter.value ? [nodeFilter.value] : [] }))
}

function openEdit(index: number) {
  editing.value = { index, version: data.value.rule_versions[index] }
  openEditor(ruleForm(data.value.rules[index]))
}

function searchSets() {
  clearTimeout(searchTimer)
  const revision = formRevision
  searchTimer = setTimeout(async () => {
    const q = setSearch.value.trim()
    if (!q) {
      setResults.value = []
      return
    }
    setSearching.value = true
    try {
      const r = await get<{ results: RulesetItem[]; indexed: boolean }>(`/api/rulesets?q=${encodeURIComponent(q)}`)
      if (revision !== formRevision || q !== setSearch.value.trim()) return
      setIndexed.value = r.indexed
      setResults.value = r.results.filter((x) => !form.rule_set.includes(x.tag)).slice(0, 20)
    } catch {
      /* 搜索失败静默 */
    } finally {
      if (revision === formRevision) setSearching.value = false
    }
  }, 250)
}

async function buildSetIndex() {
  setBuilding.value = true
  try {
    await post('/api/rulesets/index', {})
    toast('规则集清单已构建', 'success')
    setIndexed.value = true
    searchSets()
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    setBuilding.value = false
  }
}

async function pickSet(r: RulesetItem) {
  const revision = formRevision
  if (!r.downloaded) {
    // 未下载: 自动下载后再选中
    toast(`正在下载 ${r.tag} …`)
    try {
      const res = await post<{ ok: string[]; fail: Record<string, string> }>('/api/rulesets/download', { tags: [r.tag] })
      if (res.fail && res.fail[r.tag]) {
        toast(`下载失败: ${res.fail[r.tag]}`, 'error')
        return
      }
      toast(`${r.tag} 已下载`, 'success')
    } catch (e) {
      toast((e as Error).message, 'error')
      return
    }
  }
  if (revision !== formRevision || !editorVisible.value) return
  if (!form.rule_set.includes(r.tag)) form.rule_set = [...form.rule_set, r.tag]
  setResults.value = setResults.value.filter((x) => x.tag !== r.tag)
}

async function saveRule() {
  const target = editing.value
  if (saving.value || target?.stale) return
  saving.value = true
  try {
    const body = routeRuleBody(form)
    if (target) await put(`/api/routes/${target.index}`, { ...body, version: target.version })
    else await post('/api/routes', body)
    toast(target ? '规则已更新，等待节点同步' : '规则已添加，等待节点同步', 'success')
    editorVisible.value = false
    await load()
  } catch (e) {
    toast((e as Error).message, 'error')
    if (target && e instanceof ApiError && (e.status === 409 || e.status === 404)) {
      target.stale = true
      await load()
    }
  } finally {
    saving.value = false
  }
}

onMounted(async () => {
  await load()
  const preset = route.query.set
  const requested = route.query.node
  nodeFilter.value = serverOptions.value.find(s => s.value === requested)?.value ??
    (preset ? '' : serverOptions.value[0]?.value ?? '')
  if (typeof preset === 'string' && preset) openAdd(preset)
})
</script>

<style scoped>
.scope-picker { align-items: end; flex-wrap: wrap; }
.scope-picker .field { min-width: min(260px, 100%); }
.scope-note { font-size: 13px; margin: 8px 0 16px; }
.grid2 {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(320px, 100%), 1fr));
  gap: 16px;
  margin-bottom: 16px;
}

.grid2 > .card {
  margin-top: 0;
}

.uf-row {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 0;
  border-bottom: 1px dashed var(--c-border);
}

.rule-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.rule-card {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 10px 12px;
  border: 1px solid var(--c-border);
  border-radius: var(--r-md);
  background: var(--c-inset);
  transition: border-color 0.15s var(--ease);
  flex-wrap: wrap;
}

.rule-card:hover {
  border-color: var(--c-border-strong);
}

.idx {
  width: 22px;
  text-align: right;
  flex-shrink: 0;
}

.rule-cond {
  flex: 1;
  min-width: 200px;
  white-space: normal;
}

.rule-acts {
  gap: 6px;
  flex-shrink: 0;
}

.fw {
  grid-column: 1 / -1;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.fw2 {
  grid-column: span 1;
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.lbl {
  font-size: 12.5px;
  color: var(--c-text-dim);
  font-weight: 500;
}

.rs-input {
  width: 100%;
  padding: 9px 12px;
  border-radius: 10px;
  border: 1px solid var(--c-border);
  background: var(--c-inset);
  color: var(--c-text);
  font-size: 13.5px;
  font-family: var(--font);
  outline: none;
  transition: border-color 0.15s var(--ease), box-shadow 0.15s var(--ease);
}

.rs-input:focus {
  border-color: var(--c-primary);
  box-shadow: 0 0 0 3px var(--c-primary-soft);
}

.rs-list {
  border: 1px solid var(--c-border);
  border-radius: 10px;
  background: var(--c-inset);
  max-height: 180px;
  overflow-y: auto;
}

.rs-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 8px 12px;
  cursor: pointer;
  font-size: 12.5px;
  transition: background-color 0.12s var(--ease);
}

.rs-item:hover {
  background: var(--c-primary-soft);
}

.rs-empty {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 6px;
  font-size: 12.5px;
}
</style>
