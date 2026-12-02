<template>
  <details class="template-editor">
    <summary>{{ title }} · {{ custom ? '已启用自定义模板' : '内置模板' }}</summary>
    <Spinner v-if="loading" />
    <div v-else-if="error" class="row actions">
      <span class="muted">{{ error }}</span>
      <Button small @click="load">重试</Button>
    </div>
    <template v-else>
      <Input
        v-model="text"
        textarea
        :rows="16"
        :disabled="saving"
        :label="`${title} ${kind === 'mihomo' ? 'YAML' : 'JSON'}`"
        :hint="`保留 ${nodeMarker}；保存会影响所有有可用节点的订阅。`"
      />
      <div class="row actions">
        <Button small :disabled="saving" @click="text = builtIn">载入内置到编辑框</Button>
        <Button small :disabled="saving" @click="load">放弃编辑</Button>
        <Button v-if="custom" small :disabled="saving" @click="resetDefault">恢复内置</Button>
        <Button small variant="primary" :loading="saving" @click="save">保存模板</Button>
      </div>
    </template>
  </details>
</template>

<script setup lang="ts">
import { onMounted, ref } from 'vue'
import { parseDocument, stringify } from 'yaml'
import Button from '@/component/ui/Button.vue'
import Input from '@/component/ui/Input.vue'
import Spinner from '@/component/ui/Spinner.vue'
import { confirmDialog } from '@/util/confirm'
import { get, put } from '@/util/request'
import { toast } from '@/util/toast'

const props = defineProps<{ kind: 'singbox' | 'mihomo'; title: string }>()
type Template = Record<string, unknown>
interface Result { template: Template; default: Template; custom: boolean }
const path = `/api/settings/templates/${props.kind}`
const nodeMarker = '${KSING_NODES}'
const text = ref('')
const builtIn = ref('')
const custom = ref(false)
const loading = ref(true)
const saving = ref(false)
const error = ref('')

function format(value: Template) {
  return props.kind === 'mihomo' ? stringify(value, { lineWidth: 0 }) : JSON.stringify(value, null, 2)
}

function update(result: Result) {
  builtIn.value = format(result.default)
  text.value = format(result.template)
  custom.value = result.custom
}

async function load() {
  loading.value = true
  error.value = ''
  try {
    update(await get<Result>(path))
  } catch (e) {
    error.value = (e as Error).message
  } finally {
    loading.value = false
  }
}

async function persist(template: Template | null) {
  saving.value = true
  try {
    update(await put<Result>(path, { template }))
    toast(template ? '订阅模板已保存' : '已恢复内置模板', 'success')
  } catch (e) {
    toast((e as Error).message, 'error')
  } finally {
    saving.value = false
  }
}

function save() {
  try {
    let template: unknown
    if (props.kind === 'mihomo') {
      const doc = parseDocument(text.value, { stringKeys: true, version: '1.2' })
      if (doc.errors.length || doc.warnings.length) throw doc.errors[0] || doc.warnings[0]
      template = doc.toJS({ maxAliasCount: 0 })
    } else {
      template = JSON.parse(text.value)
    }
    if (!template || typeof template !== 'object' || Array.isArray(template)) {
      throw new Error('模板顶层必须为对象')
    }
    JSON.stringify(template, (_, value) => {
      if (typeof value === 'number' && !Number.isFinite(value)) throw new Error('不支持非有限数字')
      return value
    })
    void persist(template as Template)
  } catch (e) {
    toast((e as Error).message, 'error')
  }
}

async function resetDefault() {
  if (await confirmDialog(`恢复 ${props.title} 内置模板？已保存的自定义模板将被清除。`)) {
    await persist(null)
  }
}

onMounted(load)
</script>

<style scoped>
.template-editor {
  margin-top: 12px;
  border: 1px solid var(--c-border);
  border-radius: 10px;
  padding: 10px 14px;
}
summary { cursor: pointer; font-weight: 600; }
details[open] > summary { margin-bottom: 12px; }
.actions { margin-top: 12px; gap: 8px; flex-wrap: wrap; justify-content: flex-end; }
</style>
