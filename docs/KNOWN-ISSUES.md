# 已知问题台账（KNOWN ISSUES）

> 用途：**环境级/平台级故障的单一记忆**。复盘实证（a060 会话）：同一故障
> 因「绕过式修复未根治」在不同任务里反复收学费（v0.7.30 绕过 → v0.7.42
> 复发 → v0.7.43 根治）。规则：
>
> 1. 凡以「临时绕过」处置的环境级故障，**必须**在此登记（状态=绕过中）；
> 2. 每次发版前过一遍「绕过中」条目，能根治的根治，根治后改「已根治」并记 commit；
> 3. 「外部组件」= 不在本仓的依赖面，登记以便升级时复核。

| 状态 | 组件 | 问题 | 首现 | 根治/绕过 | 备注 |
|---|---|---|---|---|---|
| 已根治 | WORKDADDY_CLI（现名 `LOADN_CLI`，品牌清理批已全切） | `python3 $WORKDADDY_CLI` 用系统解释器跑 venv console script → `ModuleNotFoundError: loadn_webui` | v0.7.30（10-17，绕过=绝对路径）；v0.7.42（10-22，a060 任务再中招） | v0.7.43 `16b2cad`：console script 自举 re-exec + 宪法模板改直接执行写法 | 教训：首次就该根治，绕过让 a060 又花 ~2 分钟排障 |
| 已根治 | r fetch / _extract_main | bs4≥4.13 `decompose()` 清空元素属性 × `find_all(True)` 快照残留已销毁后代 → `el.get()` 崩 `AttributeError`（github.com 全域必现） | v0.7.43 生产实证（10-22，a060 复盘发现） | `333c55d`：循环首跳过 `attrs is None/_decomposed` | 4.10 无此行为故部分环境潜伏；回归测试 + 336KB 真实样本验证 |
| 已根治 | MCPTool 空结果占位 | `browser_get_text` 等远端工具成功但零文本时返回无语义 `"(ok)"`——「页面为空/工具无输出/非文本块」不可分辨 | a060 任务（10-22） | 同日本仓修复：`_text_of(res) or "(ok)"` → 三态自解释占位（空页面/无输出、非文本块计数+类型、文本原样） | **定性反转**：非 sandbox 缺陷——mcp-server-browser（字节开源，AIO 容器 21111）对风控空白页如实返回空文本；锅在本仓包装层。外部观察（非必须）：空文档可标注 empty document |
| 待观察 | fetch CDP 兜底 | 重页 45s 渲染超时（github.com 实证）；正文过短现已带降级产物（title/meta/短正文） | a060 任务（10-22） | 降级产物已落（本批）；超时参数待评估 | note 带白名单直连提示，agent 可 curl 直连。另：宿主 9222（r fetch CDP 用，workdaddy-browser 容器）与 sandbox 容器内 9222 是**两个浏览器实例**——a060「fetch CDP 失败但 sandbox 浏览器成功」即此差异 |
| 已根治 | 记忆抽取通道 | 跨会话 boundary 死锁：会话轮换恢复的【定时唤醒】头 / handover 段被抽取锚定后，锚在后续会话永远失效——抽取每轮空转，记忆功能静默失效 | v0.7.82 前生产实证 | v0.7.82 `864a614`：锚失效回落全量并留 `memory_boundary_reset` 审计痕；直写/忘掉分流前置（不再依赖抽取通道）；引擎注入段过滤 | tests/test_memory.py +5 跨会话回归用例 |
| 已根治 | CLI 审批接线 | 受控子命令的审批参数靠手工双写，漏声明 → enforce 下死锁、warn 下静默绕过审批门 | 2026-11-04 生产实证（`r account --set`） | v0.7.74 `8b5fe16` 修单点；v0.7.82 `e301e0c` 根治——`R_GATED_COMMANDS` 注册表单一真源 + `_add_approval_args()` 统一注入 + 门函数 fail-fast（漏接即拒并审计）+ `--del` 补门 | tests/security/test_a3_cli_wiring.py（注册表遍历 / fail-fast / roundtrip e2e） |
| 待观察 | activity 分页用例顺序敏感 | `tests/test_activity.py::test_activity_pagination_and_bounds` 全量跑偶发红：聚合多源条目（工具块/审批/拦截）按秒级 `ts` 排序，分页两次请求之间共享库仍被更早用例的后台 turn 写入新行 → offset 漂移、两页标题重叠 | 2026-12-08 全量 2 跑 1 红（隔离 ×3 绿；带前序文件在改动树与基线 68ef979 均 32 passed） | 判读以隔离复跑为准，不推空提交重跑 CI | 根治候选：用例改为冻结窗口（sid 过滤）或列表加稳定二级排序键 |
| 待观察（已加固） | 调度用例 tick 计数断言 | `tests/test_scheduler.py::test_fire_message_steers_running_turn` 偶发红 `assert 2 == 1`。**已证实的缺陷**：`Scheduler.tick()` 返回的是**全共享库**本轮触发数，别的用例留在库里的到期 job 会被同一轮一起触发——本地造一个外来到期 job 一击复现同签名同断言行（`test_goal_contract` 恢复后留在库里的 `*/15` cron job 即此形态：刻钟边界一到、谁后来 tick 谁中招；CI webui job 15:23:32–15:31:20Z 恰跨 15:30:00Z，时间吻合但未取到日志实证）。annotations 只有首行：同测试的 `n_turns == 1`（turn 在「工具块出现 → tick」之间已收尾 → 回落 submit）也是 `assert 2 == 1`，不能排除 | 2026-12-09 v0.7.89 发版 CI（`1a1f5f8` webui job；同测试在 feaa944 绿、同 commit 的 test 3.11/3.12/coverage 绿、隔离 5/5 绿） | v0.7.89：①撞车测试只断言本 job 自身结算（`fires`/`status`）+ 插话确在运行中 turn 的 `at.steers`；②`test_goal_contract` 收尾把活的 cron job 置 paused；③运行窗口 `sleep 3`→`10` | 判读法：`tick()==N` 一律按「别人的到期 job 也算」理解，红了先查共享库 `scheduled_jobs` 里 status=active 且 due_at≤now 的行。**同类暴露面未清**：同文件另有 12 处精确计数（含 4 处 `== 0`）；根治候选=conftest autouse 夹具在用例收尾把非系统 active job 置 paused（共享库卫生） |
| 绕过中 | release build 脏树门禁 | 门禁按 `git status --porcelain` 全量判，**未跟踪目录也算**——本机工作树里他人留下的未跟踪目录会直接拒发 | v0.7.83 发版（2026-11-20） | 绕过=`git stash -u` 临时收起、build 后 `git stash pop` | 根治候选（待拍板）：门禁只看已跟踪文件的改动，或把本机专用目录移出仓库 |
| 待观察 | release build 前端产物属主 | `ui/dist/assets` 属主为 root（此前以 root 跑过一次发版 build），换普通用户复跑 build 失败 | v0.7.82 发版（2026-11-17） | chown 回运行用户后复跑通过 | 根因=曾以 root 执行 build；再出现按同法处置 |
| 绕过中 | Task 工具（子代理派发） | 主控直调 `Task` 吃引擎通用保险丝 `tool.timeout_s or 300`（`loadn/core/loop.py`），而 Task 未声明自己的超时——子代理单次模型调用长思考即可耗尽预算被掐：成果不回传、被掐时在跑的命令进程泄漏 | 2026-11-19 起生产实证（直调 20 次掐 8 次，全是点名数字员工的长任务） | 绕过=子任务拆小、明确轮次预算、被掐由主会话补做 | **未修**。止血方案（Task 不限时或 3600s + 取消时回收子进程）待拍板 |
| 外部组件 | LLM 网关（GLM） | 偶发挂死：请求回 200 头后长时间无 body；或单次调用长思考一两百秒不吐片 | v0.7.70 前生产实证（500–1231s） | v0.7.70 `a4927b3` 首响限时兜底（超时掐断并重试）；2026-11-26 抽样近 7 天 4380 次调用 ≥240s 占 0.09% | 展示盲区（重试不可见 / 文案笼统）待拍板；与上条 Task 超时同根因 |
| 已根治 | CI 长期全红（pytest） | main 自 10-30 起每次 push 的 test×3 / coverage / webui 必红；其中 3 例「全量才红、单跑绿」被记成「时序类 flake」——真因是 `test_a3_cli_wiring` 的 roundtrip e2e 经测试服务端往 **session 共享**的保险库写入 `e2e-a3w`（`tests/security/` 按名称先于顶层用例收集），下游 `test_vault` / `test_w0_security` / `test_scheduler` 读到脏数据；另 2 例是测试自身缺陷（硬编码宿主技能库里的 `web-hands-on`；只改扁平字段而资源条目才是 SoT） | 2026-11-16 起（e2e 用例随 v0.7.82 引入） | v0.7.84 `cae067a`：e2e 用例结束即删自己写入的条目；受害用例改为只断言自己创建的那条；另 2 例按真实依赖自建夹具 | push CI 9/9 绿（2026-12-01）。**教训**：在 loadn 会话里直接跑全量会多出一批假红——平台注入的 `LOADN_STEALTH=cc` 让伪装模式生效（曾误记为「6 例提示词断言欠账」）；判读 CI 以 job annotations 为准，本地复现须用清空环境（见 docs/RELEASE.md「发版前的 CI 核对」） |
| 已根治 | 前端「重复回显」 | 用户气泡持久双条：`applyServerWindow` 的 head 过滤 `id < 快照首条` 把负 id 乐观消息当「更早历史」拼回（v0.7.50 历史分页引入），快照含服务端副本后登记被清、head 那份永留；叠加插话转发回队列时插话卡未摘（同文两现） | 2026-12-04 用户报障；真实浏览器 + v0.7.85 复现 1→2 条 | head 只收 `id > 0`；转发前剔除未消费插话块 + `steer_retracted`。教训：10-26 的 store 竞态 harness 在 同一 commit 后半段加 head 拼接后未复跑——**改 messages 合并路径必须复跑 harness**（工作区 work/race-test/harness2.ts，rolldown 打包） |
| 已处置 | Pillow / soupsieve（Python 3.10） | 上游修复版（Pillow 13.0.0、soupsieve ≥3.0.2）均要求 Python ≥ 3.11；3.10 用户只能装到 Pillow 12.3.0（42 个已知漏洞）/ soupsieve 2.10（3 个）——webui 的图片处理与搜索结果解析在 3.10 部署上带着已知漏洞运行 | 2026-12-01 audit 复现（pip-audit 2.10.1） | 3.10 下无可用修复版本；CI（3.12）解析到 13.0.0 / 4.1.3，审计 0 漏洞 | **已处置（v0.7.85）**：`requires-python` 提到 3.11、3.10 退役（CI 矩阵 3.11/3.12）；生产 venv 迁 3.12——`release build` 选 ≥3.11 基础解释器、wheelhouse 按 `lock-py312` 分键（docs/RELEASE.md） |
| 待观察 | 回滚 schema 门禁 | `_schema_gate` 仅在 DB 与目标 RELEASE.json **都有** `schema_rev` 时比对，而 `release build` 写的 RELEASE.json 不含该字段——门禁对现行 release 等于不生效 | — | docs/RELEASE.md「回滚门禁」已如实标注现状 | 回滚跨大版本前人工确认目标版本能读当前 DB；修复=build 时写入 schema_rev（待排期） |
| 待观察 | 测试基础设施（出口代理端口泄漏） | 测试服务 lifespan 把出口代理**实际端口回写进全局** `CONFIG.security.egress_proxy_port`（`api/app.py`），同进程之后所有用例都看得到——单跑某文件时是 0、全量时非 0，读它的逻辑「单跑绿、全量红」 | 2026-12-11 模型胶囊批（`tests/test_model_picker.py` 5 例全量红、单跑 11/11 绿） | 用例逐个显式 monkeypatch 声明「网关开/关」（test_model_picker 已这样做，泄漏态下的组合 40 passed） | 根治候选（待排期）：lifespan 回写只落在请求路径读的运行态变量，不动全局 CONFIG |
| 已根治 | 多用户 SSE 事件流越权 | `GET /api/sessions/{sid}/events` 只判「会话存在」——任何已登录的普通用户拿到别人的会话 id（形如 `20261211_1338-72e7`）即可订阅其实时输出（思考/工具参数与结果/正文）；详情、消息、live、文件、项目都走了属主门，唯独流式响应漏了 | 2026-12-12 盘点多用户能力时双用户探针实测 200（其余面全 404） | 改走 `_get_session_or_404`（对赌 `tests/test_w0_security.py::test_sse_events_owner_scoped`：他人/无主 404，属主/admin/token 200） | 教训：新增「绕过常规路由 helper」的端点（app.py 直挂的流式路由）要过一遍属主/权限清单；详见 docs/ATTACK_SURFACE.md #11 |
| 待拍板 | 多用户隔离设计缺口（非 bug） | ①**无主 legacy 行**（`owner_id IS NULL`：多用户前的存量；管理员/token 通道新建的会话）在项目/分类/Webhook/定时**列表**里对所有普通用户可见——会话列表严格过滤、属主校验也拦（看得见名字、点不进去），但标题泄露是事实；②机生 token 的 14 天宽限期只看时间、不看是否已建账号——宽限期内匿名请求照常放行 | 2026-12-12 盘点 | 未处置 | 处置方向：①列表对普通用户隐藏无主行，或 setup 首个 admin 时把分类/Webhook/定时的无主行一并归并（会话/项目/定时已归并，列表过滤规则不一）；②users>0 即结束宽限。**真多租户**（租户层、按租户配资源/配额、细粒度权限、SSO）是独立特性批，不是修补 |

## 流程约定

- 新条目由「复盘/巡检」类任务产生；状态只有三种：**绕过中 / 已根治 / 外部组件 / 待观察**。
- 根治时填 commit 与验证方式；外部组件升级时复核并更新备注。
