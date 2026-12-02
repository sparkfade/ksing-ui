<template>
  <Modal v-model:visible="visible" title="广播通知" :dismissible="false">
    <p class="message">{{ current?.content }}</p>
    <template #footer>
      <span v-if="remaining" class="countdown muted" role="status">{{ remaining }} 秒后可关闭</span>
      <Button :disabled="remaining > 0 || saving" @click="dismiss(false)">关闭</Button>
      <Button variant="primary" :disabled="remaining > 0" :loading="saving" @click="dismiss(true)">
        不再提示
      </Button>
    </template>
  </Modal>
</template>

<script setup lang="ts">
import { nextTick, onMounted, onUnmounted, ref } from 'vue'
import Button from '@/component/ui/Button.vue'
import Modal from '@/component/ui/Modal.vue'
import type { Announcement } from '@/types'
import { closedAnnouncementVersion, setClosedAnnouncementVersion } from '@/util/announcement'
import { auth } from '@/util/auth'
import { ApiError, get, post } from '@/util/request'
import { toast } from '@/util/toast'

const visible = defineModel<boolean>('visible', { required: true })
const current = ref<Announcement>()
const remaining = ref(0)
const saving = ref(false)
const name = auth.name
let closedVersion = closedAnnouncementVersion(name)
let deadline = 0
let countdown: ReturnType<typeof setInterval> | undefined
let poll: ReturnType<typeof setInterval> | undefined
let refreshing = false
let disposed = false

function hide() {
  visible.value = false
  clearInterval(countdown)
}

function tick() {
  remaining.value = Math.max(0, Math.ceil((deadline - performance.now()) / 1000))
  if (!remaining.value) clearInterval(countdown)
}

async function refresh() {
  if (disposed || document.hidden || refreshing || saving.value) return
  refreshing = true
  try {
    const { announcement } = await get<{ announcement: Announcement | null }>('/api/me/announcement')
    if (disposed || saving.value) return
    if (!announcement || announcement.version === closedVersion) {
      hide()
    } else if (!visible.value || current.value?.version !== announcement.version) {
      clearInterval(countdown)
      current.value = announcement
      remaining.value = 3
      visible.value = true
      await nextTick()
      if (disposed) return
      deadline = performance.now() + 3000
      countdown = setInterval(tick, 150)
    }
  } catch {
    // 短暂掉线不影响用户使用面板，下次轮询重试。
  } finally {
    refreshing = false
  }
}

async function dismiss(permanently: boolean) {
  const version = current.value?.version
  if (!version || remaining.value || performance.now() < deadline || saving.value) return
  if (permanently) {
    saving.value = true
    try {
      await post('/api/me/announcement/dismiss', { version })
    } catch (e) {
      if (e instanceof ApiError && e.status === 409) {
        saving.value = false
        void refresh()
      }
      toast((e as Error).message, 'error')
      return
    } finally {
      saving.value = false
    }
  }
  if (disposed) return
  closedVersion = version
  setClosedAnnouncementVersion(name, version)
  hide()
}

onMounted(() => {
  void refresh()
  poll = setInterval(refresh, 15000)
  document.addEventListener('visibilitychange', refresh)
})

onUnmounted(() => {
  disposed = true
  clearInterval(countdown)
  clearInterval(poll)
  document.removeEventListener('visibilitychange', refresh)
})
</script>

<style scoped>
.message {
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.countdown {
  align-self: center;
  margin-right: auto;
  font-size: 12.5px;
}
</style>
