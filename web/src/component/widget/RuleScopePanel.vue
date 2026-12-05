<template>
  <div>
    <Spinner v-if="loading" />
    <p v-else-if="loadError" class="muted" role="alert">
      {{ loadError }} <Button small @click="load">重试</Button>
    </p>
    <template v-else>
      <p v-if="userName" class="scope-note muted">
        指定此用户的规则按节点分组。不限节点的规则单独列出，仍会参与各节点匹配；
        完整匹配顺序可在 <RouterLink to="/routes">分流规则</RouterLink> 查看。
      </p>
      <section v-for="group in ruleGroups" :key="group.sid" :aria-label="group.title"
        class="rule-list" :class="{ 'rule-group': userName }">
        <div v-if="userName" class="group-head row wrap">
          <h5>{{ group.title }}</h5>
          <code v-if="group.server" class="scope-chip muted">{{ group.sid }}</code>
          <Badge color="dim">{{ group.entries.length }} 条</Badge>
          <Badge v-if="group.server?.enabled === false" color="yellow">已禁用</Badge>
          <Badge v-if="group.server && !assignedToUser(group.server)" color="dim">未分配给此用户</Badge>
          <div class="spacer"></div>
          <Button v-if="!group.sid || group.server" small :disabled="saving" @click="openAdd(group.sid)">添加规则</Button>
        </div>
        <p v-if="userName && !group.entries.length" class="group-empty muted">此范围暂无规则。</p>
        <Empty v-else-if="!group.entries.length" text="暂无专属规则" />
        <div v-for="entry in group.entries" :key="entry.index" class="rule-row">
          <div class="rule-cond">
            <span v-for="s in entry.rule.rule_set" :key="'s' + s" class="chip purple">{{ s }}</span>
            <span v-for="t in condText(entry.rule)" :key="t" class="chip">{{ t }}</span>
            <span v-if="!entry.rule.rule_set?.length && !condText(entry.rule).length" class="muted">全部流量</span>
            <template v-if="!userName || sharedUserRule(entry.rule)">
              <span v-for="u in entry.rule.users" :key="'u' + u" class="chip green">{{ u }}</span>
            </template>
            <span v-if="!userName || (entry.rule.nodes?.length ?? 0) > 1" class="scope-chip muted">{{ scopeText(entry.rule) }}</span>
          </div>
          <Badge v-if="entry.rule.action === 'reject'" color="red">拒绝</Badge>
          <Badge v-else :color="entry.rule.outbound === 'direct' ? 'dim' : 'cyan'">{{ entry.rule.outbound }}</Badge>
          <Badge v-if="entry.rule.dns" color="purple">dns:{{ entry.rule.dns }}</Badge>
          <span v-if="sharedUserRule(entry.rule)" class="scope-chip muted">多用户共享 · 请在分流规则页管理</span>
          <div v-else class="row rule-acts">
            <Button small :disabled="saving" @click="openEdit(entry)">编辑</Button>
            <Button small variant="danger" :disabled="saving" @click="delRule(entry, group.sid)">
              {{ canDetach(entry.rule, group.sid) ? '从本节点移除' : '删除' }}
            </Button>
          </div>
        </div>
      </section>
    </template>

    <section v-if="editing || addSid !== null" aria-label="规则编辑区">
      <h4 ref="editorHeading" tabindex="-1" class="add-title">
        {{ editing ? `编辑第 ${editing.entry.index + 1} 条规则 · ${scopeText(editing.entry.rule)}` : `添加规则${userName ? ` · ${groupTitle(addSid ?? '')}` : ''}` }}
      </h4>
      <p v-if="editing?.stale" class="muted" role="status">列表已变化，当前草稿未保存。请重新打开该规则后编辑。</p>
      <p v-else-if="editing" class="muted">保留原有优先级、用户和节点范围。修改对该规则的所有生效节点有效。</p>
      <p class="muted">不填匹配条件即对范围内的全部流量执行动作。</p>
      <div class="form-grid">
        <div class="fw">
          <span class="lbl">规则集<i class="hint">搜索选择；未下载项点击后自动下载</i></span>
          <div v-if="form.rule_set.length" style="margin-bottom: 6px">
            <span v-for="s in form.rule_set" :key="s" class="chip purple">
              {{ s }}
              <b class="x" @click="form.rule_set = form.rule_set.filter((x) => x !== s)">×</b>
            </span>
          </div>
          <input v-model="setSearch" class="rs-input" placeholder="搜索规则集，如 geosite-cn" @input="searchSets" />
          <div v-if="setResults.length" class="rs-list">
            <div v-for="r in setResults" :key="r.tag" class="rs-item" @click="pickSet(r)">
              <span class="mono">{{ r.tag }}</span>
              <span class="row" style="gap: 6px">
                <Badge v-if="downloading === r.tag" color="yellow">下载中…</Badge>
                <Badge v-else-if="r.downloaded === false" color="yellow">未下载</Badge>
                <Badge color="dim">{{ r.source }}</Badge>
              </span>
            </div>
          </div>
        </div>
        <Input v-model="form.domain" label="域名" hint="逗号分隔" placeholder="example.com, google.com" />
        <Input v-model="form.domain_suffix" label="域名后缀" hint="逗号分隔" placeholder="google.com" />
        <Input v-model="form.domain_keyword" label="域名关键字" hint="逗号分隔" placeholder="google" />
        <Input v-model="form.domain_regex" textarea :rows="2" label="域名正则" hint="一行一个表达式" placeholder="^.*\.google\..*$" />
        <Input v-model="form.ip_cidr" label="IP CIDR" hint="逗号分隔" placeholder="91.108.0.0/16" />
        <Input v-model="form.port" label="端口" hint="逗号分隔数字" placeholder="80, 443" />
        <Select v-model="form.outbound" label="出站" :options="outboundOptions" :disabled="reject" />
        <div class="field-row">
          <Toggle v-model="reject" label="拒绝该流量 (reject)" />
        </div>
        <Select v-model="form.dns" label="DNS 分流" :options="DNS_OPTIONS" />
      </div>
      <div class="row" style="margin-top: 14px; justify-content: flex-end">
        <Button v-if="editing || userName" :disabled="saving" @click="resetEditor">取消{{ editing ? '编辑' : '添加' }}</Button>
        <Button variant="primary" :loading="saving" :disabled="loading || !!loadError || !!downloading || editing?.stale" @click="saveRule">
          {{ editing ? '保存修改' : '添加规则' }}
        </Button>
      </div>
    </section>
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, onMounted, reactive, ref } from 'vue'
import Badge from '@/component/ui/Badge.vue'
import Button from '@/component/ui/Button.vue'
import Empty from '@/component/ui/Empty.vue'
import Input from '@/component/ui/Input.vue'
import Select from '@/component/ui/Select.vue'
import Spinner from '@/component/ui/Spinner.vue'
import Toggle from '@/component/ui/Toggle.vue'
import { ApiError, del as httpDel, get, post, put } from '@/util/request'
import { confirmDialog } from '@/util/confirm'
import { condText, DNS_OPTIONS, routeRuleBody, ruleForm } from '@/util/routeRule'
import { toast } from '@/util/toast'
import type { NodeInfo, RouteRule, RoutesData, RulesetItem, ServerItem } from '@/types'

const props = defineProps<{
  nodeSid?: string
  userName?: string
}>()

const rules = ref<RouteRule[]>([])
const versions = ref<string[]>([])
const nodeOrders = ref<RoutesData['node_orders']>({})
const nodeTags = ref<string[]>([])
const servers = ref<ServerItem[]>([])
const loading = ref(true)
const loadError = ref('')
const saving = ref(false)
const setSearch = ref('')
const setResults = ref<RulesetItem[]>([])
const downloading = ref('')
const editorHeading = ref<HTMLElement>()
type RuleEntry = { rule: RouteRule; index: number; version: string }
type RuleGroup = { sid: string; title: string; entries: RuleEntry[]; server?: ServerItem }
const editing = ref<{ entry: RuleEntry; stale?: boolean }>()
const addSid = ref<string | null>(props.nodeSid ?? null)
let searchTimer: ReturnType<typeof setTimeout> | undefined
let formRevision = 0

function newScopedRule(sid: string) {
  return ruleForm({
    users: props.userName ? [props.userName] : [],
    nodes: sid ? [sid] : [],
  })
}

const form = reactive(newScopedRule(addSid.value ?? ''))
const reject = computed({
  get: () => form.action === 'reject',
  set: (value: boolean) => { form.action = value ? 'reject' : 'route' },
})

const bySid = computed(() => new Map(servers.value.map(s => [s.sid, s])))
const ruleGroups = computed<RuleGroup[]>(() => {
  const entries = rules.value.map((rule, index) => ({ rule, index, version: versions.value[index] }))
  const ordered = (sid: string) => nodeOrders.value[sid]?.map(index => entries[index]) ?? entries
  if (!props.userName) {
    const sid = props.nodeSid ?? ''
    return [{ sid, title: '当前节点规则', entries: ordered(sid)
      .filter(e => e?.rule.nodes?.includes(sid) && !e.rule.users?.length) }]
  }
  const name = props.userName
  const scoped = entries.filter(({ rule }) => rule.users?.includes(name))
  const sids = new Set([...bySid.value.keys(), ...scoped.flatMap(({ rule }) => rule.nodes ?? [])])
  const groups = Array.from(sids, sid => ({
    sid, title: groupTitle(sid), server: bySid.value.get(sid),
    entries: ordered(sid).filter(e => e?.rule.users?.includes(name) && e.rule.nodes?.includes(sid)),
  })).sort((a, b) => a.title.localeCompare(b.title, 'zh-CN') || a.sid.localeCompare(b.sid))
  return [{ sid: '', title: groupTitle(''), entries: scoped.filter(({ rule }) => !rule.nodes?.length) }, ...groups]
})

const outboundOptions = computed(() => [
  { label: 'direct 直连', value: 'direct' },
  ...nodeTags.value.map((t) => ({ label: `节点: ${t}`, value: t })),
])

function groupTitle(sid: string): string {
  return sid ? bySid.value.get(sid)?.name ?? `未知节点 · ${sid}` : '所有节点'
}

function assignedToUser(server: ServerItem) {
  return server.users_mode === 'all' || (server.users_mode === 'selected' && server.users.includes(props.userName ?? ''))
}

function scopeText(rule: RouteRule) {
  return rule.nodes?.length ? rule.nodes.map(groupTitle).join('、') : groupTitle('')
}

function sharedUserRule(rule: RouteRule) {
  return !!props.userName && !!rule.users?.some(name => name !== props.userName)
}

function canDetach(rule: RouteRule, sid: string) {
  return !!props.userName && !!sid && !!rule.nodes?.includes(sid) && rule.nodes.some(node => node !== sid)
}

async function load() {
  loading.value = true
  loadError.value = ''
  try {
    const [rc, nd, sv] = await Promise.all([
      get<RoutesData>('/api/routes'),
      get<Record<string, NodeInfo>>('/api/nodes'),
      get<ServerItem[]>('/api/servers'),
    ])
    rules.value = rc.rules
    nodeOrders.value = rc.node_orders
    versions.value = rc.rule_versions
    if (editing.value && editing.value.entry.version !== versions.value[editing.value.entry.index]) editing.value.stale = true
    nodeTags.value = Object.keys(nd).sort()
    servers.value = sv
  } catch (e) {
    loadError.value = `读取分流规则失败：${(e as Error).message}`
  } finally {
    loading.value = false
  }
}

function setForm(values: ReturnType<typeof ruleForm>) {
  formRevision++
  clearTimeout(searchTimer)
  Object.assign(form, values)
  setSearch.value = ''
  setResults.value = []
}

function resetEditor() {
  editing.value = undefined
  addSid.value = props.nodeSid ?? null
  setForm(newScopedRule(addSid.value ?? ''))
}

async function focusEditor() {
  await nextTick()
  editorHeading.value?.focus({ preventScroll: true })
  editorHeading.value?.scrollIntoView({ block: 'nearest' })
}

function openAdd(sid: string) {
  editing.value = undefined
  addSid.value = sid
  setForm(newScopedRule(sid))
  void focusEditor()
}

function openEdit(entry: RuleEntry) {
  editing.value = { entry }
  setForm(ruleForm(entry.rule))
  void focusEditor()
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
    try {
      const r = await get<{ results: RulesetItem[] }>(`/api/rulesets?q=${encodeURIComponent(q)}`)
      if (revision !== formRevision || q !== setSearch.value.trim()) return
      setResults.value = r.results.filter((x) => !form.rule_set.includes(x.tag)).slice(0, 20)
    } catch {
      /* 搜索失败静默 */
    }
  }, 250)
}

async function pickSet(r: RulesetItem) {
  if (downloading.value) return
  const revision = formRevision
  if (r.downloaded === false) {
    downloading.value = r.tag
    try {
      const res = await post<{ ok: string[]; fail: Record<string, string> }>('/api/rulesets/download', { tags: [r.tag] })
      if (res.fail && res.fail[r.tag]) {
        toast(`下载失败: ${res.fail[r.tag]}`, 'error')
        return
      }
      toast(`规则集 ${r.tag} 已下载`, 'success')
    } catch (e) {
      toast((e as Error).message, 'error')
      return
    } finally {
      downloading.value = ''
    }
  }
  if (revision !== formRevision) return
  if (!form.rule_set.includes(r.tag)) form.rule_set = [...form.rule_set, r.tag]
  setResults.value = setResults.value.filter((x) => x.tag !== r.tag)
}

async function saveRule() {
  const target = editing.value
  if (saving.value || loading.value || loadError.value || target?.stale) return
  saving.value = true
  try {
    const body = routeRuleBody(form)
    if (target) await put(`/api/routes/${target.entry.index}`, { ...body, version: target.entry.version })
    else await post('/api/routes', body)
    toast(target ? '规则已更新，等待节点同步' : '规则已添加，等待节点同步', 'success')
    resetEditor()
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

async function delRule({ rule, index, version }: RuleEntry, sid: string) {
  const detach = canDetach(rule, sid)
  const message = detach
    ? `确定从「${groupTitle(sid)}」移除第 ${index + 1} 条规则？其他节点上的这条规则会保留。`
    : `确定删除第 ${index + 1} 条规则？生效范围：${scopeText(rule)}。`
  if (!(await confirmDialog(message)) || saving.value) return
  saving.value = true
  try {
    if (detach) {
      await put(`/api/routes/${index}`, { ...rule, nodes: rule.nodes?.filter(node => node !== sid), version })
    } else {
      await httpDel(`/api/routes/${index}`, { version })
    }
    if (editing.value?.entry.index === index) resetEditor()
    toast(detach ? '已从当前节点移除，其他节点规则保留' : '已删除，等待节点同步', 'success')
    await load()
  } catch (e) {
    toast((e as Error).message, 'error')
    if (e instanceof ApiError && (e.status === 409 || e.status === 404)) await load()
  } finally {
    saving.value = false
  }
}

onMounted(load)
</script>

<style scoped>
.rule-list {
  margin-bottom: 4px;
}

.scope-note { margin: 0 0 12px; font-size: 12.5px; }
.scope-note a { color: var(--c-primary); }
.rule-group { padding: 8px 12px; margin-bottom: 9px; border: 1px solid var(--c-border); border-radius: var(--r-md); }
.group-head { gap: 8px; }
.group-head h5 { margin: 0; min-width: 0; font-size: 13.5px; overflow-wrap: anywhere; }
.group-empty { margin: 8px 0 2px; font-size: 12px; }
.scope-chip { font-size: 11.5px; margin-left: 5px; overflow-wrap: anywhere; }
.rule-group .rule-row:last-child { border-bottom: 0; padding-bottom: 0; }

.rule-row {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
  padding: 8px 0;
  border-bottom: 1px dashed var(--c-border);
}

.rule-acts {
  gap: 6px;
}

.rule-cond {
  flex: 1;
  min-width: 0;
  white-space: normal;
}

.add-title {
  margin: 18px 0 12px;
  font-size: 13.5px;
  color: var(--c-text-dim);
  border-top: 1px solid var(--c-border);
  padding-top: 16px;
}

.fw {
  grid-column: 1 / -1;
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.lbl {
  font-size: 12.5px;
  color: var(--c-text-dim);
  font-weight: 500;
}

.hint {
  font-style: normal;
  margin-left: 6px;
  opacity: 0.75;
  font-weight: 400;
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
  flex-wrap: wrap;
  padding: 8px 12px;
  cursor: pointer;
  font-size: 12.5px;
  transition: background-color 0.12s var(--ease);
}

.rs-item > .mono {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.rs-item:hover {
  background: var(--c-primary-soft);
}

.field-row {
  display: flex;
  align-items: flex-end;
  padding-bottom: 8px;
}
</style>
