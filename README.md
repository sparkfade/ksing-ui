# ksing-ui

AnyTLS 中控面板：纯官方 sing-box 裸核节点 + 集中配置下发 + v2ray api 流量统计 + 三级分流。

后端仅依赖 Python 3 标准库，前端 Vue 3 已预构建（`web/dist`），克隆即用。

## 架构

```
┌─────────────┐  长轮询下发(HTTPS+CA钉扎)  ┌──────────────┐
│  中控面板     │ ◀────────────────────── │  节点 VPS     │
│  server.py   │  ──────────────────────▶ │  sing-box裸核 │
│  (本仓库)     │   流量/心跳上报            │  + agent.py   │
└─────────────┘                          └──────────────┘
```

- 中控只做管理，不做代理
- 节点跑官方源码构建的 sing-box（仅多开 `with_v2ray_api` 官方构建开关）
- 配置变更 **秒级**下发到节点并自动重启生效（长轮询 + `sing-box check` 校验后切换）

## 功能

- **节点管理**：一键安装命令接入（脚本 sha256 + CA 指纹双校验）；在线/同步状态；按节点分配用户；双栈 / 仅 IPv4 / 纯 IPv6
- **三级分流**：全局规则 / 节点级（对该节点全体用户生效）/ 用户级（单独增删），出站为 Shadowsocks 节点池
- **证书管理**：节点 sing-box 原生 ACME(Let's Encrypt）自动申请续签；IPv4/IPv6 使用不同域名并分别校验 A/AAAA，IPv6 未就绪只暂停该族；也支持 IP 自签（selfip）与显式 unsafe
- **Cloudflare DNS**：CF Token 只存中控（接口只写不回显），节点上报 IP 后中控自动建 A/AAAA 记录并随 IP 变化更新；v4/v6 域名强制分离
- **流量统计**：节点记录实际传输量和实时速率；用户用量、订阅剩余额度和超额停用按节点倍率计算。
- **初始化流量统计**：升级到面板 v1.5.0、节点 Agent v1.8.0 后，可在「设置 → 流量统计维护」确认清零全部流量。旧账本原样备份为面板数据目录下的 `traffic-backup-*.json`（权限 `0600`），用户、节点、额度、订阅及配置保留。清零后丢弃旧账期的待上报批次，各节点从收到通知并成功采样时开始累计；旧 Agent 仍可上报心跳，但升级前不会再入账。正常升级不会自动清零。见[流量审计及已知限制](TRAFFIC_AUDIT.md)。
- **实时吞吐**：仪表盘展示最近 60 秒各节点实际上报的上下行速率之和（按上报间隔计算，不乘倍率）。鼠标悬停或手机点选可查看该次采样的时间和双向速率；聚焦后可用左右键逐点查看、Home/End 跳到首尾、Esc 关闭读数。图表每 2 秒刷新，同一秒保留最后一次汇总；刷新页面可继续查看面板内存中的历史。后台标签页暂停请求，节点超过 90 秒未上报则不计入当前速率。
- **订阅**：按用户生成 sing-box / mihomo(Clash) / v2rayN 三格式（UA 嗅探或 `?type=`）；管理员可修改客户端模板、订阅 host/路径和 UA 白名单
- **面板账号**：普通用户可用用户名或绑定邮箱，加同一个面板密码登录，只能查看自己的节点和订阅。管理员创建或编辑用户时可选填邮箱；用户可在「我的 → 账号设置」直接绑定、更换或解绑邮箱，也可修改面板密码。账号设置在桌面端右栏，手机端位于欢迎栏下方。邮箱不区分大小写、不可重复绑定；不发送验证码，也不支持邮箱验证码登录。未绑定邮箱的老账号仍可使用用户名登录。
- **广播与文档**：管理员可发布登录广播，并用 Markdown 编辑用户文档。后台预览与用户阅读页使用相同的渲染规则，支持表格对齐、任务列表、删除线和自动链接；代码块右上角可一键复制，保留缩进和换行。编辑器支持一键插入常用格式，以及源码和预览实时对照。

## 快速开始

### 1. 中控面板（一台机器）

```bash
curl -fsSL https://raw.githubusercontent.com/sparkfade/ksing-ui/main/install_panel.sh | sudo bash
# 或自定义端口: sudo bash install_panel.sh install 8080 9443
```

面板日常管理（升级/重启/状态/卸载，已安装时重复执行 install 会拒绝以防覆盖）:

```bash
bash /opt/ksing-ui/install_panel.sh upgrade    # 拉最新代码并重启 (--with-binaries 同时重构节点内核)
bash /opt/ksing-ui/install_panel.sh restart
bash /opt/ksing-ui/install_panel.sh status
bash /opt/ksing-ui/install_panel.sh uninstall  # [--purge 连数据一起删]
```

手动安装则：

```bash
git clone --depth 1 https://github.com/sparkfade/ksing-ui /opt/ksing-ui
mkdir -p /etc/ksing-ui
python3 /opt/ksing-ui/server.py --dir /etc/ksing-ui --listen 0.0.0.0 --port 8080
```

打开 `http://<IP>:8080`，首次访问设置管理员密码。

> 首次初始化前请把端口限制在本机或可信管理网络，设置管理员密码后再对外开放。公网部署请使用 HTTPS 反代，并阻止公网绕过反代直连明文端口。节点与面板共用面板端口；节点支持公开信任的证书或自签 CA + 指纹校验。不要在不可信网络使用明文 HTTP 安装节点。

### 2. 接入节点（每台 VPS)

面板 → 服务器节点 → 添加节点，只需填 **名称 / 端口 / 绑定域名**:

- **网络模式**：默认双栈（节点安装时自动检测 IPv4/IPv6）；也可选仅 IPv4 或纯 IPv6
- **Cloudflare 自动 DNS（推荐）**：在 设置 页配置 CF API Token（Zone.DNS Edit）后，节点开启「自动 DNS」即可——节点上报公网 IP，**中控**自动创建记录（Token 不出中控）。支持普通用户 Token 与账号级 Token（`cfat_`）：账号级 Token 校验时需同时填写可选 Account ID，DNS 记录操作本身不需要 Account ID：
  - 有 IPv4：绑定域名创建 A 记录（如 `hk1.example.com`）
  - 还有 IPv6：自动使用首段加 `-v6` 的独立域名创建 AAAA 记录（`hk1-v6.example.com`）
  - 严禁同一域名同时有 A 和 AAAA；同名冲突记录会被自动纠正
  - IP 变化自动更新（DDNS）；删除节点时自动清理记录
  - DNS 就绪以中控 CF 同步结果为准；本机递归解析超时/负缓存不会停用协议族。订阅只包含已就绪的族，双栈节点会拆成 IPv4/IPv6 两条
- **域名证书**：记录就绪后由节点 sing-box 原生 ACME(Let's Encrypt）自动申请续签，放行 80 端口供验证
- **IP 自签证书**：无域名时生成含 IPv4/IPv6 SAN 的自签证书，客户端需 allowInsecure
- **不安全模式**：需显式确认，自签假域名证书

提交后得到一键安装命令，在节点上以 root 执行即可（装 sing-box + agent + systemd，自动拉起并自动识别 v4/v6）。

### 3. 日常使用

- **出站节点**：导入 ss:// 链接（支持 `ss://base64(method:password)@host:port#name` 等格式）
- **分流规则**：切换「服务器节点视图」查看该节点的专属及共享规则，按从上到下的顺序匹配；上移/下移仅影响当前节点。未单独排序的节点继承「全部规则 · 基础顺序」，也可恢复继承。共享规则的内容和生效范围仍统一维护。只填动作和出站即匹配所选范围内的全部剩余流量；例如先设特定域名直连，再在下方设全部转发。节点和用户的「分流」抽屉同样支持不填匹配条件。
- **规则集**：内置 sing-geoip / sing-geosite / meta-rules-dat / cn-domain-list 等来源，`sbtool.py update` 全量下载，面板可搜索
- **用户**：点击用户名或所在行，在该行下方展开「用量与连接」。可切换本周期或历史累计，对照实际与计费的上行、下行和消耗。各节点也分别显示两套累计用量，不随额度重置。实际取节点原始字节；计费按上报时的倍率计算。v1.4.1 以前未按节点记录的计费单独列为「未归属节点的计费」，保留用户总额但不按当前倍率倒算。旧版本已重置、缺少周期实际流量起始值时，默认展示历史累计，下次重置后即可查看完整周期。详情每 10 秒刷新，并列出当前连接的节点。
- **Agent 自动更新（面板 v1.2.0，Agent v1.7.0）**：服务器节点默认开启，可在「服务器节点 → 编辑」按节点暂停。升级并重启面板后，在线 HTTPS 节点在下一次配置拉取时发现新 Agent，即使节点配置没变也会更新；离线节点重连后会检查。节点列表显示运行版本、目标版本或更新错误。已具备 SHA-256 自更新功能的旧 HTTPS Agent 可直接接收本版。HTTP 节点不会自动安装代码，需先将连接迁移到可信 HTTPS。
- **配置自动同步**：在面板保存用户、分流或节点配置后，无需逐台执行部署命令。Agent 只在配置变化时校验并应用，新配置校验未通过则继续使用原配置。暂停 Agent 更新不影响这条通道；Agent 自更新本身也不更换 sing-box 内核。
- **用户状态**：后台用户列表每 5 秒刷新。「在线」表示至少一个已分配节点上有该用户尚未关闭的连接，即使暂时没有流量；全部断开后，下次节点上报显示「离线」。手动禁用、到期、计费用量耗尽优先于在线状态，优先级依次为「禁用 → 到期 → 耗尽」。节点失联后，最后的快照会在 `max(30 秒, 2 × 心跳间隔 + 10 秒)` 后失效。需 Agent 1.6.0 及支持 `api connection list` 的配套 sing-box 1.14.3；未上报连接的旧节点不计入在线。升级面板后 HTTPS Agent 会自更新，HTTP 部署需手动更新 Agent。
- **用户实时速率与客户端 IP**：面板 v1.6.0 / Agent v1.9.0 起，管理员可在用户列表查看各已连接节点上下行速度之和，展开后可看每个节点的速率和连接来源 IP。速率是两次实际采样之间的平均值，不乘计费倍率，也不用重试的账本批次推算；未就绪显示「—」，部分节点没有样本时明确标注。客户端 IP 是节点看到的 IPv4/IPv6 来源（经过 NAT 或中转时可能是其出口地址），每用户每节点最多显示 16 个，只有 HTTPS Agent 上报。客户端 IP 只存面板内存，不写入磁盘或历史日志，只通过管理员详情接口返回。
- **流量倍率（v1.1.0）**：在「服务器节点 → 添加 / 编辑 → 流量倍率」设置，范围 `0.01–100`，最多两位小数。新旧节点默认 `1.0x`；`2.0x` 节点上传 40 GB、下载 60 GB，用户计费为 80 + 120 = **200 GB**，节点实际流量仍是 **100 GB**。非标准倍率会标在用户节点链接及订阅名称中。面板按每次新上报的增量计费，修改倍率不会重算历史；无需升级节点 Agent。手动或按月重置仅清零本周期用户用量。
- **证书页**：所有节点证书状态一览（过期时间/剩余天数/签发者）
- **广播与文档**：在后台「广播与文档」发布或撤下广播。普通用户登录时弹出，3 秒后可「关闭」或对当前版本「不再提示」。广播内容更新后再次提示，已登录用户会自动刷新；文档保存后可在用户面板顶部「文档」阅读。

### 4. 订阅与节点默认配置

- **设置 → 订阅默认模板**：sing-box 用 JSON 编辑，mihomo 用 YAML 编辑；可加载或恢复项目内置模板。保留顶层 `outbounds`（sing-box）或 `proxies`（mihomo）列表中的 `${KSING_NODES}`，它会被替换为该用户可见的节点。分组成员列表可用 `${KSING_ALL_TAGS}`（全部节点，含状态条目）或 `${KSING_REAL_TAGS}`（仅可用节点）。无可用节点时继续下发内置状态配置；v2rayN 链接不受模板影响。保存检查格式和占位符，不代替客户端内核的兼容性检查。mihomo 注释和缩进不会保留。
- **设置 → 节点默认配置**：Padding 一行一项，留空用内置方案；TCP 保活为秒，`0` 用核心默认值。修改会随节点配置下发，由节点执行 `sing-box check` 后应用。Agent 心跳为状态及流量上报间隔（5–60 秒，默认 10）；新版本 Agent 会在拉取时更新间隔，不需重启 sing-box。旧 Agent 需先升级（通过 HTTPS 自更新，或手动升级）。
- **设置 → 订阅发布 → User-Agent 白名单**：每行一个 UA，不区分大小写。默认精确匹配，如 `MyClient/1.0`；可用末尾 `*` 做前缀匹配，如 `mihomo/*`。留空不限制；启用后缺失或不匹配的 UA 与无效令牌一样返回空白 `404`，不说明拒绝原因。只限制订阅链接，不影响面板或 Agent 接口。UA 可被客户端自行设置，不能代替订阅令牌；反代应保留 UA 且不要缓存订阅响应。

## CLI（可选）

面板数据层的全部能力也有命令行（`sbtool.py`):

```bash
python3 sbtool.py --dir /etc/ksing-ui user add alice          # 加用户
python3 sbtool.py --dir /etc/ksing-ui srv add hk --port 443 --domain hk4.example.com --domain6 hk6.example.com --traffic-multiplier 2.0  # 2.0x 双栈节点
python3 sbtool.py --dir /etc/ksing-ui srv add v6 --port 443 --ip-mode ipv6 --domain6 hk6.example.com        # 纯 IPv6 节点
python3 sbtool.py --dir /etc/ksing-ui node import 'ss://...'  # 导入 SS 出站
python3 sbtool.py --dir /etc/ksing-ui route add --suffix .cn --to direct
python3 sbtool.py --dir /etc/ksing-ui update                  # 下载全部规则集
python3 sbtool.py --dir /etc/ksing-ui search geoip cn         # 查规则集
```

## 目录

| 文件 | 说明 |
|---|---|
| `server.py` | 面板后端（管理 API + agent HTTPS 下发通道） |
| `sbtool.py` | 数据层/CLI（用户、出站、规则、节点配置生成、流量记账） |
| `agent.py` | 节点侧 agent（长轮询拉配置、校验重启、gRPC 流量上报） |
| `install_panel.sh` | 中控一键安装 |
| `install_node.sh` | 节点一键安装（由面板下发，静态无占位符） |
| `tools/build_node_binary.sh` | 构建节点用 sing-box（官方源码 + with_v2ray_api) |
| `web/` | 前端（Vue 3 + Vite,`web/dist` 已预构建） |

## 开发

```bash
# 前端改动后重新构建
cd web && npm install && npm run build && cd ..

# 后端回归测试（含本地 HTTP 测试）
python3 -m unittest discover -s tests -v

# 本地起面板（开发）
python3 server.py --dir ./sbdata --listen 127.0.0.1 --port 8080
```

## 安全说明

- 节点安装令牌一次性使用，激活后换成永久节点 token；面板只存哈希，重置后旧 token 立即失效
- agent 通道与面板共用监听地址；HTTPS 部署时使用自签 CA + 证书钉扎，安装命令还校验脚本哈希
- 数据目录（含全部密码/凭据）权限 600/700，请做好备份
- 面板 HTTP 明文仅限可信网络；公网部署务必加 TLS 反代
- 防御性源码审查结果、已修复问题与部署建议见 [SECURITY_REVIEW.md](SECURITY_REVIEW.md)。本次更新后普通用户的旧面板会话需要重新登录，订阅链接不受影响。
