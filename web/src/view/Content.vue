<template>
  <div class="page">
    <div class="page-head"><h2>广播与文档</h2></div>
    <p class="page-sub">向面板用户发布广播通知，并维护使用文档。</p>

    <div class="card">
      <h3 class="card-title">登录广播 <Badge v-if="announcement" color="green">已发布</Badge></h3>
      <Spinner v-if="loadingAnnouncement" />
      <template v-else-if="announcementLoaded">
        <Input v-model="message" textarea :rows="6" :disabled="savingAnnouncement" label="广播内容" placeholder="输入通知内容" />
        <p class="muted card-note">
          广播以纯文本显示，出现 3 秒后可关闭。用户选择「不再提示」后，发布新内容会再次弹出。
        </p>
        <div class="row content-actions">
          <Button v-if="announcement" variant="danger" :disabled="savingAnnouncement" @click="clearAnnouncement">撤下广播</Button>
          <Button variant="primary" :loading="savingAnnouncement" :disabled="!message.trim()" @click="saveAnnouncement(message)">
            发布广播
          </Button>
        </div>
      </template>
      <Button v-else small @click="loadAnnouncement">重试加载</Button>
    </div>

    <div class="card">
      <div class="row doc-head">
        <h3 class="card-title">用户文档</h3>
        <Button small variant="primary" :disabled="loadingDocs" @click="openEditor()">新建文档</Button>
      </div>
      <Spinner v-if="loadingDocs" />
      <Button v-else-if="!docsLoaded" small @click="loadDocs">重试加载</Button>
      <Empty v-else-if="!docs.length" text="暂无用户文档" />
      <div v-else v-for="doc in docs" :key="doc.id" class="row doc-row">
        <span>{{ doc.title }}</span>
        <div class="row doc-buttons">
          <Button small :disabled="!!deleting" @click="openEditor(doc.id)">编辑</Button>
          <Button small variant="danger" :loading="deleting === doc.id" :disabled="!!deleting" @click="deleteDoc(doc)">删除</Button>
        </div>
      </div>
    </div>

    <Drawer v-model:visible="editorVisible" :title="draft.id ? '编辑文档' : '新建文档'" width="640px">
      <Spinner v-if="loadingDoc" />
      <p v-else-if="editorError" class="muted">{{ editorError }}</p>
      <template v-else>
        <Input v-model="draft.title" :disabled="savingDoc" label="标题" />
        <div class="row content-actions preview-actions">
          <Button small :variant="preview ? 'default' : 'primary'" @click="preview = false">Markdown</Button>
          <Button small :variant="preview ? 'primary' : 'default'" @click="preview = true">预览</Button>
        </div>
        <div v-if="preview" class="card preview">
          <MarkdownContent v-if="draft.markdown.trim()" :source="draft.markdown" />
          <Empty v-else text="暂无预览内容" />
        </div>
        <Input v-else v-model="draft.markdown" textarea :rows="16" :disabled="savingDoc" label="Markdown 正文"
          placeholder="## 使用说明" hint="保存后立即对已登录用户可见" />
      </template>

      <template #footer>
        <Button :disabled="savingDoc" @click="editorVisible = false">关闭</Button>
        <Button variant="primary" :loading="savingDoc" :disabled="loadingDoc || !!editorError || !draft.title.trim() || !draft.markdown.trim()"
          @click="saveDoc">保存文档</Button>
      </template>
    </Drawer>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import Badge from '@/component/ui/Badge.vue'
import Button from '@/component/ui/Button.vue'
import Drawer from '@/component/ui/Drawer.vue'
import Empty from '@/component/ui/Empty.vue'
import Input from '@/component/ui/Input.vue'
import Spinner from '@/component/ui/Spinner.vue'
import MarkdownContent from '@/component/widget/MarkdownContent.vue'
import type { Announcement, DocSummary, PanelDoc } from '@/types'
import { confirmDialog } from '@/util/confirm'
import { del as httpDel, get, post, put } from '@/util/request'
import { toast } from '@/util/toast'

const announcementUrl = '/api/content/announcement'
const docsUrl = '/api/content/docs'
const announcement = ref<Announcement | null>(null)
const announcementLoaded = ref(false)
const loadingAnnouncement = ref(true)
const savingAnnouncement = ref(false)
const message = ref('')
const docs = ref<DocSummary[]>([])
const docsLoaded = ref(false)
const loadingDocs = ref(true)
const deleting = ref('')
const draft = ref<PanelDoc>({ id: '', title: '', markdown: '' })
const editorVisible = ref(false)
const editorError = ref('')
const loadingDoc = ref(false)
const savingDoc = ref(false)
const preview = ref(false)
let editorRequest = 0

function applyAnnouncement(value: Announcement | null) {
  announcement.value = value
  message.value = value?.content ?? ''
}

async function loadAnnouncement() {
  loadingAnnouncement.value = true
  try {
    applyAnnouncement((await get<{ announcement: Announcement | null }>(announcementUrl)).announcement)
    announcementLoaded.value = true
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    loadingAnnouncement.value = false
  }
}

async function saveAnnouncement(content: string) {
  savingAnnouncement.value = true
  try {
    applyAnnouncement((await put<{ announcement: Announcement | null }>(announcementUrl, { content })).announcement)
    toast(announcement.value ? '广播已发布' : '广播已撤下', 'success')
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    savingAnnouncement.value = false
  }
}

async function clearAnnouncement() {
  if (await confirmDialog('撤下当前广播？')) await saveAnnouncement('')
}

async function loadDocs() {
  loadingDocs.value = true
  try {
    docs.value = (await get<{ documents: DocSummary[] }>(docsUrl)).documents
    docsLoaded.value = true
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    loadingDocs.value = false
  }
}

async function openEditor(id = '') {
  if (savingDoc.value) return
  const request = ++editorRequest
  draft.value = { id, title: '', markdown: '' }
  preview.value = false
  editorError.value = ''
  editorVisible.value = true
  loadingDoc.value = !!id
  if (!id) return
  try {
    const doc = await get<PanelDoc>(`${docsUrl}/${id}`)
    if (request === editorRequest) draft.value = doc
  } catch (e) {
    if (request === editorRequest) editorError.value = (e as Error).message
  } finally {
    if (request === editorRequest) loadingDoc.value = false
  }
}

async function saveDoc() {
  const { id, title, markdown } = draft.value
  const body = { title, markdown }
  savingDoc.value = true
  try {
    if (id) await put(`${docsUrl}/${id}`, body)
    else await post(docsUrl, body)
    toast('文档已保存', 'success')
    editorVisible.value = false
    await loadDocs()
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    savingDoc.value = false
  }
}

async function deleteDoc(doc: DocSummary) {
  if (!(await confirmDialog(`删除文档「${doc.title}」？`))) return
  deleting.value = doc.id
  try {
    await httpDel(`${docsUrl}/${doc.id}`)
    toast('文档已删除', 'success')
    await loadDocs()
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    deleting.value = ''
  }
}

onMounted(() => {
  void loadAnnouncement()
  void loadDocs()
})
</script>

<style scoped>
.content-actions, .doc-buttons { gap: 8px; flex-wrap: wrap; }
.content-actions { justify-content: flex-end; margin-top: 12px; }
.doc-head, .doc-row { justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.doc-head { margin-bottom: 14px; }
.doc-head .card-title { margin: 0; }
.doc-row { padding: 9px 0; border-top: 1px solid var(--c-border); overflow-wrap: anywhere; }
.preview-actions { justify-content: flex-start; margin-bottom: 12px; }
.preview { background: var(--c-inset); }
</style>
