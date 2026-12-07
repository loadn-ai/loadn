# 架构总览

> 面向首次进入仓库的贡献者。读完应能回答：代码在哪、进程怎么跑、数据在哪、
> 安全机制各自守哪一层。细节契约见文末索引。

## 三个平面

```
┌────────────────────────── 控制域（平台）──────────────────────────┐
│  loadn_webui（FastAPI, :8792）          ui/（React SPA）          │
│  · 会话/turn/调度/成本/分享/组织/规划 API  · TokenGate + 管理中心  │
│  · 验收 gate/自动续跑/W0-W6 安全栈（见下）· 安全中心/流量/成本面板 │
└───────┬──────────────────────────────────────────────────────────┘
        │ spawn 子进程（stream-json 契约，docs/PROTOCOL.md v1；
        │   或 P2-1 daemon：UDS attach 挂起存活引擎——断连重连续作）
┌───────▼────────────────── 执行域（引擎）──────────────────────────┐
│  claude CLI │ loadn CLI │ opencode CLI │ （第三方经 entry point） │
│  沙箱档 bwrap 下：文件系统白名单挂载 + unshare-net 物理断网         │
│  （桌面形态 vm-bwrap 同语义；默认档 off=直跑，未隔离，如实标注）   │
│  唯一网络出口 = 出口代理（uds socket + 沙箱内 socat 桥）            │
└───────┬──────────────────────────────────────────────────────────┘
        │ 出口代理注入真凭证（控制域读 vault）；三态 off/warn/enforce
        │   + 拦截弹卡确认（默认 ask）+ 会话级 params.egress 任务放开
┌───────▼────────────── 上游 ───────────────────────────────────────┐
│  LLM 网关（虚拟域 llm-gw.internal） / 白名单公网域（pypi/npm/…）   │
└──────────────────────────────────────────────────────────────────┘
```

**核心解耦**：平台与引擎只有一条缝——子进程 argv + NDJSON 事件流。任何
能说 stream-json 方言的可执行文件都能当一个引擎（挂载方式见
docs/EXTENDING.md）。平台不 import 引擎内部，引擎不知道平台存在
（`tests/test_architecture.py` 铁律测试锁这条边界）。

## 仓库地图

```text
loadn/          引擎（可独立 pip install，单依赖 httpx）
  cli/          命令行入口 + stream-json 发射器（方言真源）
  core/         AgentCore 主循环、compaction、subagents、hooks、ext 扩展协议
  tools/        Bash/Read/Write/Edit/… + InteractiveShell(pty) + MCP 动态
  providers/    Anthropic 形 SSE / OpenAI 兼容 / fake（零 token 测试）
  mcp/ protocol/ persistence/ prompts/ supervisor/ transport/
                MCP 客户端 / 事件清单 / 会话持久化 / 提示词模板资源 /
                后台进程托管 / UDS daemon
loadn_webui/    平台（FastAPI）
  api/          app.py 装配+W0 中间件；sse.py 事件流；routes/ 按域拆包 22 个文件
                （sessions/turns/schedules/approvals/org/memory/models/consolidate/
                routines/channels_admin/target_policy_admin/auth … + _common 横切件，
                __init__ 聚合 router——加端点进对应域文件即可）
  engines/      引擎适配器（claude / loadn / opencode + base：EngineSpec 契约）
  security/     安全平面域包：sandbox（bwrap 挂载矩阵）/egress_proxy（出口
                代理+凭证网关）/policy（L0 红线+审批门+文件快照回滚+规划轮
                只读门）/vault（AES-GCM 凭证库）/audit（哈希链账本）/approve
                （确认码门）/canary（蜜罐）/net_policy（URL 凭证脱敏+私网 IP
                +DNS 重绑定防护）/egress_grants（审批式临时出网授权）/skill_scan
                （供应链锁）/target_policy（按目标系统的三档策略）/userauth
                （多用户账号：pbkdf2 + cookie 会话，属主隔离）
  integrations/ 外部能力域包：resources（OCR/VLM/搜索等端点）/notify（运维
                通知）/channels（Telegram 双向渠道）/pricing/share/titlegen/
                skillhub/skill_zh/mcp_admin/browser_mcp/codemode_mcp/lsp_host/subtask
  exporter/     产物导出（md → html / docx）；mermaid_svg = ```mermaid 块服务端
                headless Chrome 预渲染成 SVG 内嵌（未发版，main；渲染器不可用
                回退 mmd-boot.js 客户端路线）
  engine.py     turn 生命周期：spawn/消费/记账/中断恢复/收养 + 平台验收 gate
                （_run_verify）+ 自动续跑（_maybe_auto_continue）
  scheduler.py  定时唤醒：目标对账式提示词/【等待用户裁决】自动暂停/值守兜底
                （连续超短回复达限即暂停+通知）/done job 回收
  org.py profile.py params.py workspace.py   数字员工 / 角色档案 / 会话级
                参数覆盖 / 工作区物化（宪法链、.mcp.json、settings、脚手架）
  db.py config.py cli.py   SQLite（schema_rev 迁移）/ 配置模型 / loadn-web CLI
  ops.py        R7 发布系统（release/upgrade/rollback；版本单一真源校验门）
  backup.py     R8 数据备份（手动或 cron 调用：run/list/verify/restore）
  init_cmd.py   R9 安装向导（loadn init）
release/        loadn-ops wrapper（current 坏了自动回落 previous）+ nginx 示例
desktop/        桌面产品形态（Tauri 壳 + Debian rootfs 双产物：
                WSL2 import tar / mac VZ ext4——整 Linux VM 内跑执行域）
ui/             React SPA（管理中心：Skills/工具/定时/成本/流量/安全）
profiles/       角色档案（registry.yaml + <name>.md：engine/skills/模型组合/
                按角色禁用内建工具）
prompts/        工作区模板（CLAUDE.md 等）
（skill 包不随仓库分发——装在数据根 skills/ 与 $LOADN_HOME/skills/，项目级
  .agents|.claude|.loadn/skills 四根须过信任门；私有 skill 走
  $LOADN_SKILLS_EXTRA overlay，见 docs/EXTENDING.md §3）
evals/          场景发布门（ScriptedProvider 零 token 全链，10 场景）
examples/       扩展示例 ×10（loadn.ext：工具替换/权限门/自定义 provider）
scripts/        mutate.py 突变 runner / maturity.py 记分卡 / check_models.py /
                reap_dev_servers.py（泄漏 dev server 回收）
docs/           PROTOCOL / RELEASE / ATTACK_SURFACE / CONFIG / KNOWN-ISSUES /
                compat / adr / 本文 / EXTENDING
tests/          单元+集成+e2e+契约+架构铁律（test_architecture.py）+安全对抗
                用例（security/）；结构与质量门见 tests/TEST-PLAN.md
```

## 数据布局（代码与数据彻底分离）

```
源码仓（开发）          发布实例（生产）                数据根（用户）
/data/…/loadn    →    /opt/loadn/releases/vX.Y.Z/   ~/.loadn-data/
git tag 驱动           current -> vN（原子符号链）     config.yaml
release build 出       每 release 自带 venv           var/loadn.db（会话/turn）
                       wheelhouse 离线依赖             var/vault.enc + .vault_key
                                                      var/audit.db（哈希链）
                                                      workspace/<sid>/tasks/<NN>-*/
                                                        （项目子任务私有目录：
                                                        进度/笔记/产物隔离，
                                                        项目根宪法祖先链继承，
                                                        共享 inputs/ 只读）
                                                      run/（锁/KILL_ALL/egress.sock）
```

升级/回滚 = 换 current 指针（ops.py，含 preflight/DB 备份/等 idle/
自动回滚）。数据根零迁移——这是「升级不碰用户数据」的结构保证。
数据根里还有 `var/server_token`（机生 API token，0600，14 天宽限计时基准）、
`var/backups/`（升级前 DB 备份 `db-pre-<目标>.db`，保留 3 份）、
`skills/`（数据根 skill overlay 首启即建）。
env：`LOADN_WEBUI_HOME`（平台数据根，缺省 `~/.loadn-data`）、`LOADN_HOME`
（引擎数据根）、`LOADN_SKILLS_EXTRA`（skill overlay 目录）。

## 安全栈一览（哪个文件守哪层）

| 层 | 机制 | 锚点文件 |
|---|---|---|
| W0 | token 认证（机生 token 14 天宽限 / 人配 token 立即强制）+ 多用户账号密码（pbkdf2 + httpOnly cookie 会话，数据按属主隔离）+ Host 白名单 + 管理面双头 + SSE ticket | api/app.py security/userauth.py |
| W1 | 确定性策略：L0 红线 / bashlex AST 出口域 / Bash 权限 AST 拆解（复合命令逐段判定、最严者胜）/ 确认码审批门（受控命令集注册表 `R_GATED_COMMANDS` 单一真源）/ 按目标系统的 allow·ask·never 三档 | policy.py approve.py target_policy.py loadn/bash_policy.py |
| W2 | bwrap 文件系统沙箱 + unshare-net（唯一出口=代理 uds）；跨平台为**统一档位枚举** `SANDBOX_TIERS = off / bwrap / vm-bwrap / seatbelt / appcontainer / remote`（config.yaml `security.sandbox`，非法值拒启）——`vm-bwrap` 执行语义=bwrap（桌面形态整 Linux VM 内跑完整执行域，见 desktop/）；seatbelt/appcontainer/remote 为占位档，**fail-closed 降级 off 并审计**（`sandbox_tier` 账本行 + snapshot `direct-fallback` 遥测 + /api/health `sandbox.{requested,effective,reason}` 三态） | sandbox.py config.py |
| W3 | 凭证 AES-GCM 库 + spawn env 白名单 | vault.py |
| W4 | 供应链扫描（skill 安装八类检查 + MCP 哈希锁） | skill_scan.py |
| W5 | 出口代理三态（off=直通审计/warn=放行告警/enforce=白名单；拦截默认弹卡确认，403 带 agent 可读指引）+ 会话级 params.egress 任务放开 + 白名单热重载 + DNS 重绑定防护 + 审批式临时授权（重启即清）+ LLM 凭证网关注入（真 token 不进沙箱）+ 蜜罐 | egress_proxy.py egress_grants.py net_policy.py canary.py |
| W6 | 哈希链审计账本（链头日锚点）+ 文件快照回滚（写前快照）+ kill switch（会话级/全局 kill-all） | audit.py policy.py |

设计原则：**策略在模型之外**——所有红线是确定性代码，不依赖模型听话；
fail-closed（探测不到组件就降级到更严的一档并审计）。

## 进程与恢复模型

- turn = 平台 spawn 的引擎子进程；正常结束消费 `result` 事件记账。turn
  完成后平台在工作区以独立进程组执行会话配置的验收命令（≤5 条，退出码
  即裁决；`engine.py` `_run_verify`），结果随 turn 终态落库
  `turns.verify_json`——「Done = 验收绿，不是 agent 停止」。
- 服务重启：沙箱 turn 因 `--die-with-parent` 随之终止（不留无监管沙箱），
  重启后 `recover_after_restart` 按「pid 活→收养 / 有 result→补记账 /
  否则 interrupted（可续跑）」分派。
- 中断续跑：引擎 transcript 按完整交互落盘，会话行记录
  `claude_session_id`，下一条消息走 `--resume`。

## 平台运行时机制（控制域，均在 `loadn_webui/`）

- **调度** `scheduler.py`：定时唤醒/唤醒计时器；唤醒提示词以目标对账开场
  （job 带 goal 与成功判据，不重播历史叙述）；回复行首出现
  【等待用户裁决】即自动暂停该会话的定时任务，用户回话恢复；值守兜底——
  连续 5 次超短回复自动暂停并通知（`exempt_dormant` 按任务豁免）；已完成的
  一次性 job 保留 7 天后回收。
- **验收 gate 与自动续跑** `engine.py`：自动续跑（会话内显式开启）读上一轮
  验收结果——失败则下一次续跑先要求修复验收；自述完成但零写入的 turn 打
  `claim_noop` 标记。
- **规划模式**：`plan.default_mode`（0 关 / 1 一律先规划 / 2 自动；v0.7.84
  起新会话默认「自动」）；计划卡批准后计划步骤成为会话清单并开执行轮；
  规划轮由平台强制只读（引擎层禁写工具与子代理派发 + 策略钩子对 Bash 过
  只读白名单门 `policy.py` `_plan_round_active`）、计划卡可「打回修改」
  （均 v0.7.84；此前为可选开启、只读靠提示词自律）。
- **审批** `security/approve.py`：不可逆动作的一次性确认码门；受控命令集以
  `R_GATED_COMMANDS` 注册表为单一真源，CLI 子命令漏接审批参数即 fail-fast
  拒绝并审计（v0.7.82）。
- **会话级参数** `params.py`：model / effort / max_turns / timeout_s /
  stall_timeout_s / rotate_input_tokens / egress / sandbox 八键，会话覆盖 >
  profile > 全局 config，下一轮生效。
- **数字员工** `org.py`：部门与具名员工各是一份 agent 定义，热注入子代理
  注册表，`Task(subagent_type=<name>)` 点名派发；输入框 `@` 提及选择器
  （v0.7.83）。临时工池按最久未出勤 FIFO 取名并注入档案人设（宿主在 Task
  结果卡处回写 used_at）；绑定了技能的员工开放仅含绑定集的 Skill 工具
  （子代理默认无 Skill）；员工 CRUD 带全套校验、改名摘旧 def；def/池文件
  落引擎 home 并随备份纳入（2026-12-08 审计）。

## 测试体系（质量门与验证深度）

四层防线，全部零 token（fake/ScriptedProvider 驱动）：

| 层 | 内容 | 门 |
|---|---|---|
| 单元/集成 | **1884 例**（2026-11-29 收集：tests/ 顶层 1581 + tests/security 271），全部零 API 调用（fake/ScriptedProvider 驱动） | CI `coverage` job 双包 `--cov-fail-under=83`、`webui` job 单包 `--cov-fail-under=81`（实测覆盖率见 CI 运行记录） |
| 契约 | 引擎方言 v1/v2 对赌（`tests/contract/`，21 例）+ 架构铁律（`tests/test_architecture.py`） | 同上 |
| 端到端 | e2e（真 uvicorn + fake 引擎全链）+ e2e_ui（真浏览器）+ evals 10 场景 | evals 为 CI 定时 job（每周一）发布门 |
| **突变** | 自研 runner（`scripts/mutate.py`）；累计 **47 个安全与核心文件、4055 变异、总杀伤 77.9%**（M0-M7） | CI 周跑 8 文件逐文件杀伤率下限 |

突变层是本项目的差异化投入：行覆盖证明「代码被跑到」，突变杀伤证明
「断言真能杀死 bug」——M0-M6 阶段的 41 个文件里就挖出 11 个产品真 bug
与 ~110 处「正向路径全测、否定路径裸奔」的盲区，全部补了否定路径对赌。
逐文件终值、等价变异白名单（8 类）与 runner 基建坑实录见
`tests/TEST-PLAN.md` §七。

新功能的测试同步纪律（映射登记/守卫配否定对赌/合入前跑窄集突变）
见仓库宪法 `CLAUDE.md`「测试同步纪律」节。

## 进一步阅读

- docs/PROTOCOL.md —— 引擎方言契约（argv/事件/退出码/心跳）
- docs/EXTENDING.md —— 加引擎/加 provider/写 skill/MCP/hooks/档案
- docs/RELEASE.md —— 发布/升级/回滚手册（L1-L5 恢复路径）
- docs/ATTACK_SURFACE.md —— 攻击面清单 + AI-BOM + known-gaps
- tests/TEST-PLAN.md —— 测试结构、覆盖率收口实录、突变战役总表（§七）
- docs/CONFIG.md —— config.yaml 全键参考（安全段/环境变量/会话级覆盖链）
- docs/KNOWN-ISSUES.md —— 已知问题台账（环境级故障：已定根因 vs 已绕过）
- docs/compat.md —— 兼容性说明 ｜ docs/adr/ —— 架构决策记录
