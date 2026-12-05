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
          <Input v-model="form.chat_id" label="Chat ID" :disabled="busy"
            hint="群组、频道或私聊" placeholder="-1001234567890 或 @channel" />
          <Input v-model="form.timezone" label="时区" :disabled="busy"
            hint="用于日报统计、发送时间及告警时间" placeholder="Asia/Shanghai" />
          <Input v-model="form.send_time" label="每日发送时间" type="time" :disabled="busy" />
        </div>
        <p class="muted note">
          频道需给 Bot 发帖权限；群组需允许 Bot 发言；私聊需先给 Bot 发送 <code>/start</code>。
          可先发送一条不含用户数据的测试消息，再保存启用。
        </p>
        <div class="row actions">
          <Button v-if="settings.bot_token_set" small variant="danger" :disabled="busy" @click="clearToken">清除 Token</Button>
          <Button :loading="testing" :disabled="busy || !form.chat_id.trim() || (!settings.bot_token_set && !botToken.trim())"
            @click="test">发送测试消息</Button>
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
import { confirmDialog } from '@/util/confirm'
import { get, post, put } from '@/util/request'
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
  chat_id: string
  timezone: string
  send_time: string
}
interface Settings extends Form {
  bot_token_set: boolean
  last_attempt?: (Attempt & { date: string }) | null
  last_alert_attempt?: (Attempt & { count: number }) | null
  status_unavailable?: boolean
  alert_status_unavailable?: boolean
}

const form = reactive<Form>({ enabled: false, alerts_enabled: false, chat_id: '', timezone: '', send_time: '' })
const settings = ref<Settings>()
const botToken = ref('')
const loading = ref(true)
const saving = ref(false)
const testing = ref(false)
const refreshing = ref(false)
const busy = computed(() => saving.value || testing.value || refreshing.value)
const statuses = computed(() => {
  const s = settings.value
  return [
    { title: '流量日报', enabled: s?.enabled, unavailable: s?.status_unavailable, attempt: s?.last_attempt,
      summary: s?.last_attempt ? `${s.last_attempt.date} 日报` : '',
      hint: '按前一天含节点倍率的计费流量取前 8 名，不显示原始流量。用户名仅显示首字母（非字母开头用 *）。只统计启用后新入账的流量，延迟上报计入到账日。' },
    { title: '节点告警', enabled: s?.alerts_enabled, unavailable: s?.alert_status_unavailable, attempt: s?.last_alert_attempt,
      summary: s?.last_alert_attempt ? `${s.last_alert_attempt.count} 条状态变化` : '',
      hint: '节点连续 2 分钟无心跳判定离线，恢复心跳后播报上线。核心状态需持续上报至少 30 秒才确认变化。首次观测及主动停用不播报。' },
  ]
})

function apply(data: Settings) {
  settings.value = data
  const { enabled, alerts_enabled, chat_id, timezone, send_time } = data
  Object.assign(form, { enabled, alerts_enabled, chat_id, timezone, send_time })
  botToken.value = ''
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
    apply(await put<Settings>(endpoint, { ...form, bot_token: botToken.value.trim() || undefined }))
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
    toast('已清除 Bot Token 并停用通知', 'success')
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    saving.value = false
  }
}

async function test() {
  testing.value = true
  try {
    await post(`${endpoint}/test`, { bot_token: botToken.value.trim() || undefined, chat_id: form.chat_id.trim() })
    toast('已发送测试消息', 'success')
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    testing.value = false
  }
}

onMounted(load)
</script>

<style scoped>
.toggle-row { align-self: end; padding-bottom: 9px; }
.note { font-size: 12.5px; margin: 12px 0 0; }
.actions { justify-content: flex-end; flex-wrap: wrap; margin-top: 16px; }
.status-head { justify-content: space-between; flex-wrap: wrap; }
.status-head .card-title { margin: 0; }
.status-section { margin-top: 16px; }
.status-section + .status-section { border-top: 1px solid var(--c-border); padding-top: 12px; }
.status-line { margin: 4px 0; flex-wrap: wrap; }
</style>
