<template>
  <section class="card throughput" aria-labelledby="throughput-heading">
    <header>
      <h3 id="throughput-heading">实时吞吐</h3>
      <Badge :color="status.color" role="status">{{ status.text }}</Badge>
    </header>
    <div class="metrics">
      <div class="down"><span>↓ 下行</span><strong>{{ rate(live?.rate_down) }}</strong></div>
      <div class="up"><span>↑ 上行</span><strong>{{ rate(live?.rate_up) }}</strong></div>
    </div>

    <div class="plot" tabindex="0" role="group" aria-label="最近 60 秒吞吐图，使用左右方向键查看采样，Home 和 End 跳至首尾"
      :aria-describedby="selected ? 'throughput-reading' : undefined"
      @pointermove="pointer" @pointerdown="pointer" @pointerleave="leave" @blur="selectedAt = null" @keydown="keyboard">
      <svg viewBox="0 0 720 160" preserveAspectRatio="none" aria-hidden="true">
        <defs>
          <linearGradient id="throughput-down-fill" x1="0%" y1="0%" x2="0%" y2="100%">
            <stop offset="0%" stop-color="var(--c-primary)" stop-opacity=".24" />
            <stop offset="100%" stop-color="var(--c-primary)" stop-opacity="0" />
          </linearGradient>
          <linearGradient id="throughput-up-fill" x1="0%" y1="0%" x2="0%" y2="100%">
            <stop offset="0%" stop-color="var(--c-green)" stop-opacity=".24" />
            <stop offset="100%" stop-color="var(--c-green)" stop-opacity="0" />
          </linearGradient>
        </defs>
        <line v-for="level in [10, 55, 100, 150]" :key="level" x1="0" x2="720" :y1="level" :y2="level" class="grid" />
        <template v-if="points.length">
          <path :d="area(downLine)" fill="url(#throughput-down-fill)" />
          <path :d="area(upLine)" fill="url(#throughput-up-fill)" />
          <path :d="downLine" class="line down" />
          <path :d="upLine" class="line up" />
          <template v-if="selected">
            <line :x1="selected.x" :x2="selected.x" y1="0" y2="160" class="guide" />
          </template>
          <g v-if="marker">
            <circle :cx="marker.x" :cy="marker.down" r="3.5" class="point down" />
            <circle :cx="marker.x" :cy="marker.up" r="3.5" class="point up" />
          </g>
        </template>
      </svg>
      <span v-if="!points.length" class="empty">最近 60 秒暂无速率样本</span>
      <div v-if="selected" id="throughput-reading" role="tooltip" class="reading"
        :style="{ left: `clamp(0px, calc(${selected.x / WIDTH * 100}% + ${selected.x < WIDTH / 2 ? 12 : -176}px), max(0px, 100% - 164px))` }">
        <time>{{ clock(selected.sample.sampled_at) }}</time>
        <span class="down">↓ 下行 {{ rate(selected.sample.rate_down) }}</span>
        <span class="up">↑ 上行 {{ rate(selected.sample.rate_up) }}</span>
      </div>
    </div>
    <div class="axis"><span>60 秒前</span><span>单向峰值 {{ points.length ? rate(peak) : '—' }}</span><span>现在</span></div>
    <footer>节点实际上报 · 不含计费倍率<span v-if="snapshot?.last_sample_at">最近采样 {{ clock(snapshot.last_sample_at) }}</span></footer>
  </section>
</template>

<script setup lang="ts">
import { computed, ref } from 'vue'
import Badge from '@/component/ui/Badge.vue'
import { fmtBytes } from '@/util/format'
import type { ThroughputSnapshot } from '@/types'

const props = defineProps<{ snapshot?: ThroughputSnapshot; failed: boolean; paused: boolean }>()
const WIDTH = 720
const WINDOW_MS = 60_000
const selectedAt = ref<number | null>(null)
const live = computed(() => props.paused || props.failed || !props.snapshot?.total.sampled_at ? null : props.snapshot.total)
const status = computed(() => {
  if (props.paused) return { text: '已暂停', color: 'dim' } as const
  if (props.failed) return { text: '连接中断 · 重试中', color: 'red' } as const
  if (live.value) return { text: '实时', color: 'green' } as const
  if (props.snapshot?.last_sample_at) return { text: '数据停滞', color: 'yellow' } as const
  return { text: '等待节点采样', color: 'dim' } as const
})
const samples = computed(() => {
  const snapshot = props.snapshot
  if (!snapshot) return []
  return snapshot.history.filter(p => Number.isFinite(p.rate_up) && p.rate_up >= 0 &&
    Number.isFinite(p.rate_down) && p.rate_down >= 0 &&
    p.sampled_at <= snapshot.as_of && p.sampled_at >= snapshot.as_of - WINDOW_MS)
})
const peak = computed(() => Math.max(0, ...samples.value.map(p => Math.max(p.rate_up, p.rate_down))))
const points = computed(() => {
  const start = (props.snapshot?.as_of ?? 0) - WINDOW_MS
  const y = (n: number) => 150 - n / Math.max(1, peak.value) * 135
  return samples.value.map(sample => ({
    sample, x: (sample.sampled_at - start) / WINDOW_MS * WIDTH,
    down: y(sample.rate_down), up: y(sample.rate_up),
  }))
})
const selected = computed(() => points.value.find(p => p.sample.sampled_at === selectedAt.value))
const marker = computed(() => selected.value ?? points.value.at(-1))

function line(key: 'up' | 'down') {
  return points.value.map((p, i, all) => {
    if (!i) return `M${p.x},${p[key]}`
    const prev = all[i - 1]
    const mid = (prev.x + p.x) / 2
    return `C${mid},${prev[key]} ${mid},${p[key]} ${p.x},${p[key]}`
  }).join(' ')
}
const upLine = computed(() => line('up'))
const downLine = computed(() => line('down'))
function area(path: string) {
  const first = points.value[0]
  const last = points.value.at(-1)
  return first && last && first !== last ? `${path} L${last.x},150 L${first.x},150 Z` : ''
}
const rate = (n?: number) => n === undefined ? '—' : `${fmtBytes(n)}/s`
const timeFormat = new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })
const clock = (ms: number) => timeFormat.format(ms)

function pointer(e: PointerEvent) {
  const el = e.currentTarget as HTMLElement
  if (e.type === 'pointerdown') el.focus({ preventScroll: true })
  if (!points.value.length) return
  const rect = el.getBoundingClientRect()
  const x = (e.clientX - rect.left) / rect.width * WIDTH
  selectedAt.value = points.value.reduce((a, b) => Math.abs(b.x - x) < Math.abs(a.x - x) ? b : a).sample.sampled_at
}
function leave(e: PointerEvent) {
  if (e.pointerType !== 'touch') selectedAt.value = null
}
function keyboard(e: KeyboardEvent) {
  const pts = points.value
  if (e.key === 'Escape') { selectedAt.value = null; return }
  if (!pts.length || !['Home', 'End', 'ArrowLeft', 'ArrowRight'].includes(e.key)) return
  e.preventDefault()
  const i = pts.findIndex(p => p.sample.sampled_at === selectedAt.value)
  const next = e.key === 'Home' ? 0 : e.key === 'End' || i < 0 ? pts.length - 1 : i + (e.key === 'ArrowRight' ? 1 : -1)
  selectedAt.value = pts[Math.max(0, Math.min(pts.length - 1, next))].sample.sampled_at
}
</script>

<style scoped>
.throughput { min-width: 0; }
header, .axis, footer { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
h3 { margin: 0; font-size: 16px; }
.metrics { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; margin: 16px 0 6px; }
.metrics span, .axis, footer { color: var(--c-text-dim); font-size: 12px; }
.metrics strong { display: block; font-size: clamp(19px, 2.2vw, 28px); font-variant-numeric: tabular-nums; }
.down { color: var(--c-primary); }
.up { color: var(--c-green); }
.plot { position: relative; height: clamp(130px, 18vw, 180px); touch-action: pan-y; cursor: crosshair; }
.plot:focus-visible { outline: 2px solid var(--c-primary); outline-offset: 2px; }
svg { display: block; width: 100%; height: 100%; }
.line, .guide, .grid { fill: none; vector-effect: non-scaling-stroke; }
.line { stroke: currentColor; stroke-width: 2; }
.point { fill: currentColor; }
.grid, .guide { stroke: var(--c-border); stroke-dasharray: 3 4; }
.guide { stroke: var(--c-text-faint); }
.empty { position: absolute; inset: 0; display: grid; place-items: center; color: var(--c-text-dim); font-size: 13px; }
.reading { box-sizing: border-box; position: absolute; top: 6px; display: grid; gap: 3px; width: min(164px, 100%);
  padding: 7px 12px; pointer-events: none; border: 1px solid var(--c-border-strong); border-radius: 8px;
  background: var(--c-card); box-shadow: var(--shadow-card); font: 12px/1.4 var(--mono); }
footer { margin-top: 12px; padding-top: 9px; border-top: 1px solid var(--c-border); }
</style>
