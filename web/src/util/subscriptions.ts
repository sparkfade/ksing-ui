import type { SubUrls } from '@/types'

const formats = [
  { key: 'v2ray', label: 'v2rayN/通用' },
  { key: 'singbox', label: 'sing-box' },
  { key: 'clash', label: 'mihomo·Clash' },
] as const

export function subscriptionEntries(user?: { sub_url: string; sub_urls?: SubUrls }) {
  return formats.flatMap(({ key, label }) => {
    const url = user?.sub_urls?.[key] || (key === 'v2ray' ? user?.sub_url : '')
    return url ? [{ key, label, url }] : []
  })
}
