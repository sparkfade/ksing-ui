<template>
  <div class="editor">
    <div class="row view-row">
      <span class="view-label">正文</span>
      <div class="row view-modes" role="group" aria-label="编辑器视图">
        <Button v-for="option in views" :key="option.id" small
          :variant="view === option.id ? 'primary' : 'default'" :aria-pressed="view === option.id"
          @click="view = option.id">{{ option.label }}</Button>
      </div>
    </div>

    <div v-if="view !== 'preview'" class="row formats" role="group" aria-label="Markdown 常用格式">
      <Button v-for="item in MARKDOWN_FORMATS" :key="item.id" small :disabled="disabled"
        @mousedown.prevent @click="applyFormat(item.id)">{{ item.label }}</Button>
    </div>

    <div class="panes" :class="{ split: view === 'split' }">
      <label v-show="view !== 'preview'" class="pane">
        <span class="pane-label">Markdown 源码</span>
        <textarea ref="source" v-model="markdown" :disabled="disabled"
          placeholder="## 使用说明" spellcheck="false"></textarea>
      </label>
      <section v-if="view !== 'source'" class="pane" aria-label="文档预览">
        <span class="pane-label">效果预览</span>
        <div class="rendered" tabindex="0" aria-label="预览内容">
          <MarkdownContent v-if="markdown.trim()" :source="markdown" />
          <Empty v-else text="输入 Markdown 即可预览" />
        </div>
      </section>
    </div>
    <p class="muted editor-note">格式按钮作用于选中的文字或当前光标位置；图片请使用 HTTPS 直链。</p>
  </div>
</template>

<script setup lang="ts">
import { ref } from 'vue'
import Button from '@/component/ui/Button.vue'
import Empty from '@/component/ui/Empty.vue'
import MarkdownContent from '@/component/widget/MarkdownContent.vue'
import { formatMarkdown, MARKDOWN_FORMATS, type MarkdownFormat } from '@/util/markdownEditor'

const props = defineProps<{ disabled?: boolean }>()
const markdown = defineModel<string>({ required: true })
const views = [
  { id: 'source', label: '源码' },
  { id: 'split', label: '对照' },
  { id: 'preview', label: '预览' },
] as const
const view = ref<typeof views[number]['id']>('split')
const source = ref<HTMLTextAreaElement>()

function applyFormat(format: MarkdownFormat) {
  const input = source.value
  if (props.disabled || !input || view.value === 'preview') return
  const edit = formatMarkdown(input.value, input.selectionStart, input.selectionEnd, format)
  input.setRangeText(edit.text, edit.from, edit.to, 'end')
  markdown.value = input.value
  input.focus({ preventScroll: true })
  input.setSelectionRange(edit.selectionStart, edit.selectionEnd)
}
</script>

<style scoped>
.editor {
  --pane-height: clamp(15rem, 47dvh, 32rem);
  margin-top: 18px;
}

.view-row { justify-content: space-between; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
.view-label { font-size: 13.5px; font-weight: 600; }
.view-modes, .formats { flex-wrap: wrap; gap: 6px; }
.formats { margin-bottom: 12px; }
.panes { display: grid; grid-template-columns: minmax(0, 1fr); gap: 14px; }
.panes.split { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.pane { display: grid; min-width: 0; gap: 6px; }
.pane-label { color: var(--c-text-dim); font-size: 12.5px; }

textarea, .rendered {
  width: 100%;
  height: var(--pane-height);
  padding: 12px 14px;
  border: 1px solid var(--c-border);
  border-radius: var(--r-md);
  background: var(--c-inset);
  color: var(--c-text);
}

textarea {
  font: 13px/1.6 var(--mono);
  tab-size: 4;
  resize: none;
}

textarea:focus, .rendered:focus-visible { outline: 2px solid var(--c-primary-bd); }
textarea:disabled { opacity: 0.65; }
.rendered { overflow: auto; }
.editor-note { margin: 10px 0 0; font-size: 12.5px; }

@media (max-width: 740px) {
  .panes.split { grid-template-columns: minmax(0, 1fr); }
  .panes.split .rendered { height: auto; min-height: 9rem; max-height: var(--pane-height); }
}
</style>
