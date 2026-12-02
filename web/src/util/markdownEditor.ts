export const MARKDOWN_FORMATS = [
  { id: 'heading', label: '标题' },
  { id: 'bold', label: '粗体' },
  { id: 'italic', label: '斜体' },
  { id: 'quote', label: '引用' },
  { id: 'bullet', label: '无序列表' },
  { id: 'numbered', label: '编号列表' },
  { id: 'inlineCode', label: '行内代码' },
  { id: 'codeBlock', label: '代码块' },
  { id: 'link', label: '链接' },
  { id: 'image', label: '图片' },
  { id: 'table', label: '表格' },
  { id: 'divider', label: '分隔线' },
] as const

export type MarkdownFormat = typeof MARKDOWN_FORMATS[number]['id']

export function formatMarkdown(source: string, start: number, end: number, format: MarkdownFormat) {
  const selected = source.slice(start, end)
  function edit(from: number, to: number, text: string, focusStart: number, focusEnd: number) {
    return { from, to, text, selectionStart: from + focusStart, selectionEnd: from + focusEnd }
  }

  function wrap(before: string, content: string, after: string) {
    return edit(start, end, before + content + after, before.length, before.length + content.length)
  }

  function insertBlock(text: string, focusStart: number, focusEnd: number, from = start, to = end) {
    const left = source.slice(0, from)
    const right = source.slice(to)
    const prefix = !left || left.endsWith('\n\n') ? '' : left.endsWith('\n') ? '\n' : '\n\n'
    const suffix = !right ? '\n' : right.startsWith('\n\n') ? '' : right.startsWith('\n') ? '\n' : '\n\n'
    return edit(from, to, prefix + text + suffix, prefix.length + focusStart, prefix.length + focusEnd)
  }

  if (format === 'bold') return wrap('**', selected || '粗体文字', '**')
  if (format === 'italic') return wrap('*', selected || '斜体文字', '*')

  if (format === 'heading' || format === 'quote' || format === 'bullet' || format === 'numbered') {
    const from = start === 0 ? 0 : source.lastIndexOf('\n', start - 1) + 1
    const until = source.indexOf('\n', end > start && source[end - 1] === '\n' ? end - 1 : end)
    const to = until === -1 ? source.length : until
    const placeholders = { heading: '章节标题', quote: '引用内容', bullet: '列表项目', numbered: '列表项目' }
    const lines = (source.slice(from, to) || placeholders[format]).split('\n')
    const prefix = (i: number) => format === 'heading' ? '## ' : format === 'quote' ? '> ' : format === 'bullet' ? '- ' : `${i + 1}. `
    const text = lines.map((line, i) => line ? prefix(i) + line : '').join('\n')
    return edit(from, to, text, lines[0] ? prefix(0).length : 0, text.length)
  }

  if (format === 'inlineCode' || format === 'codeBlock') {
    const content = selected || '代码内容'
    const maxRun = Math.max(0, ...Array.from(content.matchAll(/`+/g), (run) => run[0].length))
    if (format === 'inlineCode') {
      const marker = '`'.repeat(maxRun + 1)
      const pad = /^[` ]|[` ]$/.test(content) ? ' ' : ''
      return edit(start, end, marker + pad + content + pad + marker,
        marker.length + pad.length, marker.length + pad.length + content.length)
    }
    const fence = '`'.repeat(Math.max(3, maxRun + 1))
    return insertBlock(`${fence}\n${content}\n${fence}`, fence.length + 1, fence.length + 1 + content.length)
  }

  if (format === 'link' || format === 'image') {
    const image = format === 'image'
    const picked = selected.trim()
    const isUrl = (image ? /^https:\/\/[^\s<>()]+$/i : /^https?:\/\/[^\s<>()]+$/i).test(picked)
    const url = isUrl ? picked : `https://example.com/${image ? 'image.png' : ''}`
    const label = (isUrl || !picked ? (image ? '图片说明' : '链接文字') : picked)
      .replace(/\n+/g, ' ').replace(/[\\[\]]/g, '\\$&')
    const open = image ? '![' : '['
    const text = `${open}${label}](${url})`
    const focusStart = isUrl ? open.length : open.length + label.length + 2
    return edit(start, end, text, focusStart, focusStart + (isUrl ? label.length : url.length))
  }

  if (format === 'table') {
    const column = (selected.trim() || '列 1').replace(/\n+/g, ' ').replace(/\|/g, '\\|')
    return insertBlock(`| ${column} | 列 2 |\n| --- | --- |\n| 内容 | 内容 |`, 2, 2 + column.length)
  }

  return insertBlock('---', 3, 3, end, end)
}
