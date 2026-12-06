<template>
  <div class="page">
    <div class="page-head">
      <h2>Telegram 通知</h2>
    </div>
    <p class="page-sub">由中控向同一个 Telegram 聊天发送流量日报和节点告警，可分别启用。</p>

    <Spinner v-if="loading" />
    <Button v-else-if="!settings" small @click="load">重试加载</Button>
    <template v-else>
      <form class="card" @submit.prevent="save">
        <h3 class="card-title">Bot 与通知配置</h3>
        <div class="form-grid">
          <div class="toggle-row"><Toggle v-model="form.enabled" :disabled="busy" label="启用每日播报" /></div>
          <div class="toggle-row"><Toggle v-model="form.alerts_enabled" :disabled="busy" label="启用节点告警" /></div>
          <Input v-model="botToken" type="password" label="Bot Token" :disabled="busy"
            :placeholder="settings.bot_token_set ? '已配置 · 留空保留' : '从 @BotFather 获取'" />
          <Input v-model="form.admin_id" label="Telegram 管理员 ID" :disabled="busy"
            hint="用于验证私密群和频道" placeholder="正数用户 ID，例如 123456789" />
          <Input v-model="form.chat_id" label="接收 Chat ID" :disabled="busy"
            hint="支持数字 ID、@用户名或 t.me/c/… 帖子链接，不填邀请链接" placeholder="-1001234567890 或 @channel" />
          <Input v-model="form.timezone" label="节点告警时区" :disabled="busy"
            hint="仅用于显示告警时间" placeholder="Asia/Shanghai" />
          <Input v-model="form.send_time" label="日报发送时间（北京时间）" type="time" :disabled="busy"
            hint="发送昨天 00:00 至今天 00:00 的流量" />
          <Input v-model.number="form.user_rank_limit" label="用户榜展示人数" type="number"
            :min="1" :max="settings.max_rank_limit" :step="1" :disabled="busy" />
          <Input v-model.number="form.node_rank_limit" label="节点榜展示节点数" type="number"
            :min="1" :max="settings.max_rank_limit" :step="1" :disabled="busy" />
        </div>
        <p class="muted note">
          群组需添加 Bot 并允许它发言；频道需将 Bot 设为管理员并授予发帖权限。Telegram 管理员不会因此获得面板权限。
        </p>
        <div class="row setup-actions">
          <Button small :disabled="busy || !hasToken" @click="startPair('admin')">识别管理员 ID</Button>
          <Button small :disabled="busy || !hasToken || !form.admin_id.trim()" @click="startPair('group')">识别私密群 ID</Button>
          <Button small :disabled="busy || !hasToken || !form.admin_id.trim()" @click="startPair('channel')">识别私密频道 ID</Button>
        </div>
        <div v-if="pairing" class="pairing">
          <p class="muted note" v-if="pairing.scope === 'admin'">
            打开 <a :href="`https://t.me/${pairing.bot_username}`" target="_blank" rel="noopener noreferrer">@{{ pairing.bot_username }}</a>
            的私聊，先发送 <code>/start</code>，再发送下方指令，然后回面板读取结果。
          </p>
          <p class="muted note" v-else-if="pairing.scope === 'group'">
            先将 @{{ pairing.bot_username }} 加入私密群，再由上方指定的管理员以本人身份（非匿名管理员）在群中发送下方指令，然后回面板读取结果。
          </p>
          <p class="muted note" v-else>
            先把 @{{ pairing.bot_username }} 设为频道管理员并授予发帖权限。用上方指定的频道管理员账号，把下方指令作为新帖子发到频道本身（不是讨论群），再回面板读取结果。
          </p>
          <div class="row setup-actions">
            <code class="pair-command">{{ pairing.command }}</code>
            <Button small :disabled="busy" @click="copyCommand">复制指令</Button>
            <Button small :loading="pairingBusy" :disabled="busy" @click="finishPair">读取验证结果</Button>
          </div>
          <p class="muted note">指令 10 分钟有效。Bot 不会回复；读取成功后还需保存配置。</p>
        </div>
        <div v-if="feedback" class="row setup-actions" role="status">
          <span>{{ feedback }}</span>
          <Button v-if="suggestedChat" small :disabled="busy" @click="useSuggestedChat">填入新 Chat ID</Button>
        </div>
        <div class="row actions">
          <Button v-if="settings.bot_token_set" small variant="danger" :disabled="busy" @click="clearToken">清除 Token</Button>
          <Button :loading="testing === 'admin'" :disabled="busy || !hasToken || !form.admin_id.trim()"
            @click="test('admin')">测试管理员私聊</Button>
          <Button :loading="testing === 'chat'" :disabled="busy || !hasToken || !form.chat_id.trim()"
            @click="test('chat')">测试接收聊天</Button>
          <Button type="submit" variant="primary" :loading="saving" :disabled="busy">保存配置</Button>
        </div>
      </form>

      <div class="card">
        <div class="row status-head">
          <h3 class="card-title">发送状态</h3>
          <Button small :loading="refreshing" :disabled="busy" @click="refreshStatus">刷新状态</Button>
        </div>
        <section class="status-section" v-for="item in statuses" :key="item.title">
          <h4 class="row status-line">{{ item.title }} <Badge :color="item.enabled ? 'green' : 'dim'">{{ item.enabled ? '已启用' : '已停用' }}</Badge></h4>
          <p v-if="item.unavailable" class="muted note">无法读取发送记录。</p>
          <template v-else-if="item.attempt">
            <div class="row status-line" role="status">
              <Badge :color="item.attempt.status === 'sent' ? 'green' : 'yellow'">{{ labels[item.attempt.status] }}</Badge>
              <span>{{ item.summary }}</span>
              <span class="muted">{{ new Date(item.attempt.at * 1000).toLocaleString() }}</span>
            </div>
            <p v-if="item.attempt.error" class="muted note">{{ item.attempt.error }}</p>
          </template>
          <p v-else class="muted note">还没有发送记录，测试消息不会计入。</p>
          <p class="muted note">{{ item.hint }}</p>
        </section>
      </div>
    </template>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import Badge from '@/component/ui/Badge.vue'
import Button from '@/component/ui/Button.vue'
import Input from '@/component/ui/Input.vue'
import Spinner from '@/component/ui/Spinner.vue'
import Toggle from '@/component/ui/Toggle.vue'
import { copyText } from '@/util/clipboard'
import { confirmDialog } from '@/util/confirm'
import { ApiError, get, post, put } from '@/util/request'
import { toast } from '@/util/toast'

const endpoint = '/api/telegram'
const labels = {
  sent: '已发送',
  retry: '未发送 · 等待重试',
  unknown: '送达未确认 · 不自动重发',
  sending: '发送中或送达未确认',
  discarded: '待发告警已取消或过期',
}
interface Attempt {
  at: number
  status: keyof typeof labels
  error?: string
}
interface Form {
  enabled: boolean
  alerts_enabled: boolean
  admin_id: string
  chat_id: string
  timezone: string
  send_time: string
  user_rank_limit: number
  node_rank_limit: number
}
interface Settings extends Form {
  bot_token_set: boolean
  max_rank_limit: number
  last_attempt?: (Attempt & { report_date?: string }) | null
  last_alert_attempt?: (Attempt & { count: number }) | null
  status_unavailable?: boolean
  alert_status_unavailable?: boolean
}

type Target = 'admin' | 'chat'
type PairScope = 'admin' | 'group' | 'channel'
interface Failure { ok: false; error?: string; step?: string; migrate_to_chat_id?: string }
interface Pairing {
  ok: true
  ticket: string
  command: string
  scope: PairScope
  bot_username: string
}
const form = reactive<Form>({
  enabled: false, alerts_enabled: false, admin_id: '', chat_id: '', timezone: '', send_time: '',
  user_rank_limit: 8, node_rank_limit: 8,
})
const settings = ref<Settings>()
const botToken = ref('')
const loading = ref(true)
const saving = ref(false)
const testing = ref<Target | null>(null)
const pairing = ref<Pairing>()
const pairingBusy = ref(false)
const feedback = ref('')
const suggestedChat = ref('')
const refreshing = ref(false)
const busy = computed(() => saving.value || !!testing.value || pairingBusy.value || refreshing.value)
const hasToken = computed(() => settings.value?.bot_token_set || !!botToken.value.trim())
const statuses = computed(() => {
  const s = settings.value
  return [
    { title: '流量日报', enabled: s?.enabled, unavailable: s?.status_unavailable, attempt: s?.last_attempt,
      summary: s?.last_attempt?.report_date ? `${s.last_attempt.report_date} 日报` : '旧版日报',
      hint: '顶部显示昨天的实际总量和上下行。用户榜按计费量排序并显示实际用量；节点榜按实际流量排序，同节点 IPv4/IPv6 合计。用户名仅显示首字母（非字母用 *）。' },
    { title: '节点告警', enabled: s?.alerts_enabled, unavailable: s?.alert_status_unavailable, attempt: s?.last_alert_attempt,
      summary: s?.last_alert_attempt ? `${s.last_alert_attempt.count} 条状态变化` : '',
      hint: '节点连续 2 分钟无心跳判定离线，恢复心跳后播报上线。核心状态需持续上报至少 30 秒才确认变化。首次观测及主动停用不播报。' },
  ]
})

function apply(data: Settings) {
  settings.value = data
  const { enabled, alerts_enabled, admin_id, chat_id, timezone, send_time, user_rank_limit, node_rank_limit } = data
  Object.assign(form, { enabled, alerts_enabled, admin_id, chat_id, timezone, send_time, user_rank_limit, node_rank_limit })
  botToken.value = ''
  pairing.value = undefined
  feedback.value = ''
  suggestedChat.value = ''
}

async function load() {
  loading.value = true
  try {
    apply(await get<Settings>(endpoint))
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    loading.value = false
  }
}

async function refreshStatus() {
  refreshing.value = true
  try {
    settings.value = await get<Settings>(endpoint)
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    refreshing.value = false
  }
}

async function save() {
  if (busy.value) return
  saving.value = true
  try {
    apply(await put<Settings>(endpoint, {
      ...form, bot_token: botToken.value.trim() || undefined,
      user_rank_limit: Number(form.user_rank_limit), node_rank_limit: Number(form.node_rank_limit),
    }))
    toast('Telegram 配置已保存', 'success')
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    saving.value = false
  }
}

async function clearToken() {
  if (!(await confirmDialog('清除 Bot Token 并停用流量日报和节点告警？'))) return
  saving.value = true
  try {
    const result = await put<Settings>(endpoint, { enabled: false, alerts_enabled: false, bot_token: '' })
    settings.value = result
    form.enabled = false
    form.alerts_enabled = false
    botToken.value = ''
    pairing.value = undefined
    feedback.value = ''
    suggestedChat.value = ''
    toast('已清除 Bot Token 并停用通知', 'success')
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    saving.value = false
  }
}

function credential() {
  return { bot_token: botToken.value.trim() || undefined, admin_id: form.admin_id.trim() }
}

function showFailure(result: Failure) {
  const step = result.step === 'getMe' ? '验证 Bot' : result.step === 'getUpdates' ? '读取验证消息'
    : result.step === 'getChatMember' ? '核验频道管理员' : result.step === 'sendMessage' ? '发送消息' : ''
  feedback.value = `${step ? step + '失败：' : ''}${result.error || '未收到 Telegram 操作结果'}`
}

function showRequestError(e: unknown) {
  feedback.value = e instanceof ApiError && [502, 504].includes(e.status)
    ? `面板网关返回 HTTP ${e.status}，未收到中控的 Telegram 诊断结果。请检查中控服务和反代日志。`
    : (e as Error).message
}

async function startPair(scope: PairScope) {
  pairingBusy.value = true
  pairing.value = undefined
  feedback.value = ''
  suggestedChat.value = ''
  try {
    const result = await post<Pairing | Failure>(`${endpoint}/pair`, { ...credential(), scope })
    if (result.ok) pairing.value = result
    else showFailure(result)
  } catch (e) {
    showRequestError(e)
  } finally {
    pairingBusy.value = false
  }
}

async function finishPair() {
  if (!pairing.value) return
  pairingBusy.value = true
  feedback.value = ''
  try {
    const result = await post<{ ok: true; admin_id?: string; chat_id?: string } | Failure>(`${endpoint}/pair`,
      { ...credential(), ticket: pairing.value.ticket })
    if (!result.ok) {
      showFailure(result)
      return
    }
    if (result.admin_id) form.admin_id = result.admin_id
    if (result.chat_id) form.chat_id = result.chat_id
    const destination = pairing.value.scope === 'channel' ? '私密频道' : '私密群'
    feedback.value = result.chat_id ? `已识别${destination}。可先测试接收聊天，再保存。`
      : '已识别管理员。现在可测试私聊或识别私密群、频道。'
    pairing.value = undefined
  } catch (e) {
    showRequestError(e)
  } finally {
    pairingBusy.value = false
  }
}

async function copyCommand() {
  if (!pairing.value) return
  try {
    await copyText(pairing.value.command)
    toast('已复制验证指令', 'success')
  } catch {
    toast('复制失败，请选中指令手动复制', 'error')
  }
}

function useSuggestedChat() {
  form.chat_id = suggestedChat.value
  suggestedChat.value = ''
  feedback.value = '已填入新的 Chat ID，请重新测试后保存。'
}

async function test(target: Target) {
  testing.value = target
  feedback.value = ''
  suggestedChat.value = ''
  try {
    const result = await post<{ ok: true; bot_username: string } | Failure>(`${endpoint}/test`,
      { ...credential(), target, chat_id: form.chat_id.trim() })
    if (!result.ok) {
      showFailure(result)
      if (target === 'chat') suggestedChat.value = result.migrate_to_chat_id || ''
      return
    }
    feedback.value = `@${result.bot_username} 已向${target === 'admin' ? '管理员私聊' : '接收聊天'}发送测试消息。`
  } catch (e) {
    showRequestError(e)
  } finally {
    testing.value = null
  }
}

onMounted(load)
</script>

<style scoped>
.toggle-row { align-self: end; padding-bottom: 9px; }
.note { font-size: 12.5px; margin: 12px 0 0; }
.actions { justify-content: flex-end; flex-wrap: wrap; margin-top: 16px; }
.setup-actions { flex-wrap: wrap; margin-top: 12px; font-size: 13px; }
.pairing { border-left: 2px solid var(--c-border-strong); margin-top: 14px; padding-left: 12px; }
.pair-command { overflow-wrap: anywhere; }
.status-head { justify-content: space-between; flex-wrap: wrap; }
.status-head .card-title { margin: 0; }
.status-section { margin-top: 16px; }
.status-section + .status-section { border-top: 1px solid var(--c-border); padding-top: 12px; }
.status-line { margin: 4px 0; flex-wrap: wrap; }
</style>
