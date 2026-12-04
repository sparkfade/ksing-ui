<template>
  <div class="page">
    <div class="page-head">
      <h2>设置</h2>
      <div class="spacer"></div>
      <Button small @click="load" :loading="loading">重置</Button>
      <Button variant="primary" :loading="saving" :disabled="loading || !loaded" @click="save">保存设置</Button>
    </div>
    <p class="page-sub">设置变更保存后自动下发到相关节点；面板监听与端口修改需重启面板进程生效。</p>

    <Spinner v-if="loading" />

    <template v-else-if="loaded">
      <div class="card">
        <h3 class="card-title">代理服务</h3>
        <div class="form-grid">
          <Input v-model="form.sni" label="全局 SNI (可选)" hint="仅自签 / IP 证书模式的节点使用；域名证书节点的 SNI 即其域名" placeholder="www.apple.com" />
          <Select v-model="form.final" label="默认出站" hint="分流规则未命中时使用的出站" :options="finalOptions" />
          <Select v-model="form.private_action" label="私网地址处理" hint="目标为私网地址时如何处理" :options="[
            { label: 'reject 拒绝', value: 'reject' },
            { label: 'direct 直连', value: 'direct' },
            { label: 'off 不处理', value: 'off' },
          ]" />
          <Select v-model="form.log_level" label="日志级别" :options="LOG_LEVELS" />
          <div class="field-row">
            <Toggle v-model="form.auto_detect_interface" label="自动检测出口网卡" />
          </div>
        </div>
      </div>

      <div class="card">
        <h3 class="card-title">节点默认配置</h3>
        <div class="form-grid">
          <Input v-model="paddingText" textarea :rows="6" label="AnyTLS Padding"
            :placeholder="defaultPadding"
            hint="一行一项，留空恢复内置；修改后下发到所有节点" />
          <Input v-model.number="form.node_tcp_keep_alive" label="TCP 保活等待（秒）"
            type="number" :min="0" :max="3600" hint="0 = 使用内核默认" />
          <Input v-model.number="form.node_tcp_keep_alive_interval" label="TCP 保活探测间隔（秒）"
            type="number" :min="0" :max="3600" hint="0 = 使用内核默认" />
          <Input v-model.number="form.node_heartbeat_interval" label="Agent 心跳间隔（秒）"
            type="number" :min="5" :max="60" hint="状态与流量上报间隔，不重启 sing-box" />
        </div>
      </div>

      <div class="card">
        <h3 class="card-title">面板服务</h3>
        <div class="form-grid">
          <Input v-model="form.panel_listen" label="监听地址" hint=":: 全地址 / 127.0.0.1 仅本机" placeholder=":: / 127.0.0.1" />
          <Input v-model.number="form.panel_port" label="面板端口" hint="修改后需重启面板进程生效" type="number" placeholder="8080" />
        </div>
      </div>

      <div class="card">
        <h3 class="card-title">订阅发布</h3>
        <div class="form-grid">
          <Input v-model="form.sub_host" label="订阅主机 (域名/IP)" hint="留空则跟随浏览器访问地址 (反代友好)；可带端口，如 sub.example.com:8443" placeholder="sub.example.com:8443" />
          <Input v-model.number="form.sub_port" label="订阅端口" hint="0 = 跟随订阅地址或请求端口；反代到 443 等场景填 443" type="number" placeholder="0" />
          <Input v-model="form.sub_path" label="订阅路径" hint="默认 sub；修改后旧订阅地址立即失效" placeholder="sub" />
          <Input v-model="subUserAgentsText" textarea :rows="4" label="订阅 User-Agent 白名单"
            hint="每行一条，不区分大小写；精确匹配，或以 * 结尾进行前缀匹配。留空不过滤。"
            :placeholder="'sing-box/*\nmihomo/*\nv2rayN*'" />
        </div>
        <p class="card-note muted">
          启用后，缺少或不匹配 User-Agent 的订阅请求返回空白 404（含浏览器订阅落地页）。主面板不受影响。
          UA 可伪造，订阅地址泄露时请重置链接。
        </p>
      </div>

      <div class="card">
        <h3 class="card-title">订阅默认模板</h3>
        <p class="card-note muted">
          <code v-pre>${KSING_NODES}</code> 插入用户的节点；
          分组列表用 <code v-pre>${KSING_ALL_TAGS}</code> 引用全部节点，
          或用 <code v-pre>${KSING_REAL_TAGS}</code> 仅引用可用节点。
          无可用节点时仍使用内置状态配置。模板在这里单独保存。
        </p>
        <SubscriptionTemplateEditor kind="singbox" title="sing-box" />
        <SubscriptionTemplateEditor kind="mihomo" title="mihomo" />
      </div>

      <div class="card">
        <h3 class="card-title">Cloudflare DNS 自动管理</h3>
        <div class="form-grid">
          <Input
            v-model="cfToken"
            label="API Token"
            type="password"
            :placeholder="cfTokenSet ? '已配置 · 输入以更换' : '未配置'"
            hint="需 Zone.DNS Edit 权限；支持用户 Token 与账号级 Token (cfat_)；只保存在中控，节点只上报 IP"
          />
          <Input
            v-model="form.cf_account_id"
            label="Account ID (可选)"
            hint="账号级 Token (cfat_) 校验用；普通用户 Token 可留空"
            placeholder="32 位十六进制"
          />
          <Input
            v-model="form.cf_zone_id"
            label="Zone ID (可选)"
            hint="留空则按域名逐级自动定位所属 Zone；多域名不同 Zone 时必须留空"
            placeholder="32 位十六进制"
          />
        </div>
        <div class="row foot">
          <span class="muted note">
            添加 acme 节点时开启「自动 DNS」后，节点安装上报 IP 即自动创建 A / AAAA 记录（v6 用首段加 -v6 的独立域名），随后自动申请证书。
          </span>
          <Button v-if="cfTokenSet" small variant="danger" :loading="cfTesting" @click="clearCfToken">清除 Token</Button>
          <Button small :loading="cfTesting" @click="testCfToken">测试 Token</Button>
        </div>
      </div>

      <div class="card">
        <h3 class="card-title">管理员账号</h3>
        <div class="form-grid">
          <Input v-model="adminForm.old_password" label="原密码" type="password" placeholder="必填" />
          <Input v-model="adminForm.new_username" label="新用户名" hint="留空则不修改" :placeholder="adminUser" />
          <Input v-model="adminForm.new_password" label="新密码" hint="至少 6 位，留空则不修改" type="password" placeholder="留空则不修改" />
        </div>
        <div class="row foot">
          <span class="muted note">修改后当前登录令牌自动更换，其他会话立即失效。</span>
          <Button variant="primary" :loading="savingAdmin" @click="saveAdmin">修改凭据</Button>
        </div>
      </div>

      <div class="card">
        <h3 class="card-title">访问日志</h3>
        <div class="form-grid">
          <div class="field-row"><Toggle v-model="form.access_log_enabled" label="记录用户访问目标" /></div>
          <Input v-model.number="form.access_log_retention_days" label="保留天数" type="number" :min="1" :max="90"
            hint="1–90 天，默认 7 天；缩短后过期记录自动清理" />
        </div>
        <p class="card-note muted">默认关闭。请在告知用户并取得适用授权后开启。只记录连接时间、节点和目标域名/IP，集中保存在中控，最多保留 50 万条；节点不保存日志文件。HTTPS Agent 1.10.0 或更高版本支持采集。</p>
      </div>

      <div class="card">
        <h3 class="card-title">流量统计维护</h3>
        <p class="card-note muted">用于升级后的首次初始化：清零全部用户和节点的实际、计费及历史用量，以及实时吞吐曲线。先在面板数据目录备份旧账本，不删除用户、节点、额度或订阅。</p>
        <p class="card-note muted">请先把节点 Agent 升至 1.8.0。节点从收到通知后第一次成功采样重新计数，离线节点重连后生效。旧 Agent 仍可发心跳，但升级前不会再计费。</p>
        <div class="row foot">
          <span v-if="resetTrafficResult" class="note muted" role="status">{{ resetTrafficResult }}</span>
          <Button variant="danger" :loading="resettingTraffic" @click="resetTraffic">清零全部流量统计</Button>
        </div>
      </div>
    </template>
    <p v-else class="muted">无法读取设置。请重试，避免覆盖现有配置。</p>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, reactive, ref } from 'vue'
import Button from '@/component/ui/Button.vue'
import Input from '@/component/ui/Input.vue'
import Select from '@/component/ui/Select.vue'
import Spinner from '@/component/ui/Spinner.vue'
import Toggle from '@/component/ui/Toggle.vue'
import SubscriptionTemplateEditor from '@/component/widget/SubscriptionTemplateEditor.vue'
import { get, post, put } from '@/util/request'
import { confirmDialog } from '@/util/confirm'
import { toast } from '@/util/toast'
import { auth, login } from '@/util/auth'
import { LOG_LEVELS, type NodeInfo, type Settings } from '@/types'

const loading = ref(true)
const loaded = ref(false)
const saving = ref(false)
const savingAdmin = ref(false)
const resettingTraffic = ref(false)
const resetTrafficResult = ref('')
const nodeTags = ref<string[]>([])
const adminUser = ref('admin')

const form = reactive({
  host: '',
  sni: '',
  final: 'direct',
  private_action: 'reject',
  auto_detect_interface: true,
  log_level: 'info',
  panel_listen: '',
  panel_port: 8080,
  sub_host: '',
  sub_path: 'sub',
  sub_port: 0,
  node_tcp_keep_alive: 0,
  node_tcp_keep_alive_interval: 0,
  node_heartbeat_interval: 10,
  access_log_enabled: false,
  access_log_retention_days: 7,
  cf_account_id: '',
  cf_zone_id: '',
})
const cfToken = ref('')
const cfTokenSet = ref(false)
const cfTesting = ref(false)
const paddingText = ref('')
const defaultPadding = ref('')
const subUserAgentsText = ref('')

const adminForm = reactive({
  old_password: '',
  new_username: '',
  new_password: '',
})

const finalOptions = computed(() => [
  { label: 'direct 直连', value: 'direct' },
  { label: 'reject 拒绝', value: 'reject' },
  ...nodeTags.value.map((t) => ({ label: `节点: ${t}`, value: t })),
])

async function load() {
  loading.value = true
  loaded.value = false
  try {
    const [s, nd] = await Promise.all([
      get<Settings>('/api/settings'),
      get<Record<string, NodeInfo>>('/api/nodes'),
    ])
    const subHost = s.sub_host || s.host || ''
    Object.assign(form, {
      host: subHost,
      sni: s.sni ?? '',
      final: s.final || 'direct',
      private_action: s.private_action || 'reject',
      auto_detect_interface: !!s.auto_detect_interface,
      log_level: s.log_level || 'info',
      panel_listen: s.panel_listen ?? '',
      panel_port: s.panel_port,
      sub_host: subHost,
      sub_path: s.sub_path || 'sub',
      sub_port: s.sub_port ?? 0,
      node_tcp_keep_alive: s.node_tcp_keep_alive ?? 0,
      node_tcp_keep_alive_interval: s.node_tcp_keep_alive_interval ?? 0,
      node_heartbeat_interval: s.node_heartbeat_interval ?? 10,
      access_log_enabled: !!s.access_log_enabled,
      access_log_retention_days: s.access_log_retention_days ?? 7,
      cf_account_id: s.cf_account_id || '',
      cf_zone_id: s.cf_zone_id || '',
    })
    paddingText.value = (s.node_padding_scheme || []).join('\n')
    defaultPadding.value = (s.default_node_padding_scheme || []).join('\n')
    subUserAgentsText.value = (s.sub_user_agents || []).join('\n')
    cfTokenSet.value = !!s.cf_token_set
    cfToken.value = ''
    adminUser.value = s.admin_user
    adminForm.new_username = s.admin_user
    nodeTags.value = Object.keys(nd).sort()
    loaded.value = true
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    loading.value = false
  }
}

async function save() {
  saving.value = true
  try {
    const subHost = form.sub_host.trim()
    const body: Record<string, unknown> = {
      ...form,
      host: subHost,
      sub_host: subHost,
      panel_port: Number(form.panel_port),
      sub_port: Number(form.sub_port) || 0,
      node_padding_scheme: lines(paddingText.value),
      sub_user_agents: lines(subUserAgentsText.value),
      node_tcp_keep_alive: Number(form.node_tcp_keep_alive),
      node_tcp_keep_alive_interval: Number(form.node_tcp_keep_alive_interval),
      node_heartbeat_interval: Number(form.node_heartbeat_interval),
      access_log_retention_days: Number(form.access_log_retention_days),
    }
    if (cfToken.value.trim()) body.cf_api_token = cfToken.value.trim() // 只写不回显: 空 = 不修改
    await put('/api/settings', body)
    if (cfToken.value.trim()) {
      cfTokenSet.value = true
      cfToken.value = ''
    }
    toast('设置已保存，等待节点同步', 'success')
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    saving.value = false
  }
}

function lines(value: string) {
  return value.split(/\r?\n/).map((line) => line.trim()).filter(Boolean)
}

async function testCfToken() {
  cfTesting.value = true
  try {
    const r = await post<{ ok: boolean; error?: string; zones?: number | null }>('/api/settings/cf_test', {
      token: cfToken.value.trim() || undefined,
      account_id: form.cf_account_id.trim() || undefined,
    })
    if (!r.ok) {
      toast(`Token 无效: ${r.error || ''}`, 'error')
    } else if (typeof r.zones === 'number' && r.zones > 0) {
      toast(`Token 有效，可管理 ${r.zones} 个域名`, 'success')
    } else if (r.zones === 0) {
      toast('Token 有效，但读不到域名列表：请确认已授予 Zone 读取权限，或直接指定 Zone ID', 'info')
    } else {
      toast('Token 有效', 'success')
    }
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    cfTesting.value = false
  }
}

async function clearCfToken() {
  if (!(await confirmDialog('清除 Cloudflare API Token？\n已开启自动 DNS 的节点将停止同步记录（已有记录保留）。'))) return
  try {
    await put('/api/settings', { cf_api_token: '' })
    cfTokenSet.value = false
    cfToken.value = ''
    toast('已清除 Cloudflare Token', 'success')
  } catch (e) {
    toast((e as Error).message, 'error')
  }
}

async function saveAdmin() {
  if (!adminForm.old_password) {
    toast('请输入原密码', 'error')
    return
  }
  if (adminForm.new_password && adminForm.new_password.length < 6) {
    toast('新密码至少 6 位', 'error')
    return
  }
  savingAdmin.value = true
  try {
    const body: Record<string, string> = { old_password: adminForm.old_password }
    if (adminForm.new_password) body.new_password = adminForm.new_password
    if (adminForm.new_username.trim()) body.new_username = adminForm.new_username.trim()
    const r = await post<{ ok: boolean; token?: string; name?: string }>('/api/settings/admin', body)
    if (r.token) login(r.token, 'admin', r.name || auth.name) // 凭据变更后旧令牌失效, 换新令牌
    toast('管理员凭据已更新', 'success')
    adminForm.old_password = ''
    adminForm.new_password = ''
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    savingAdmin.value = false
  }
}

async function resetTraffic() {
  if (!(await confirmDialog('确定清零全部流量统计？\n所有用户的已用额度会归零，历史明细从面板移除。旧账本会先备份到服务器。此操作独立于「保存设置」。'))) return
  resettingTraffic.value = true
  resetTrafficResult.value = ''
  try {
    const result = await post<{ backup: string | null }>('/api/traffic/reset', { confirm: 'RESET_ALL_TRAFFIC' })
    resetTrafficResult.value = result.backup ? `已清零。备份文件：${result.backup}` : '已清零，原账本不存在。'
    toast('全部流量统计已清零', 'success')
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    resettingTraffic.value = false
  }
}

onMounted(load)
</script>

<style scoped>
.field-row {
  display: flex;
  align-items: flex-end;
  padding-bottom: 8px;
}

.card-note {
  margin: 12px 0 0;
  font-size: 12.5px;
}

.foot {
  margin-top: 16px;
  justify-content: flex-end;
  flex-wrap: wrap;
}

.foot .note {
  font-size: 12.5px;
  margin-right: auto;
}
</style>
