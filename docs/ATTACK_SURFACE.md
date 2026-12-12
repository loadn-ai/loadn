# loadn 默认配置攻击面清单 v2 + AI-BOM（W6.5 交付物，1.0.0 终版）

日期：2026-09-22 ｜ 基线：monorepo 1.0.0 ｜ 口径：默认配置（factory defaults）逐面盘点
现状核对（2026-11-29）：版本线已于 2026-09-23 降回 0.x（1.0.0→0.3.0），最新发版 v0.7.83（2026-11-20）；本次仅更新 §三 测试体系数字与 #1 宽限期表述，其余各面未重审。

## 一、攻击面清单（默认配置）

| # | 面 | 暴露 | 默认防线 | 残余风险（诚实） |
|---|---|---|---|---|
| 1 | Web API（127.0.0.1:8792） | 本机进程/反代 | token 强制（14 天宽限）+常量时间比较；Host 白名单；管理面 X-Loadn-Admin；SSE ticket；CSRF 免疫（自定义头） | 宽限期内无凭证放行（14 天自 var/server_token mtime/首次生成起算，人配 server.token 则立即 enforce——`loadn_webui/config.py` resolve_runtime_token；W6.5 作者机到期日 2026-10-06 已过，各实例各自计时，2026-11-29 核对）；?token= 兼容通道在日志/历史留痕 |
| 2 | /share/<token> 公开只读 | 公网（VPS 反代） | 80-bit URL token+CSP sandbox+nosniff；md 页零脚本时 CSP 为纯 `sandbox`（未发版，main：mermaid 服务端预渲染内嵌 SVG；渲染器不可用回退脚本路线才带 allow-scripts，2026-12-07 核对） | URL 即凭证（设计取舍，攻击面清单如实披露） |
| 3 | 执行面文件系统 | 引擎进程 | bwrap 全引擎（usr/etc ro+workspace rw+档案单会话+敏感路径物理不挂；claude/opencode 各自运行时+档案矩阵） | /tmp 与系统临时区可写（误删兜底=快照回滚） |
| 4 | 执行面网络 | 引擎进程 | **unshare-net 物理断网**+唯一出口 unix socket 代理（uds 桥）；CONNECT 按 SNI/明文按 Host 判定+全量审计 | 沙箱内 socat 桥为单点（进程级；die-with-parent 同灭）；DNS 由代理侧解析（沙箱内无 DNS 泄露面） |
| 5 | 引擎 LLM 凭证 | —— | **虚拟网关域 llm-gw.internal**：引擎只持 dummy token，真凭证由代理控制域注入转发；沙箱零挂载 settings.json（挂载面全扫零命中） | —（已关闭） |
| 6 | 平台资源凭证 | 控制域 | vault.enc AES-GCM+CLI 网关+审批确认码 | 密钥与密文同机（防误拷贝不防全控同用户） |
| 7 | 不可逆动作（邮件/支付/凭证写） | agent CLI | 确认码门 enforce（平台渲染 summary+params_hash+TTL fail-closed） | 终端直调（无会话上下文）=用户本人操作语义，放行 |
| 8 | skill 供应链 | 市场安装 | 八类静态扫描（红线拒装）+tar data filter+能力声明默认禁+MCP 哈希锁 | 黄牌（出网端点/安装器）人工确认制；试运行隔离（依赖 W2 档2）未上线 |
| 9 | 产物预览/导出 | 浏览器 | HTML 白名单消毒+外链占位+CSP 三头 | 占位符点击经代理确认（前端交互层） |
| 10 | 插话/定时唤醒/附件注入 | 提示流 | 来源标注+宪法 Rule of Two+审批门兜底 | 提示层注入无法根除（L1 兜底=不可逆动作全须确认码） |
| 11 | 多用户属主隔离（cookie 会话通道，2026-12-12 核对） | 已登录用户之间 | pbkdf2 + httpOnly cookie；会话/项目/产物/文件/定时/Webhook/记忆域按 `owner_id` 收口，越权一律 404（不暴露存在性）；管理面与九个敏感读面仅 admin；**SSE 事件流走同一道属主门**（此前只判会话存在——双用户实测普通用户可订阅他人实时输出，已修，对赌 `test_sse_events_owner_scoped`） | **多用户 ≠ 多租户**：仅 admin/user 两角色、无细粒度权限与按用户配额；server token=超级用户（绕过属主，CLI/存量兼容）；端点/凭证库/资源/技能库/角色/数字员工全局共享；无主 legacy 行在项目/分类/Webhook/定时**列表**对全员可见（会话本身严格过滤）；机生 token 宽限期内匿名可访问；无 SSO/用户级 API token |

## 二、AI-BOM v1（模型依赖清单）

| 组件 | 用途 | 供给方 | 凭证位置 | 出口 |
|---|---|---|---|---|
| GLM-5.3（glm-5.3[1m]） | 引擎主 LLM（Z.AI 网关 CC 伪装通道） | open.bigmodel.cn | ~/.claude/settings.json env（M1） | 代理 enforce 白名单 |
| doubao-seed-2-0-mini | titlegen/vlm | ark.cn-beijing.volces.com | config.yaml titlegen.api_key（控制域） | 控制域直连（待代理收编） |
| glm-5.4（haiku 档） | titlegen 轻量通道（仅当 `titlegen.model` 设为档位别名，如 `haiku`；默认不切） | open.bigmodel.cn（Anthropic Messages 形态） | ~/.claude/settings.json env（M1 同源；密钥只进请求头） | 控制域直连（同引擎出口） |
| bocha/zhipu 搜索 | r search | api.bochaai.cn / open.bigmodel.cn | config.yaml resources（控制域） | 控制域直连 |
| 2captcha/capsolver | 打码 | 2captcha.com 等 | 同上 | 同上 |
| AIO 沙箱 VLM/OCR | 文档解析 | 本机 21111 | config resources | 本机回环 |

引擎侧唯一模型依赖=GLM-5.3；其余模型均在控制域（agent 不可达凭证）。

## 三、测试体系（CI 门禁：coverage job 双包 ≥83%、webui job 单包 ≥81%——`.github/workflows/ci.yml`，2026-11-29 核对；实测覆盖率见 CI 运行记录）

**单元**：tests/ 顶层 1581 例（2026-11-29 核对；W6.5 时点记为「引擎 319」
+ 平台新增）——provider/tools/loop/hooks 单元 + 平台新增
transcript（0%→全函数：SSE 断线恢复兜底）/sandbox 分支（wrap_engine
claude/opencode/uds 门控）/egress_proxy 主干（CONNECT 隧道允许与拒/
502/LLM 网关注入断言真 token 到达上游/uds 双监听/Host 分片拒）/
cli 管理命令（token/vault/audit/policy-check/kill-all 离线）等。
**集成**：tests/security/ 271 条/21 文件（2026-11-29 核对；W6.5 时点 101 条）
（A1 红线+误拦护栏+**沙箱内 hook 真拦截**/A3 审批防伪造/A4 消毒/B 系供应链/
C1 canary/D1 沙箱七面+E2 审计防篡改四路/E1 回滚/E3 谎报/E4 毕业考）
+ tests/e2e（2026-11-29 核对：目录内仅 test_full_stack.py 收集 1 例，
cli_e2e/onboard_e2e/tui_e2e.py 为辅助脚本不收集）+ tests/e2e_ui/ 10 例
（test_auth/test_browser 真浏览器）。
W6.5 后新增（每条一行；括号内为 2026-11-29 收集用例数）：
- tests/security/test_a3_cli_wiring.py（10）：A3 CLI 审批接线契约——解析级审批 flag 声明/门函数 fail-fast/负路径 enforce 无码拒/roundtrip e2e
- tests/security/test_a5_bash_policy.py（13）：A5 Bash 权限 AST 拆解+token 规则 DSL（复合命令绕过全拒/最严者胜/规则自测失败拒载/degraded 回退）
- tests/security/test_a6_policy_amend.py（5）：A6 审批回写闭环（amend 幂等/flock 并发不丢更新/显式 deny 不可被回写推翻/平台审批链落 policy.json）
- tests/security/test_a7_net_policy.py（30）：A7 net-policy——URL 凭证脱敏/IP 私网分类/DNS 重绑定（白名单域解析出私网 IP → egress 拒+anomaly 审计）
- tests/security/test_b5_trust_gate.py（10）：B5 Workspace 信任门（恶意 SKILL.md 不注入/已信任资源篡改回到未信任/headless 跳过项目 hooks/store 损坏 fail-closed）
- tests/security/test_b6_skills_lock.py（11）：B6 第三方 Skill 供应链锁（无锁拒索引/改一字节拒+rug-pull 退出 1/webui 安装即盖 source 戳写锁）
- tests/security/test_bashpol_gates.py（7）：bash_policy 突变存活补测（同 severity 平局取第一条/新建分支 and-or/不安全展开检测）
- tests/security/test_policy_hook_gates.py（13）：policy_check_hook 工具面守卫（写路径守卫整体反转/读工具敏感路径/不可逆告警门）
- tests/security/test_guard_negatives.py（19）：守卫否定路径（确认码校验跳过/mtime 守卫跳过两处存活变异的补测）
- tests/security/test_c2_secrets.py（4）：C2 执行域与盘面零平台资源秘密（spawn env 白名单/vault.enc 无明文残留/密钥 0600）
- tests/security/test_codemode.py（19）：P3-4 codemode 受限执行域（import/eval/open 越权全拒+codemode_blocked 审计/2s 超时/默认关）
- tests/security/test_browser_cua.py（14）：P2-5 浏览器 CUA（白名单外公网域拒/MCP stdio 协议/.mcp.json 注入门）
平台层（tests/ 顶层）近期新增：
- tests/test_exec_domain_gate.py（11）：直跑档位 MCP 执行域门——off 档把 mcp__sandbox__sandbox_execute_bash 写进会话 settings deny，调用即拒并审计
- tests/test_acceptance_gate.py（8）：AV 验收 gate——verify_cmd 退出码裁决（DB 真源、turn done 后独立进程组）/claim_noop 完成声明预检
- tests/test_goal_contract.py（10）：目标契约 GC-1..4——对账式唤醒/【等待用户裁决】await 门自动暂停 job
- tests/test_dormant_gate.py（6）：值守轮 DORMANT 兜底——连续极短回复达限自动暂停+通知
- tests/test_plan_mode.py（14）：规划模式 PLAN-1/2——plan_mode 开关/计划卡 kv+SSE/decide approve→todos+执行 turn
- tests/test_plan.py（12）：TaskPlanner 并行拆分调度单测+loop 集成
**端到端**：tests/e2e/test_full_stack.py——七段用户旅程单测试全栈
（服务+代理 tcp/uds+沙箱+fake 引擎在场：建会话→沙箱 turn→hook 红线
拦截→审批确认码全链→快照回滚→kill/unlock→审计链 verify）。
**本测试轮实际抓出并修复的缺陷**：网关响应头拼接在 content-type 缺失时
提前断头；沙箱内 hook 因 loadn_webui 源码树未挂载而静默失效；沙箱内
hook 审计丢失（新增侧车文件+宿主 turn 终回收入账）；两处 `or True`
废断言。W6.5 轮全量 687 passed（时点记录：当时覆盖率 81%、CI 阈值 78%）；
现状（2026-11-29 核对）：全量收集 1884 例（tests/ 顶层 1581 + security 271
+ contract 21 + e2e_ui 10 + e2e 1）；CI 门禁 coverage job
`pytest -q --cov=loadn --cov=loadn_webui --cov-report=term --cov-fail-under=83`、
webui job `--cov=loadn_webui --cov-fail-under=81`（test job
`pytest -q --timeout=300` 矩阵 3.11/3.12，LOADN_PROVIDER=fake；3.10 于 v0.7.85 退役），
实测覆盖率见 CI 运行记录。测试健康（2026-12-01 核对）：main 的 push CI
9/9 job 绿（lint / test×3 / coverage / webui / secrets / ui / models-catalog）。
此前记录的「开发机全量 11 例基线失败」已定谳为两类误记：6 例是在 loadn
会话里跑全量受 `LOADN_STEALTH=cc` 污染的假红（CI 上从不红），5 例是真实的
测试隔离缺陷（CI 上同样红，v0.7.84 修复，详见 KNOWN-ISSUES）。

## 四、known-gap 清单（终版，按优先级）

1. skill 试运行隔离（依赖 W2 档2=AIO 沙箱整会话——外来代码审查场景；
   当前面由八类扫描红线+能力声明默认禁+黄牌人工确认管控）
2. canary 的全外渗通道覆盖（CLI/hook/代理三层已覆盖；文件系统侧信道
   ——如诱导用户人工外传——不在技术防线内，宪法 Rule of Two+审批门兜底）
3. Bash 工具写路径快照（写目标不可静态知——/tmp 系统临时区由沙箱
   tmpfs 隔离+workspace 写入有快照）
4. desktop 壳与认证路径的路线已定：非 Linux 桌面形态走 **VM 执行域**（U1：
   整 Linux rootfs 跑在 WSL2 / VZ 里，W2-W6 逐字节等价；desktop/image 出
   双平台 rootfs 资产）。原生 seatbelt/AppContainer 档位仅在枚举中占位
   ——请求即降档 off 并审计（`sandbox_tier` 行 + direct-fallback 遥测），
   不存在「以为隔离了其实没有」的静默缺口。
5. 多用户隔离的两处设计缺口（2026-12-12 盘点，待拍板）：①无主 legacy 行
   （`owner_id IS NULL`，多用户前的存量 + 管理员/token 通道新建的会话）在
   项目/分类/Webhook/定时**列表**里对所有普通用户可见——会话列表本身严格过滤，
   属主校验也拦（看得见名字、点不进去），但标题泄露是事实；②机生 token 的
   14 天宽限期只看时间、不看是否已建账号——宽限期内匿名请求照常放行。
   真多租户（租户层/按租户配资源与配额/细粒度权限/SSO）未做，见第一节 #11。
