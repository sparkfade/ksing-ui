<template>
  <div class="markdown" @click="onClick" v-html="rendered.html"></div>
</template>

<script setup lang="ts">
import { computed, onUnmounted } from 'vue'
import { copyText } from '@/util/clipboard'
import { renderMarkdown } from '@/util/renderMarkdown'
import { toast } from '@/util/toast'

const props = defineProps<{ source: string }>()
const rendered = computed(() => renderMarkdown(props.source))
const resets = new Map<HTMLButtonElement, ReturnType<typeof setTimeout>>()

async function onClick(event: MouseEvent) {
  const button = event.target instanceof Element ? event.target.closest('button.md-copy') : null
  if (!(button instanceof HTMLButtonElement)) return
  const code = rendered.value.codeBlocks[Number(button.dataset.mdBlock)]
  if (code === undefined) return
  try {
    await copyText(code)
  } catch {
    toast('复制失败，请手动选择代码复制', 'error')
    return
  }
  if (!button.isConnected) return
  clearTimeout(resets.get(button))
  button.textContent = '已复制'
  button.setAttribute('aria-label', '代码已复制')
  resets.set(button, setTimeout(() => {
    button.textContent = '复制'
    button.setAttribute('aria-label', '复制代码')
    resets.delete(button)
  }, 1500))
}

onUnmounted(() => {
  resets.forEach(timer => clearTimeout(timer))
  resets.clear()
})
</script>

<style scoped>
.markdown {
  min-width: 0;
  line-height: 1.65;
  overflow-wrap: anywhere;
}

.markdown :deep(:where(p, ul, ol, blockquote, table, .md-code)) { margin: 0 0 1em; }
.markdown :deep(:is(h1, h2, h3, h4, h5, h6)) { margin: 1.5em 0 0.6em; line-height: 1.3; font-weight: 600; }
.markdown :deep(h1) { font-size: 2em; }
.markdown :deep(h2) { font-size: 1.5em; }
.markdown :deep(:is(h1, h2)) { padding-bottom: 0.25em; border-bottom: 1px solid var(--c-border); }
.markdown :deep(h3) { font-size: 1.25em; }
.markdown :deep(h4) { font-size: 1em; }
.markdown :deep(h5) { font-size: 0.9em; }
.markdown :deep(h6) { font-size: 0.85em; color: var(--c-text-dim); }
.markdown :deep(a) { text-decoration: underline; text-underline-offset: 0.16em; }
.markdown :deep(img) { max-width: 100%; height: auto; }
.markdown :deep(:is(ol, ul)) { padding-inline-start: 2em; }
.markdown :deep(li + li) { margin-top: 0.2em; }
.markdown :deep(li > :is(ol, ul)) { margin-bottom: 0; }
.markdown :deep(.md-task) { list-style: none; }
.markdown :deep(.md-task input) { margin-inline: -1.4em 0.3em; accent-color: var(--c-primary); }
.markdown :deep(hr) { margin: 1.5em 0; border: 0; border-top: 2px solid var(--c-border); }
.markdown :deep(blockquote) {
  padding-inline-start: 12px;
  border-inline-start: 3px solid var(--c-border-strong);
  color: var(--c-text-dim);
}
.markdown :deep(blockquote > :last-child) { margin-bottom: 0; }
.markdown :deep(.md-code) {
  border: 1px solid var(--c-border);
  border-radius: var(--r-sm);
  overflow: hidden;
  background: var(--c-inset);
}
.markdown :deep(.md-code-bar) {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  padding: 5px 10px;
  background: var(--c-card-2);
  border-bottom: 1px solid var(--c-border);
  color: var(--c-text-dim);
  font: 12px/1.5 var(--mono);
}
.markdown :deep(.md-copy) {
  flex-shrink: 0;
  padding: 2px 8px;
  border: 1px solid var(--c-border-strong);
  border-radius: 5px;
  background: var(--c-card);
  color: var(--c-text-dim);
  font: 12px/1.5 var(--font);
  cursor: pointer;
}
.markdown :deep(.md-copy:hover), .markdown :deep(.md-copy:focus-visible) { color: var(--c-primary); }
.markdown :deep(pre) {
  margin: 0;
  overflow-x: auto;
  padding: 10px 14px;
  white-space: pre;
  overflow-wrap: normal;
  tab-size: 4;
}
.markdown :deep(code) {
  padding: 0.15em 0.35em;
  border-radius: 4px;
  background: var(--c-hover-2);
  font: 0.92em/1.55 var(--mono);
}
.markdown :deep(pre > code) { padding: 0; background: transparent; }
.markdown :deep(table) {
  display: block;
  max-width: 100%;
  overflow-x: auto;
  border-collapse: collapse;
}
.markdown :deep(th),
.markdown :deep(td) {
  border: 1px solid var(--c-border);
  padding: 5px 10px;
}
.markdown :deep(th) { background: var(--c-card-2); }
.markdown :deep(.md-align-left) { text-align: left; }
.markdown :deep(.md-align-center) { text-align: center; }
.markdown :deep(.md-align-right) { text-align: right; }
.markdown :deep(tbody tr:nth-child(even)) { background: var(--c-hover); }
.markdown > :deep(:first-child) { margin-top: 0; }
.markdown > :deep(:last-child) { margin-bottom: 0; }
</style>
