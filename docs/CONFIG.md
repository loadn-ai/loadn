# 配置参考（config.yaml）

> 数据根：`$LOADN_WEBUI_HOME/config.yaml`（默认 `~/.loadn-data/`）。
> 原则：**不存在的键用代码默认值**——升级不破坏既有配置；完整可运行样例见
> 仓库根 `config.yaml.example`。安全段全部 fail-closed：枚举笔误/非法值
> **拒绝启动**而非静默降级（`loadn_webui/config.py` 加载期校验）。

## 顶层段一览

| 段 | 用途 | 关键键 |
|---|---|---|
| `engines` | 可插拔执行引擎 | `default`（claude/loadn/opencode）、`no_compact` |
| `claude` | claude 引擎参数 | `effort`/`model`/`claude_bin` |
| `run` | 并发与事件 | `max_concurrent_turns`、`replay_max_events`、`events_retain_days` |
| `server` | 监听与认证 | `host`/`port`/`token`/`admin_token`/`extra_hosts`（非 127.0.0.1 强制 token）。**`token` 留空 ≠ 免认证**：`serve` 启动时机生 token 写 `var/server_token`（0600）并给 14 天宽限——宽限内未认证请求放行+限流告警，到期 401；人配 `token` 则立即强制认证。查看/轮换：`loadn-web token show` / `token rotate`（重启生效）。管理面写操作始终要求 admin 头（`admin_token` 留空=复用 `token`），**无宽限**；`extra_hosts` 为 Host 白名单追加（反代域名） |
| `mcp` | 全局 MCP servers | `servers`（.mcp.json 的 mcpServers 格式） |
| `titlegen` | 会话自动标题 | `enabled`（默认 true）/`api_base`/`api_key`/`model`——首条消息经小模型生成标题；`api_key` 空=未配置，静默跳过；手动改名不被覆盖。`resources.vlm_*` 留空时继承此处 |
| `resources` | 外部资源接入 | OCR/沙箱/CDP/代理/搜索/邮箱等端点与**非密**配置；密钥走保险库（内建资源键与自定义服务 `svc:<name>`，不落 yaml——启动时明文一次性迁入 vault 并清空 yaml 字段） |
| `notify` | 运维通知 | bark/serverchan/telegram + 事件开关（`events.on_error`/`on_scheduled`/`on_turn_done`） |
| `share` | 产物分享 | `base_url`（空=未启用） |
| `channels` | Telegram 双向对话渠道 | `telegram_enabled`/`telegram_allow`（chat_id 白名单，fail-closed：非白名单忽略+审计）；bot token 只进保险库。经管理面 `PUT /api/admin/channels` 写入并热生效（启停即起/停轮询线程） |
| `pricing` | 成本页价目 | `api`/`plan_credits`（覆盖即整表替换）、`usd_cny`（0=内置 7.1） |
| `security` | 安全平面（下节详表） | — |
| `plan` | 规划模式默认档 | `default_mode`（新会话初值：`0`=关 / `1`=一律先规划 / `2`=自动，默认 `2`；非这三值拒绝启动） |

> 认证补充：中间件在 `server.token` 为空时整站放行（含管理面），但 `serve` 启动即机生 token，运行中的服务不会停留在该态——「留空」的实际语义是上面的 14 天宽限，不是长期免认证。

## plan 段（规划模式）

```yaml
plan:
  default_mode: 2        # 0=关 | 1=一律先规划 | 2=自动（任务形态值得规划才进规划轮）
```

- 作用于**所有建会话入口**（Web / 调度 / webhook / 渠道都走 `workspace.create_session` 汇聚点，v0.7.88 未发版 main 起显式写入）；`POST /api/sessions` 的 `body.plan_mode` 可显式覆盖（含 `0`）。
- 2026-11-23 起默认 `2`（自动）：反转 rev22 的「默认关」——生产 289 个会话里 287 个从未开启，规划能力等于不存在。「沦为批准机器」的顾虑由自动档的判定精度与计划卡上的放弃/打回来化解，而不是默认不规划。
- **2026-12-07（v0.7.88 未发版，main）：会话头部的 📋 规划按钮已去掉**——用户拍板「规划按钮去掉，默认就应该是自动规划」。档位仍可经 `PATCH /api/sessions/{sid} {plan_mode}` / 建会话 `body.plan_mode` / 本配置键设置；存量 `plan_mode=0`（关）由 DB rev25 一次性归 2（生产当日 305 个会话，kv `plan_mode_rev25` 保证只跑一次）。
- 定时唤醒、审批码注回等**平台通知不参与规划判定**（`submit(no_plan=True)`），值守/巡检类会话不会被规划轮劫持。

## 自动续跑（会话开关，非 config.yaml 键）

- 会话级开关 `sessions.auto_continue`（会话头 ⟳ 按钮 / `PATCH /api/sessions/{sid} {"auto_continue": 1}`），默认关；手动发消息即清零连续计数。
- **判定主体=轻量模型**（2026-12-07，v0.7.88 未发版，main）：每轮回复结束后，`integrations/autocont.py` 读「用户任务 + 本轮回复尾部 + 上一轮续跑后的回复 + 清单未完成项 + 平台验收结果 + 已续次数」输出 `{continue, reason, next}`——判继续才投续跑消息（带判定理由与 next 指令）。模型通道复用 `titlegen`（火山方舟 OpenAI 兼容，同一个 `model` / `api_key`）；实测 1.4–4.8s/轮（doubao-seed mini，2026-12-07）。替换的是 rev18 的清单规则循环（todos 未完成就续 / 用户连催「继续」≥2 次接管）。
- 硬护栏只有**否决权**：连续上限 25（`engine.AUTO_CONT_MAX`）、空回复不判、判定期间用户发消息即接管、模型未配置/超时/输出不合规即停（宁可让用户说「继续」）。
- 环境变量 `LOADN_PROVIDER=fake` 的测试树不访问网络：判定器一律打桩（`monkeypatch autocont.judge`）。

## security 段（安全平面全量键）

> v0.6.5 起**全量显式可调**，追加语义 fail-closed：内置防护表永不因配置
> 清空。**宪法红线不可配置**：审计链（零开关）、审批确认码门本体、信任门、
> SSRF 私网段、skills 供应链锁、bash 解析失败=block。

### 执行沙箱

以上安全运维八键（sandbox/codemode_enabled/lsp_enabled/shared_readonly/
resource_bridges/approval_ttl_s/approval_enforce/egress_proxy_port）另有
WebUI 写入口：安全中心 `PUT /api/admin/security/ops`（局部键语义，与
本表 yaml 写同效）。生效时机：经此端点写入全部热生效——`sandbox` 档位
在**下一任务 spawn** 时生效（在跑任务沙箱已定型），其余立即生效；**手改
yaml** 则需重启服务（`egress_allow` 白名单除外，支持热重载）。

| 键 | 默认 | 说明 |
|---|---|---|
| `sandbox` | `off` | 档位枚举（非法值拒启）：`off` 直跑（诚实标注未隔离）/ `bwrap` Linux 原生档（探测 bwrap+user namespace，不可用 fail-closed 降 off+审计）/ `vm-bwrap` 桌面 VM 执行域（执行语义=bwrap）/ `seatbelt`·`appcontainer`·`remote` 占位档（降 off+审计） |
| `shared_readonly` | `[]` | 跨项目只读共享根（绝对路径列表）：ro-bind 同路径进沙箱 + `$LOADN_SHARED_RO` 指路；写权限永不开放 |
| `resource_bridges` | `[]` | 宿主机资源桥接（显式授权面）：每项 `{path: 绝对路径, mode: ro\|rw\|dev}`——ro/rw=目录或文件 bind，dev=设备节点（GPU render node 等）；rw=任务可写宿主该路径 |
| `off_tier_mcp_disallow` | `mcp__sandbox__sandbox_execute_*` 等三条 | 直跑档（`sandbox: off`）下禁用的 MCP 工具通配（写进会话 settings 的 deny——调用即权限拒绝回填改道，非面级隐藏）：容器执行 `execute_*` 与容器文件写两族在 off 档无合规用途（宿主有受权限引擎管辖的内建 Bash/Read/Write）。须为非空字符串列表，非法值拒绝启动；隔离档（bwrap）不受影响 |

### 出口管控（egress）

| 键 | 默认 | 说明 |
|---|---|---|
| `egress_mode` | `enforce` | 三态：`off`=全局放开（代理仍在路径上直通+审计，凭证仍走网关）/ `warn`=放行记告警 / `enforce`=白名单强制。**会话级覆盖链**：session `params.egress` > 此全局值 |
| `egress_on_deny` | `ask` | enforce 下未列域处理：`deny`=直接 403 / `ask`=自动弹审批卡（SSE 推送+挂起等裁决，批准即热放行） |
| `egress_ask_wait_s` | `120` | ask 挂起等待上限秒（**15-600**；超时/拒绝→403 带理由与 hint） |
| `egress_allow` | 出厂白名单¹ | 后缀匹配（`export.arxiv.org` 类子域一并覆盖）；支持 `config.yaml` 热重载免重启 |
| `egress_proxy_port` | `0` | 出口代理端口（0=随机绑定 lifespan 回写；生产可固定 8793） |
| `egress_grant_ttl_s` | `7200` | 审批式临时放行默认 TTL 秒（**300-86400**；钳制域在 egress_grants 常量） |

¹ 出厂含 api.anthropic.com / open.bigmodel.cn / pypi.org / registry.npmjs.org /
github.com / arxiv.org / 2captcha.com / opencode.ai / llm-gw.internal 等

### 权限与审批

| 键 | 默认 | 说明 |
|---|---|---|
| `hard_blocklist_l0` | `[]` | L0 红线追加正则（文本+AST 双拦；坏正则拒启）——**追加**不清空内置表 |
| `l0_extra_cmd_names` | `[]` | L0 追加危险命令名 |
| `net_cmds` | `["curl","wget"]` | 网络类命令白名单（收窄=漏拦其他下载器，放宽自担） |
| `glob_warn_patterns` | `[]` | glob 兜底 warn 形态追加（只 warn 不拦） |
| `sensitive_path_patterns` / `sensitive_abs_paths` | `[]` | 敏感路径黑名单追加（内置 vault/db/audit/.ssh/.aws 之外；Write/Edit/Bash 命中即拦） |
| `irreversible_tools` | 六类² | 不可逆工具确认码门（先网关告警） |
| `approval_enforce` | `enforce` | 确认码门终态（`warn` 仅迁移期） |
| `approval_ttl_s` | `600` | 审批卡 TTL 秒（**60-86400**；码一次性+过期 fail-closed） |

² mail/sms/wechat/pay/account_write/browser_export

### 检测与旁挂能力

| 键 | 默认 | 说明 |
|---|---|---|
| `canary_enabled` | `true` | 蜜罐布放+外渗检测（关=失去检测面，物理层仍在 egress enforce） |
| `ssrf_deny_hosts` | 平台通道域³ | 宿主中介抓取的禁入域（私网/回环/链路本地 IP 段**无条件**拦截，这里只补平台侧通道域） |
| `codemode_enabled` | `false` | P3-4 受限执行域（显式选择开启） |
| `lsp_enabled` | `false` | P3-3 LSP 诊断回注（懒启动语言 server 是显式选择） |

³ llm-gw.internal 等

## 环境变量

| 变量 | 作用 |
|---|---|
| `LOADN_WEBUI_HOME` | 平台数据根（config.yaml/db/vault/audit/workspace） |
| `LOADN_HOME` | 引擎数据根（sessions/transcript/memory） |
| `LOADN_SKILLS_EXTRA` | skill overlay 目录（私有 skill） |
| `LOADN_PROVIDER` | 引擎侧 provider 选择（`fake`=零 token 测试） |
| `LOADN_CLAUDE_BIN` | claude CLI 路径覆盖 |
| `LOADN_STEER_FILE` | 运行中插话队列文件（宿主写入，引擎轮询） |
| `LOADN_API_BASE` | `loadn-web` CLI 访问本机 API 的基址（缺省 `http://127.0.0.1:<server.port>`；CLI 侧审批/kill-all 等命令用） |
| `LOADN_MERMAID_CHROME` | mermaid 服务端预渲染用的浏览器可执行文件（未发版，main）；缺省在 PATH 与常见安装路径找 Chrome/Chromium/Edge，找不到即回退客户端脚本路线 |
| `LOADN_MERMAID_PRERENDER` | `0`/`off` 关闭 mermaid 服务端预渲染（测试树默认关）；缺省开 |

## 会话级参数覆盖（params）

`params.egress`（off/warn/enforce）、`params.sandbox`（off/bwrap/…）等
八个键支持**会话级覆盖**（PATCH `/api/sessions/{sid}` 的 `params` 段；
键集= model / effort / max_turns / timeout_s / stall_timeout_s /
rotate_input_tokens / egress / sandbox，缺省或 null=跟随 profile/全局），
优先级高于 `config.yaml` 全局值——用于单任务放开/收紧而不动全局；下一轮
生效，进行中 turn 不受影响。

### 宿主接管配方（运维任务 / 跨项目资源访问）

让某个会话「全面接管宿主机」的三件套（属性面板均可调）：

1. **`params.sandbox: off`**——本会话引擎直跑宿主（文件系统全可见，
   systemctl/journalctl 等运维命令可用）；权限引擎/审计/蜜罐仍然生效，
   只是去掉文件隔离。普通会话保持全局档位不受影响。
2. **`resource_bridges`**（全局，安全运维面可加）——比 off 更克制的
   选择：保持 bwrap 隔离，只把指定宿主路径同路径 bind 进沙箱：
   `{path: /data/code/other-project, mode: rw}`（rw=可写）、ro=只读、
   dev=设备节点。读写面精确到路径。
3. **`params.egress: off` + 白名单**——运维要访问本机服务/内网时放开
   本会话外联（代理仍在路径上：直通+审计+凭证网关不变）。
