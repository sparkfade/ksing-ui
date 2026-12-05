<template>
  <div class="page">
    <div class="page-head">
      <h2>用户</h2>
      <div class="spacer"></div>
      <Button variant="primary" @click="openAdd">添加用户</Button>
    </div>
    <p class="page-sub">点击用户查看各节点实时速率和客户端 IP。速率按实际流量统计，页面每 5 秒刷新。<span v-if="statusStale">刷新失败，暂不显示速率。</span></p>

    <div class="card">
      <div class="toolbar user-filters">
        <Input v-model="query" label="查找用户" placeholder="用户名、邮箱或备注" />
        <Select v-model="statusFilter" label="状态" :options="statusOptions" />
        <span class="muted">{{ filteredUsers.length }} / {{ users.length }} 位用户</span>
      </div>
      <Spinner v-if="loading" />
      <Empty v-else-if="!users.length" text="暂无用户">
        <Button small variant="primary" @click="openAdd">添加第一个用户</Button>
      </Empty>
      <Empty v-else-if="!filteredUsers.length" text="没有符合条件的用户" />
      <div v-else class="table-wrap user-table">
        <table class="tbl">
          <thead>
            <tr>
              <th>用户</th>
              <th>状态</th>
              <th>实时总速率</th>
              <th style="min-width: 170px">计费用量 / 额度</th>
              <th>到期时间</th>
              <th>重置日</th>
              <th>启用</th>
              <th style="width: 330px">操作</th>
            </tr>
          </thead>
          <tbody v-for="u in filteredUsers" :key="u.name">
            <tr class="user-row" @click="toggleDetail(u.name)">
              <td>
                <button type="button" class="user-name" :aria-label="`查看 ${u.name} 的用量与连接`"
                  :aria-expanded="detailName === u.name" :aria-controls="detailName === u.name ? `usage-${u.name}` : undefined"
                  @click.stop="toggleDetail(u.name)">{{ u.name }} <span aria-hidden="true">{{ detailName === u.name ? '▾' : '▸' }}</span></button>
                <div v-if="u.email" class="muted meta-line note-clip" :title="u.email">{{ u.email }}</div>
                <div v-if="u.note" class="faint meta-line note-clip" :title="u.note">{{ u.note }}</div>
              </td>
              <td><Badge :color="statusLabels[u.status].color">{{ statusLabels[u.status].text }}</Badge></td>
              <td class="user-rate mono">
                <div><span class="muted">总上行</span> {{ fmtRate(statusStale ? undefined : u.rate?.up) }}</div>
                <div><span class="muted">总下行</span> {{ fmtRate(statusStale ? undefined : u.rate?.down) }}</div>
                <small v-if="!statusStale && u.rate_partial" class="muted">仅含已采样节点</small>
              </td>
              <td>
                <div class="use">
                  <div class="meter"><i :class="useCls(u)" :style="{ width: usePct(u) + '%' }"></i></div>
                  <span class="mono use-txt" :class="{ 'over-red': trafficOver(u) }">
                    {{ fmtBytes(usedBytes(u)) }} / {{ u.traffic_limit ? fmtBytes(u.traffic_limit) : '不限' }}
                  </span>
                </div>
              </td>
              <td class="mono" :class="{ 'over-red': isExpired(u) }">{{ u.expire_at ? fmtTime(u.expire_at) : '永久' }}</td>
              <td class="muted">{{ u.reset_day ? `每月 ${u.reset_day} 号` : '不重置' }}</td>
              <td @click.stop><Toggle :model-value="u.enable" @update:model-value="toggleEnable(u, $event)" /></td>
              <td @click.stop>
                <div class="row tight">
                  <Button small @click="openLink(u)">订阅</Button>
                  <Button small @click="openEdit(u)">编辑</Button>
                  <Button small @click="openRoute(u)">分流</Button>
                  <Button small title="按天数顺延到期时间" @click="openRenew(u)">续期</Button>
                  <Button small title="当前周期流量清零并恢复使用" @click="resetUsage(u)">流量</Button>
                  <Button small variant="danger" @click="del(u)">删除</Button>
                </div>
              </td>
            </tr>
            <tr v-if="detailName === u.name" class="usage-row">
              <td colspan="8">
                <section :id="`usage-${u.name}`" class="inline-usage" :aria-label="`用量与连接 · ${u.name}`">
                  <h3>用量与连接 · {{ u.name }}</h3>
                  <UserUsagePanel :name="u.name" />
                </section>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 添加用户 -->
    <Drawer v-model:visible="addVisible" title="添加用户">
      <div class="form-grid">
        <Input v-model="addForm.name" label="用户名" hint="字母/数字/_/-, 1-32 位" placeholder="用户名" />
        <Input v-model="addForm.email" label="登录邮箱（选填）" type="email"
          hint="设置面板密码后，也可用此邮箱登录" placeholder="user@example.com" />
        <Input v-model="addForm.password" label="AnyTLS 密码" hint="留空自动生成" placeholder="可留空" />
        <Input v-model="addForm.panel_password" label="面板登录密码" hint="留空则不能登录面板" placeholder="可留空" />
        <Input v-model="addForm.note" label="备注" placeholder="可留空" />
        <Input v-model.number="addForm.traffic_limit_gb" label="流量限制 (GB)" hint="0 = 不限" type="number" placeholder="0" />
        <Input v-model="addForm.expire_local" label="到期时间" hint="留空 = 不过期" type="datetime-local" />
        <Input v-model.number="addForm.reset_day" label="每月重置日" hint="0-31, 0 = 不按月重置" type="number" placeholder="0" />
      </div>
      <template #footer>
        <Button @click="addVisible = false">取消</Button>
        <Button variant="primary" :loading="saving" @click="addUser">创建</Button>
      </template>
    </Drawer>

    <!-- 订阅与节点 -->
    <Drawer v-model:visible="linkVisible" :title="`订阅 · ${current?.name ?? ''}`" width="580px">
      <template v-if="current">
        <h4 class="sec">订阅 Token</h4>
        <div class="row tight"><span class="mono muted">{{ current.token.slice(0, 6) }}…</span><CopyButton :text="current.token" small /></div>
        <h4 class="sec">AnyTLS 密码</h4>
        <div class="row tight">
          <span class="mono">{{ revealed.has(current.name) ? current.password : '••••••••' }}</span>
          <button class="eye" @click="toggleReveal(current.name)">{{ revealed.has(current.name) ? '隐藏' : '显示' }}</button>
          <CopyButton :text="current.password" small />
        </div>

        <h4 class="sec">订阅地址</h4>
        <template v-if="subEntries.length">
          <div v-for="e in subEntries" :key="e.key" class="sub-entry">
            <div class="sub-line">
              <span class="sub-label">{{ e.label }}</span>
              <CodeBox :text="e.url" class="sub-box" />
              <CopyButton :text="e.url" label="复制" />
              <Button small :aria-expanded="subQrKey === e.key"
                :aria-controls="subQrKey === e.key ? `sub-qr-${e.key}` : undefined"
                :aria-label="`${subQrKey === e.key ? '隐藏' : '显示'}二维码 · ${e.label}`"
                @click="subQrKey = subQrKey === e.key ? '' : e.key">
                {{ subQrKey === e.key ? '隐藏二维码' : '显示二维码' }}
              </Button>
            </div>
            <figure v-if="subQrKey === e.key" :id="`sub-qr-${e.key}`" class="sub-qr">
              <QrCode :text="e.url" role="img" :aria-label="`${e.label} 订阅二维码`" />
              <figcaption>{{ e.label }} 订阅二维码</figcaption>
            </figure>
          </div>
          <p class="muted hint">按客户端类型选择订阅地址。</p>
        </template>
        <p v-else class="muted">暂无订阅地址</p>
        <div class="row" style="margin-top: 10px">
          <Button small @click="resetSubToken">重置订阅链接</Button>
          <span class="muted" style="font-size: 12.5px">旧订阅链接立即失效，需重新分发</span>
        </div>

        <h4 class="sec">节点链接</h4>
        <template v-if="currentLinks.length">
          <div v-for="(link, i) in currentLinks" :key="i" class="link-item">
            <p class="link-name">{{ linkName(link, i) }}</p>
            <CodeBox :text="link" />
            <div class="node-copy">
              <CopyButton :text="link" :label="`复制链接 ${i + 1}`" />
            </div>
          </div>
        </template>
        <p v-else class="muted">暂无可用节点链接（用户不可用或未分配节点）。</p>

        <h4 class="sec">可见节点</h4>
        <p class="muted" style="margin: 0 0 10px; font-size: 12.5px">控制该用户的订阅与可用节点；不选 = 全部节点。</p>
        <MultiSelect v-model="serverSel" :options="serverOptions" />
        <div class="row" style="margin-top: 12px; justify-content: flex-end">
          <Button small variant="primary" :loading="savingServers" @click="saveServers">保存可见节点</Button>
        </div>
      </template>
      <template #footer>
        <Button @click="linkVisible = false">关闭</Button>
      </template>
    </Drawer>

    <!-- 用户分流 -->
    <Drawer v-model:visible="routeVisible" :title="`用户分流 · ${routeUser?.name ?? ''}`" width="640px">
      <template v-if="routeUser">
        <h4 class="sec">专属规则</h4>
        <RuleScopePanel v-if="routeVisible" :key="routeUser.name" :user-name="routeUser.name" />

        <h4 class="sec">专属默认出口</h4>
        <div class="row">
          <span class="muted">当前:</span>
          <Badge v-if="userFinal" :color="userFinal === 'reject' ? 'red' : userFinal === 'direct' ? 'dim' : 'cyan'">{{ userFinal }}</Badge>
          <Badge v-else color="dim">跟随全局</Badge>
        </div>
        <div class="toolbar" style="margin-top: 10px">
          <Select v-model="ufOutbound" :options="outboundOptions" class="field" />
          <Button small variant="primary" :loading="ufSaving" @click="saveFinal">保存</Button>
          <Button v-if="userFinal" small variant="danger" :loading="ufSaving" @click="delFinal">删除</Button>
        </div>
      </template>
      <template #footer>
        <Button @click="routeVisible = false">关闭</Button>
      </template>
    </Drawer>

    <!-- 编辑用户 -->
    <Drawer v-model:visible="editVisible" :title="`编辑用户: ${current?.name ?? ''}`">
      <template v-if="current">
        <div class="form-grid">
          <Input v-model="editForm.email" label="登录邮箱" type="email"
            hint="留空解绑，用户名不变" placeholder="user@example.com" />
          <Input v-model="editForm.note" label="备注" placeholder="备注信息" />
          <Input v-model.number="editForm.traffic_limit_gb" label="流量限制 (GB)" hint="0 = 不限" type="number" placeholder="0" />
          <Input v-model="editForm.expire_local" label="到期时间" hint="留空 = 不过期" type="datetime-local" />
          <Input v-model.number="editForm.reset_day" label="每月重置日" hint="0-31, 0 = 不按月重置" type="number" placeholder="0" />

          <div class="field-wide">
            <Toggle v-model="editForm.resetPassword" label="重置 AnyTLS 密码" />
            <Input
              v-if="editForm.resetPassword"
              v-model="editForm.password"
              hint="留空则自动生成新密码"
              placeholder="新 AnyTLS 密码"
              style="margin-top: 8px"
            />
          </div>

          <Select v-model="editForm.panelMode" label="面板登录密码" :options="panelModeOptions" />
          <Input
            v-if="editForm.panelMode === 'set'"
            v-model="editForm.panel_password"
            label="新面板密码"
            placeholder="至少 6 位"
          />
        </div>
      </template>
      <template #footer>
        <Button @click="editVisible = false">取消</Button>
        <Button variant="primary" :loading="saving" @click="saveEdit">保存</Button>
      </template>
    </Drawer>

    <!-- 续期 -->
    <Modal v-model:visible="renewVisible" :title="`续期 · ${current?.name ?? ''}`">
      <Input v-model.number="renewDays" label="顺延天数" hint="从当前到期时间（已过期则从现在）顺延" type="number" placeholder="30" />
      <p class="muted" style="margin: 10px 0 0; font-size: 12.5px">保存后由节点自动拉取生效。</p>
      <template #footer>
        <Button @click="renewVisible = false">取消</Button>
        <Button variant="primary" :loading="renewing" @click="doRenew">续期</Button>
      </template>
    </Modal>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import Badge from '@/component/ui/Badge.vue'
import Button from '@/component/ui/Button.vue'
import Drawer from '@/component/ui/Drawer.vue'
import Empty from '@/component/ui/Empty.vue'
import Input from '@/component/ui/Input.vue'
import Modal from '@/component/ui/Modal.vue'
import MultiSelect from '@/component/ui/MultiSelect.vue'
import Select from '@/component/ui/Select.vue'
import Spinner from '@/component/ui/Spinner.vue'
import Toggle from '@/component/ui/Toggle.vue'
import CodeBox from '@/component/widget/CodeBox.vue'
import CopyButton from '@/component/widget/CopyButton.vue'
import QrCode from '@/component/widget/QrCode.vue'
import RuleScopePanel from '@/component/widget/RuleScopePanel.vue'
import UserUsagePanel from '@/component/widget/UserUsagePanel.vue'
import { del as httpDel, get, post, put } from '@/util/request'
import { confirmDialog } from '@/util/confirm'
import { fmtBytes, fmtRate, fmtTime } from '@/util/format'
import { toast } from '@/util/toast'
import { subscriptionEntries } from '@/util/subscriptions'
import { statusLabels } from '@/util/userStatus'
import type { ListedUser, NodeInfo, RoutesData, ServerItem, UserInfo, UserLiveStatus } from '@/types'

const users = ref<ListedUser[]>([])
const query = ref('')
const statusFilter = ref('')
const statusOptions = [{ value: '', label: '全部状态' },
  ...Object.entries(statusLabels).map(([value, s]) => ({ value, label: s.text }))]
const filteredUsers = computed(() => {
  const q = query.value.trim().toLowerCase()
  return users.value.filter(u => (!statusFilter.value || u.status === statusFilter.value)
    && [u.name, u.email, u.note].some(v => (v || '').toLowerCase().includes(q)))
})
const detailName = ref('')
function toggleDetail(name: string) {
  detailName.value = detailName.value === name ? '' : name
}
const statusStale = ref(false)
const loading = ref(true)
const saving = ref(false)
const revealed = ref(new Set<string>())
const servers = ref<ServerItem[]>([])
const nodeTags = ref<string[]>([])

const addVisible = ref(false)
const addForm = reactive({
  name: '',
  email: '',
  password: '',
  panel_password: '',
  note: '',
  traffic_limit_gb: 0,
  expire_local: '',
  reset_day: 0,
})

const linkVisible = ref(false)
const subQrKey = ref('')
const editVisible = ref(false)
const current = ref<UserInfo>()
const serverSel = ref<string[]>([])
const savingServers = ref(false)

const routeVisible = ref(false)
const routeUser = ref<UserInfo>()
const userFinal = ref('')
const ufOutbound = ref('direct')
const ufSaving = ref(false)

const renewVisible = ref(false)
const renewing = ref(false)
const renewDays = ref(30)

const serverOptions = computed(() => servers.value.map((s) => ({ label: s.name, value: s.sid })))

const outboundOptions = computed(() => [
  { label: 'direct 直连', value: 'direct' },
  { label: 'reject 拒绝', value: 'reject' },
  ...nodeTags.value.map((t) => ({ label: `节点: ${t}`, value: t })),
])

const subEntries = computed(() => subscriptionEntries(current.value))

const currentLinks = computed(() => {
  const u = current.value
  if (!u) return [] as string[]
  if (u.links?.length) return u.links
  return u.link ? [u.link] : []
})

function linkName(link: string, i: number): string {
  const h = link.split('#')[1]
  if (!h) return `链接 ${i + 1}`
  try {
    return decodeURIComponent(h)
  } catch {
    return h
  }
}

const panelModeOptions = [
  { label: '保持不变', value: 'keep' },
  { label: '设置新密码', value: 'set' },
  { label: '清除登录权限', value: 'clear' },
]
const editForm = reactive({
  email: '',
  note: '',
  traffic_limit_gb: 0,
  expire_local: '',
  reset_day: 0,
  resetPassword: false,
  password: '',
  panelMode: 'keep',
  panel_password: '',
})

function usedBytes(u: UserInfo): number {
  return (u.traffic?.up || 0) + (u.traffic?.down || 0)
}

function isExpired(u: UserInfo): boolean {
  return !!u.expire_at && u.expire_at * 1000 < Date.now()
}

function trafficOver(u: UserInfo): boolean {
  const lim = u.traffic_limit || 0
  return lim > 0 && usedBytes(u) >= lim
}

function usePct(u: UserInfo): number {
  const lim = u.traffic_limit || 0
  if (!lim) return 0
  return Math.min(100, Math.round((usedBytes(u) / lim) * 100))
}

function useCls(u: UserInfo): string {
  if (trafficOver(u)) return 'r'
  const p = usePct(u)
  if (p > 85) return 'r'
  if (p >= 60) return 'y'
  return ''
}

function tsToLocalInput(ts: number): string {
  const d = new Date(ts * 1000)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`
}

const BYTES_PER_GIB = 1073741824

function quotaFields(gb: number | string, local: string, day: number | string) {
  return {
    traffic_limit: Math.round((Number(gb) || 0) * BYTES_PER_GIB),
    expire_at: local ? Math.floor(new Date(local).getTime() / 1000) : 0,
    reset_day: Math.min(31, Math.max(0, Math.round(Number(day) || 0))),
  }
}

async function load(silent = false) {
  if (!silent) loading.value = true
  try {
    const [us, sv, nd] = await Promise.all([
      get<ListedUser[]>('/api/users'),
      get<ServerItem[]>('/api/servers'),
      get<Record<string, NodeInfo>>('/api/nodes'),
    ])
    users.value = us
    statusStale.value = false
    servers.value = sv
    nodeTags.value = Object.keys(nd).sort()
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    if (!silent) loading.value = false
  }
}

function rebindCurrent() {
  const name = current.value?.name
  if (!name) return
  current.value = users.value.find((x) => x.name === name) ?? current.value
}

function toggleReveal(name: string) {
  const s = new Set(revealed.value)
  if (s.has(name)) s.delete(name)
  else s.add(name)
  revealed.value = s
}

async function toggleEnable(u: UserInfo, enable: boolean) {
  try {
    await put(`/api/users/${encodeURIComponent(u.name)}`, { enable })
    u.enable = enable
    toast(enable ? `已启用 ${u.name}` : `已禁用 ${u.name}`, 'success')
    await load(true)
    rebindCurrent()
  } catch (e) {
    toast((e as Error).message, 'error')
  }
}

function openAdd() {
  Object.assign(addForm, { name: '', email: '', password: '', panel_password: '', note: '', traffic_limit_gb: 0, expire_local: '', reset_day: 0 })
  addVisible.value = true
}

async function addUser() {
  if (!addForm.name.trim()) {
    toast('请输入用户名', 'error')
    return
  }
  saving.value = true
  try {
    const body: Record<string, unknown> = { name: addForm.name.trim() }
    if (addForm.email.trim()) body.email = addForm.email.trim()
    if (addForm.password) body.password = addForm.password
    if (addForm.panel_password) body.panel_password = addForm.panel_password
    if (addForm.note) body.note = addForm.note
    Object.assign(body, quotaFields(addForm.traffic_limit_gb, addForm.expire_local, addForm.reset_day))
    const r = await post<{ ok: boolean; password: string }>('/api/users', body)
    toast(`用户已创建，AnyTLS 密码: ${r.password}`, 'success')
    addVisible.value = false
    await load(true)
    const created = users.value.find((x) => x.name === addForm.name.trim())
    if (created) openLink(created)
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    saving.value = false
  }
}

function openLink(u: UserInfo) {
  current.value = u
  subQrKey.value = ''
  serverSel.value = [...(u.assigned_servers || u.servers || [])]
  linkVisible.value = true
}

async function saveServers() {
  const u = current.value
  if (!u) return
  savingServers.value = true
  try {
    await put(`/api/users/${encodeURIComponent(u.name)}/servers`, { servers: serverSel.value })
    toast('可见节点已保存，等待节点同步', 'success')
    await load(true)
    rebindCurrent()
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    savingServers.value = false
  }
}

async function openRoute(u: UserInfo) {
  routeUser.value = u
  routeVisible.value = true
  ufOutbound.value = 'direct'
  userFinal.value = ''
  try {
    const rc = await get<RoutesData>('/api/routes')
    const f = rc.user_final?.[u.name]
    if (f) {
      userFinal.value = f
      ufOutbound.value = f
    }
  } catch (e) {
    toast((e as Error).message, 'error')
  }
}

async function saveFinal() {
  const u = routeUser.value
  if (!u) return
  ufSaving.value = true
  try {
    await post('/api/routes/final', { user: u.name, outbound: ufOutbound.value })
    userFinal.value = ufOutbound.value
    toast('专属出口已保存，等待节点同步', 'success')
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    ufSaving.value = false
  }
}

async function delFinal() {
  const u = routeUser.value
  if (!u) return
  if (!(await confirmDialog(`删除用户「${u.name}」的专属默认出口？将恢复跟随全局默认。`))) return
  ufSaving.value = true
  try {
    await httpDel('/api/routes/final', { user: u.name })
    userFinal.value = ''
    ufOutbound.value = 'direct'
    toast('已删除，等待节点同步', 'success')
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    ufSaving.value = false
  }
}

function openEdit(u: UserInfo) {
  current.value = u
  Object.assign(editForm, {
    email: u.email || '',
    note: u.note,
    traffic_limit_gb: (u.traffic_limit || 0) / BYTES_PER_GIB,
    expire_local: u.expire_at ? tsToLocalInput(u.expire_at) : '',
    reset_day: u.reset_day || 0,
    resetPassword: false,
    password: '',
    panelMode: 'keep',
    panel_password: '',
  })
  editVisible.value = true
}

function genPassword(): string {
  const chars = 'abcdefghjkmnpqrstuvwxyzABCDEFGHJKMNPQRSTUVWXYZ23456789'
  const buf = new Uint8Array(16)
  crypto.getRandomValues(buf)
  return Array.from(buf, (b) => chars[b % chars.length]).join('')
}

async function saveEdit() {
  const u = current.value
  if (!u) return
  const body: Record<string, unknown> = { note: editForm.note }
  if (editForm.email.trim() !== (u.email || '')) body.email = editForm.email.trim()
  const quota = quotaFields(editForm.traffic_limit_gb, editForm.expire_local, editForm.reset_day)
  if (quota.traffic_limit !== (u.traffic_limit || 0)) body.traffic_limit = quota.traffic_limit
  if (editForm.expire_local !== (u.expire_at ? tsToLocalInput(u.expire_at) : '')) body.expire_at = quota.expire_at
  if (quota.reset_day !== (u.reset_day || 0)) body.reset_day = quota.reset_day
  if (editForm.resetPassword) body.password = editForm.password || genPassword()
  if (editForm.panelMode === 'set') {
    if (!editForm.panel_password) {
      toast('请输入新面板密码', 'error')
      return
    }
    body.panel_password = editForm.panel_password
  } else if (editForm.panelMode === 'clear') {
    body.panel_password = ''
  }

  saving.value = true
  try {
    await put(`/api/users/${encodeURIComponent(u.name)}`, body)
    toast('已保存', 'success')
    editVisible.value = false
    load(true)
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    saving.value = false
  }
}

async function resetSub(u: UserInfo) {
  if (!(await confirmDialog(`重置用户「${u.name}」的订阅地址？\n旧订阅地址立即失效，需重新分发。`))) return
  try {
    await put(`/api/users/${encodeURIComponent(u.name)}`, { refresh_token: true })
    toast('订阅已重置，等待节点同步', 'success')
    await load(true)
    rebindCurrent()
  } catch (e) {
    toast((e as Error).message, 'error')
  }
}

async function resetSubToken() {
  if (current.value) await resetSub(current.value)
}

async function resetUsage(u: UserInfo) {
  if (!(await confirmDialog(`重置用户「${u.name}」的当前周期流量？\n流量清零并恢复使用。`))) return
  try {
    await post(`/api/users/${encodeURIComponent(u.name)}/reset_usage`)
    toast('流量已重置，等待节点同步', 'success')
    load(true)
    rebindCurrent()
  } catch (e) {
    toast((e as Error).message, 'error')
  }
}

function openRenew(u: UserInfo) {
  current.value = u
  renewDays.value = 30
  renewVisible.value = true
}

async function doRenew() {
  const u = current.value
  if (!u) return
  const days = Math.round(Number(renewDays.value))
  if (!Number.isInteger(days) || days < 1) {
    toast('请输入有效的顺延天数', 'error')
    return
  }
  renewing.value = true
  try {
    await put(`/api/users/${encodeURIComponent(u.name)}`, { renew_days: days })
    toast(`已为 ${u.name} 续期 ${days} 天，等待节点同步`, 'success')
    renewVisible.value = false
    load(true)
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    renewing.value = false
  }
}

async function del(u: UserInfo) {
  if (!(await confirmDialog(`确定删除用户「${u.name}」？`))) return
  try {
    await httpDel(`/api/users/${encodeURIComponent(u.name)}`)
    toast('已删除', 'success')
    load(true)
  } catch (e) {
    toast((e as Error).message, 'error')
  }
}

let statusTimer: ReturnType<typeof setInterval>
let checking = false
async function refreshStatus() {
  if (document.hidden || checking || loading.value) return
  checking = true
  const rows = users.value
  try {
    const states = await get<Record<string, UserLiveStatus>>('/api/users/status')
    if (rows !== users.value) return  // 完整列表已经刷新，丢弃更早的快照
    for (const u of rows) {
      if (Object.hasOwn(states, u.name)) Object.assign(u, states[u.name])
    }
    statusStale.value = false
  } catch {
    statusStale.value = true
  } finally {
    checking = false
  }
}
onMounted(() => {
  void load()
  statusTimer = setInterval(refreshStatus, 5_000)
  document.addEventListener('visibilitychange', refreshStatus)
})
onUnmounted(() => {
  clearInterval(statusTimer)
  document.removeEventListener('visibilitychange', refreshStatus)
})
</script>

<style scoped>
.user-filters { align-items: end; flex-wrap: wrap; margin-bottom: 16px; }
.user-filters > span { padding-bottom: 8px; font-size: 12px; }
.user-row { cursor: pointer; }
.user-rate { font-size: 12px; line-height: 1.55; white-space: nowrap; }
.user-rate span { margin-right: 4px; }
.user-table { container-type: inline-size; }
.user-table > table > tbody + tbody { border-top: 1px solid var(--c-border); }
.usage-row > td { white-space: normal; background: var(--c-inset); }
.inline-usage { max-width: min(100%, calc(100cqi - 24px)); position: sticky; left: 0; }
.inline-usage h3 { margin: 4px 0 12px; font-size: 16px; }
.user-name { font: inherit; font-weight: 650; color: var(--c-primary); border: 0; background: transparent; padding: 4px 0; cursor: pointer; }
.user-name:hover { text-decoration: underline; }
.use {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.use .meter {
  width: 100%;
}

.use-txt {
  font-size: 11.5px;
}

.note-clip {
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.over-red {
  color: var(--c-red);
  font-weight: 600;
}

.eye {
  background: none;
  border: none;
  color: var(--c-text-dim);
  cursor: pointer;
  font-size: 12px;
  padding: 2px 4px;
}

.eye:hover {
  color: var(--c-primary);
}

.sec {
  margin: 0 0 10px;
  font-size: 13.5px;
  color: var(--c-text-dim);
}

.sec:not(:first-child) {
  margin-top: 22px;
}

.node-copy {
  margin-top: 8px;
}

.link-item + .link-item {
  margin-top: 16px;
  padding-top: 14px;
  border-top: 1px dashed var(--c-border);
}

.link-name {
  margin: 0 0 8px;
  font-size: 12.5px;
  color: var(--c-text-dim);
}

.sub-line {
  display: flex;
  align-items: center;
  gap: 10px;
}

.sub-entry + .sub-entry {
  margin-top: 8px;
}

.sub-label {
  width: 92px;
  flex-shrink: 0;
  font-size: 12.5px;
  color: var(--c-text-dim);
}

.sub-box {
  flex: 1;
  min-width: 0;
}

.sub-qr {
  margin: 12px 0 4px;
  text-align: center;
  color: var(--c-text-dim);
  font-size: 12.5px;
}

.sub-qr figcaption {
  margin-top: 4px;
}

.hint {
  margin: 12px 0 0;
  font-size: 12.5px;
}

.field-wide {
  grid-column: 1 / -1;
}

@media (max-width: 767px) {
  .sub-line {
    flex-wrap: wrap;
  }

  .sub-box {
    flex-basis: 100%;
    order: 3;
  }
}
</style>
