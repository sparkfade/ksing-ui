import type { RouteRule } from '@/types'

export const DNS_OPTIONS = [
  { label: '无', value: '' },
  { label: 'remote (1.1.1.1)', value: 'remote' },
  { label: 'remote-us (8.8.8.8)', value: 'remote-us' },
]

export function ruleForm(rule?: Partial<RouteRule>) {
  return {
    rule_set: [...(rule?.rule_set ?? [])],
    domain: rule?.domain?.join(', ') ?? '',
    domain_suffix: rule?.domain_suffix?.join(', ') ?? '',
    domain_keyword: rule?.domain_keyword?.join(', ') ?? '',
    domain_regex: rule?.domain_regex?.join('\n') ?? '',
    ip_cidr: rule?.ip_cidr?.join(', ') ?? '',
    port: rule?.port?.join(', ') ?? '',
    users: [...(rule?.users ?? [])],
    nodes: [...(rule?.nodes ?? [])],
    action: rule?.action === 'reject' ? 'reject' as const : 'route' as const,
    outbound: rule?.outbound ?? 'direct',
    dns: rule?.dns ?? '',
  }
}

function splitList(text: string, separator = /[,，\n]/): string[] {
  return text.split(separator).map((s) => s.trim()).filter(Boolean)
}

export function routeRuleBody(form: ReturnType<typeof ruleForm>): RouteRule {
  const matches: Partial<RouteRule> = {}
  if (form.rule_set.length) matches.rule_set = form.rule_set
  for (const k of ['domain', 'domain_suffix', 'domain_keyword', 'domain_regex', 'ip_cidr'] as const) {
    const vals = splitList(form[k], k === 'domain_regex' ? /\r?\n/ : undefined)
    if (vals.length) matches[k] = vals
  }
  const ports = splitList(form.port)
  if (ports.length) {
    if (ports.some((p) => !/^[0-9]{1,5}$/.test(p) || Number(p) < 1 || Number(p) > 65535)) {
      throw new Error('端口格式错误')
    }
    matches.port = ports.map(Number)
  }
  if (!Object.keys(matches).length) {
    throw new Error('至少需要一个匹配条件（规则集/域名/IP/端口）')
  }
  return {
    ...matches,
    action: form.action,
    ...(form.users.length ? { users: form.users } : {}),
    ...(form.nodes.length ? { nodes: form.nodes } : {}),
    ...(form.action === 'route' ? { outbound: form.outbound } : {}),
    ...(form.dns ? { dns: form.dns } : {}),
  }
}

export function condText(r: RouteRule): string[] {
  const out: string[] = []
  const push = (label: string, vals?: Array<string | number>) => {
    if (vals?.length) out.push(`${label}: ${vals.join(', ')}`)
  }
  push('domain', r.domain)
  push('suffix', r.domain_suffix)
  push('keyword', r.domain_keyword)
  push('regex', r.domain_regex)
  push('ip', r.ip_cidr)
  push('port', r.port)
  return out
}
