<template>
  <div>
    <Spinner v-if="loading" />
    <Empty v-else-if="!scopedRules.length" text="暂无专属规则" />
    <div v-else class="rule-list">
      <div v-for="{ rule: r, index } in scopedRules" :key="index" class="rule-row">
        <div class="rule-cond">
          <span v-for="s in r.rule_set" :key="'s' + s" class="chip purple">{{ s }}</span>
          <span v-for="u in r.users" :key="'u' + u" class="chip green">{{ u }}</span>
          <span v-for="n in r.nodes" :key="'n' + n" class="chip">⛁ {{ serverName(n) }}</span>
          <span v-for="t in condText(r)" :key="t" class="chip">{{ t }}</span>
          <span v-if="!r.rule_set?.length && !condText(r).length" class="muted">全部流量</span>
        </div>
        <Badge v-if="r.action === 'reject'" color="red">拒绝</Badge>
        <Badge v-else :color="r.outbound === 'direct' ? 'dim' : 'cyan'">{{ r.outbound }}</Badge>
        <Badge v-if="r.dns" color="purple">dns:{{ r.dns }}</Badge>
        <div class="row rule-acts">
          <Button small :disabled="saving" @click="openEdit(index)">编辑</Button>
          <Button small variant="danger" :disabled="saving" @click="delRule(index)">删除</Button>
        </div>
      </div>
    </div>

    <h4 ref="editorHeading" class="add-title">{{ editing ? `编辑第 ${editing.index + 1} 条规则` : '添加规则' }}</h4>
    <p v-if="editing?.stale" class="muted" role="status">列表已变化，当前草稿未保存。请重新打开该规则后编辑。</p>
    <p v-else-if="editing" class="muted">保留原有优先级、用户和节点范围。如需调整范围，请到「分流规则」页编辑。</p>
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
      <Button v-if="editing" :disabled="saving" @click="resetEditor">取消编辑</Button>
      <Button variant="primary" :loading="saving" :disabled="loading || !!downloading || editing?.stale" @click="saveRule">
        {{ editing ? '保存修改' : '添加规则' }}
      </Button>
    </div>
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
const nodeOrder = ref<number[]>()
const nodeTags = ref<string[]>([])
const servers = ref<ServerItem[]>([])
const loading = ref(true)
const saving = ref(false)
const setSearch = ref('')
const setResults = ref<RulesetItem[]>([])
const downloading = ref('')
const editorHeading = ref<HTMLElement>()
const editing = ref<{ index: number; version: string; stale?: boolean }>()
let searchTimer: ReturnType<typeof setTimeout> | undefined
let formRevision = 0

function newScopedRule() {
  return ruleForm({
    users: props.userName ? [props.userName] : [],
    nodes: props.nodeSid ? [props.nodeSid] : [],
  })
}

const form = reactive(newScopedRule())
const reject = computed({
  get: () => form.action === 'reject',
  set: (value: boolean) => { form.action = value ? 'reject' : 'route' },
})

const scopedRules = computed(() =>
  (nodeOrder.value ?? rules.value.map((_, index) => index))
    .map(index => ({ rule: rules.value[index], index }))
    .filter(({ rule }) => {
      if (props.nodeSid) return rule.nodes?.includes(props.nodeSid) && !rule.users?.length
      if (props.userName) return rule.users?.includes(props.userName)
      return false
    }),
)

const outboundOptions = computed(() => [
  { label: 'direct 直连', value: 'direct' },
  ...nodeTags.value.map((t) => ({ label: `节点: ${t}`, value: t })),
])

function serverName(sid: string): string {
  return servers.value.find((s) => s.sid === sid)?.name ?? sid
}

async function load() {
  loading.value = true
  try {
    const [rc, nd, sv] = await Promise.all([
      get<RoutesData>('/api/routes'),
      get<Record<string, NodeInfo>>('/api/nodes'),
      get<ServerItem[]>('/api/servers'),
    ])
    rules.value = rc.rules
    nodeOrder.value = props.nodeSid ? rc.node_orders[props.nodeSid] : undefined
    versions.value = rc.rule_versions
    nodeTags.value = Object.keys(nd).sort()
    servers.value = sv
  } catch (e) {
    toast((e as Error).message, 'error')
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
  setForm(newScopedRule())
}

async function openEdit(index: number) {
  editing.value = { index, version: versions.value[index] }
  setForm(ruleForm(rules.value[index]))
  await nextTick()
  editorHeading.value?.scrollIntoView({ block: 'nearest' })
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
  if (saving.value || target?.stale) return
  saving.value = true
  try {
    const body = routeRuleBody(form)
    if (target) await put(`/api/routes/${target.index}`, { ...body, version: target.version })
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

async function delRule(index: number) {
  if (!(await confirmDialog(`确定删除第 ${index + 1} 条规则？`))) return
  saving.value = true
  try {
    await httpDel(`/api/routes/${index}`, { version: versions.value[index] })
    const target = editing.value
    if (target?.index === index) resetEditor()
    else if (target && target.index > index) target.stale = true
    toast('已删除，等待节点同步', 'success')
    await load()
  } catch (e) {
    toast((e as Error).message, 'error')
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
