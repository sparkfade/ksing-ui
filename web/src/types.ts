export interface NodeInfo {
  type?: 'anytls'
  server: string
  server_port: number
  method?: string
  password: string
  udp_over_tcp?: boolean
  plugin?: string
  plugin_opts?: string
  sni?: string
  insecure?: boolean
}

export interface TrafficStat {
  up: number
  down: number
}

export interface SubUrls {
  singbox?: string
  clash?: string
  v2ray?: string
}

export interface UserInfo {
  name: string
  email: string
  enable: boolean
  password: string
  token: string
  note: string
  created_at: number
  has_panel_password: boolean
  link: string
  links?: string[]
  sub_url: string
  sub_urls?: SubUrls
  traffic?: TrafficStat
  servers?: string[]
  assigned_servers?: string[]
  active?: boolean
  traffic_limit?: number
  expire_at?: number
  reset_day?: number
}

export type UserStatus = 'online' | 'offline' | 'expired' | 'exhausted' | 'disabled'
export interface UserLiveStatus {
  status: UserStatus
  traffic: TrafficStat
  rate: TrafficStat | null
  rate_partial: boolean
}
export type ListedUser = UserInfo & UserLiveStatus
export interface UserUsage {
  name: string
  status: UserStatus
  as_of: number
  traffic: TrafficStat
  lifetime: TrafficStat
  actual: TrafficStat | null
  actual_lifetime: TrafficStat
  traffic_limit: number
  reset_day: number
  expire_at: number
  since: number
  connected: { sid: string; name: string; at: number; rate: TrafficStat | null; client_ips: string[] }[]
  nodes: (TrafficStat & { sid: string; name: string; billed: TrafficStat | null; billing_partial: boolean })[]
  unattributed_billing: TrafficStat
}

export interface FamilyStatus {
  enabled: boolean
  active: boolean
  reported_ip: string
  domain: string
  error: string
  address: string
  dns_check?: 'ok' | 'nodata' | 'error' | 'stale' | 'cf-synced' | ''
  checked_at?: number
}

export interface DnsSyncState {
  state: 'ok' | 'pending' | 'fail' | 'off' | ''
  name?: string
  ip?: string
  error?: string
  at?: number
  detail?: string
}

export interface ServerItem {
  sid: string
  name: string
  port: number
  reported_ip: string
  domain6: string
  ip_mode: 'dual' | 'ipv4' | 'ipv6'
  dns_managed?: boolean
  dns_sync?: { ipv4?: DnsSyncState; ipv6?: DnsSyncState }
  reported_ipv4: string
  reported_ipv6: string
  ip_status?: { ipv4: FamilyStatus; ipv6: FamilyStatus }
  users: string[]
  users_mode: 'all' | 'selected' | 'none'
  note: string
  enabled: boolean
  created_at: number
  last_seen: number
  online: boolean
  agent_version: string
  agent_target_version: string
  agent_auto_update: boolean
  agent_update_https: boolean | null
  agent_update_error: string
  last_error: string
  sb_running?: boolean | null
  applied_hash: string
  desired_hash: string
  synced: boolean
  traffic_multiplier: number
  traffic?: TrafficStat
  domain: string
  cert_mode: '' | 'acme' | 'selfip' | 'unsafe'
  self_cert_domain?: string
  self_cert_status?: '' | 'ready' | 'failed'
  self_cert_error?: string
  self_cert_dns?: string[]
  self_cert_fetched_serial?: string
  self_cert_fetched_sans?: string[]
  self_cert_pin?: string
  self_cert_at?: number
  acme_email: string
  cert_not_after: number
  cert_issuer: string
}

export interface ServerCreated {
  sid: string
  token: string
  install_command: string
}

export interface ServerConfigPreview {
  hash: string
  config: Record<string, unknown>
  rulesets: Array<{ tag: string }>
}

export interface RateStat {
  rate_up: number
  rate_down: number
  sampled_at: number
}

export interface ThroughputSnapshot {
  as_of: number
  last_sample_at: number
  total: RateStat
  servers: Record<string, RateStat>
  history: RateStat[]
}

export interface TrafficData {
  users: Record<string, TrafficStat>
  servers: Record<string, TrafficStat & { users?: Record<string, TrafficStat> }>
  rates?: {
    total: RateStat
    servers: Record<string, RateStat>
  }
}

export interface SystemInfo {
  cpu: number
  mem: { total: number; used: number; percent: number }
  disk: { total: number; used: number; percent: number }
  load: [number, number, number]
  uptime: number
}

export interface CertItem {
  sid: string
  name: string
  domain: string
  domain6: string
  ip_status?: { ipv4: FamilyStatus; ipv6: FamilyStatus }
  cert_mode: '' | 'acme' | 'selfip' | 'unsafe'
  self_cert_domain?: string
  self_cert_status?: '' | 'ready' | 'failed'
  self_cert_error?: string
  self_cert_dns?: string[]
  self_cert_fetched_serial?: string
  self_cert_fetched_sans?: string[]
  self_cert_pin?: string
  self_cert_at?: number
  issuer: string
  not_after: number
  days_left: number | null
  status: 'pending' | 'ok' | 'expiring' | 'expired'
  online: boolean
}

export interface RouteRule {
  rule_set?: string[]
  domain?: string[]
  domain_suffix?: string[]
  domain_keyword?: string[]
  domain_regex?: string[]
  ip_cidr?: string[]
  port?: number[]
  users?: string[]
  nodes?: string[]
  action: 'route' | 'reject'
  outbound?: string
  dns?: string
}

export interface RoutesData {
  rules: RouteRule[]
  rule_versions: string[]
  node_orders: Record<string, number[]>
  order_version: string
  final: string | null
  user_final: Record<string, string>
  effective_final: string
}

export interface StatusData {
  counts: { users: number; nodes: number; servers: number; servers_online: number; rules: number; rulesets: number }
  server: { host: string; sni: string; panel_port: number }
}

export interface RulesetItem {
  tag: string
  source: string
  url: string
  path: string
  downloaded?: boolean
}

export interface RulesetSource {
  key: string
  desc: string
  optional: boolean
}

export interface Settings {
  final: string
  host: string
  sni: string
  private_action: string
  auto_detect_interface: boolean
  log_level: string
  panel_listen: string
  panel_port: number
  sub_host: string
  sub_path: string
  sub_port?: number
  sub_user_agents: string[]
  node_padding_scheme: string[]
  default_node_padding_scheme: string[]
  node_tcp_keep_alive: number
  node_tcp_keep_alive_interval: number
  node_heartbeat_interval: number
  access_log_enabled: boolean
  access_log_retention_days: number
  cf_token_set?: boolean
  cf_account_id?: string
  cf_zone_id?: string
  admin_user: string
}

export interface MeInfo extends UserInfo {
  exit: string
  my_rules: number
  server_port: number
  sni: string
}

export interface Announcement {
  version: string
  content: string
}

export interface DocSummary {
  id: string
  title: string
}

export interface PanelDoc extends DocSummary {
  markdown: string
}

export const SS_METHODS = [
  '2022-blake3-aes-128-gcm',
  '2022-blake3-aes-256-gcm',
  '2022-blake3-chacha20-poly1305',
  'none',
  'aes-128-gcm',
  'aes-192-gcm',
  'aes-256-gcm',
  'chacha20-ietf-poly1305',
  'xchacha20-ietf-poly1305',
  'aes-128-ctr',
  'aes-192-ctr',
  'aes-256-ctr',
  'aes-128-cfb',
  'aes-192-cfb',
  'aes-256-cfb',
  'rc4-md5',
  'chacha20-ietf',
  'xchacha20',
]

export const LOG_LEVELS = ['trace', 'debug', 'info', 'warn', 'error', 'fatal', 'panic']
