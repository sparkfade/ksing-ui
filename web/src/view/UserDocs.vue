<template>
  <div class="page">
    <div class="page-head"><h2>使用文档</h2></div>
    <p class="page-sub">查看管理员发布的说明和教程。</p>
    <div class="card">
      <Spinner v-if="loading" />
      <div v-else-if="listError" class="row error">
        <span class="muted">{{ listError }}</span>
        <Button small @click="loadDocs">重试</Button>
      </div>
      <Empty v-else-if="!docs.length" text="暂无文档" />
      <div v-else class="doc-list" aria-label="文档列表">
        <Button v-for="doc in docs" :key="doc.id" small
          :aria-pressed="doc.id === selected" :variant="doc.id === selected ? 'primary' : 'default'"
          @click="openDoc(doc.id)">{{ doc.title }}</Button>
      </div>
    </div>
    <div v-if="selected" class="card">
      <Spinner v-if="loadingDoc" />
      <div v-else-if="docError" class="row error">
        <span class="muted">{{ docError }}</span>
        <Button small @click="loadDocs">刷新文档列表</Button>
      </div>
      <article v-else-if="current">
        <h3 class="card-title article-title">{{ current.title }}</h3>
        <MarkdownContent :source="current.markdown" />
      </article>
    </div>
  </div>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import Button from '@/component/ui/Button.vue'
import Empty from '@/component/ui/Empty.vue'
import Spinner from '@/component/ui/Spinner.vue'
import MarkdownContent from '@/component/widget/MarkdownContent.vue'
import type { DocSummary, PanelDoc } from '@/types'
import { get } from '@/util/request'

const docs = ref<DocSummary[]>([])
const selected = ref('')
const current = ref<PanelDoc>()
const loading = ref(true)
const loadingDoc = ref(false)
const listError = ref('')
const docError = ref('')
let docRequest = 0

async function loadDocs() {
  loading.value = true
  listError.value = ''
  docError.value = ''
  try {
    docs.value = (await get<{ documents: DocSummary[] }>('/api/me/docs')).documents
    const pick = docs.value.find((doc) => doc.id === selected.value) ?? docs.value[0]
    if (pick) void openDoc(pick.id)
    else selected.value = ''
  } catch (e) {
    listError.value = (e as Error).message
    selected.value = ''
  } finally {
    loading.value = false
  }
}

async function openDoc(id: string) {
  const request = ++docRequest
  selected.value = id
  loadingDoc.value = true
  docError.value = ''
  current.value = undefined
  try {
    const doc = await get<PanelDoc>(`/api/me/docs/${id}`)
    if (request === docRequest) current.value = doc
  } catch (e) {
    if (request === docRequest) docError.value = (e as Error).message
  } finally {
    if (request === docRequest) loadingDoc.value = false
  }
}

onMounted(loadDocs)
</script>

<style scoped>
.doc-list { display: flex; flex-wrap: wrap; gap: 8px; }
.doc-list > button { white-space: normal; overflow-wrap: anywhere; text-align: left; }
.error { gap: 10px; flex-wrap: wrap; }
.article-title { font-size: 18px; overflow-wrap: anywhere; display: block; }
</style>
