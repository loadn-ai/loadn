# Roadmap

> 方向按主题分组，不承诺时间；勾选状态即当前事实。想认领的项欢迎开
> issue 认领（标注 roadmap 项名）。质量红线见 [CONTRIBUTING](CONTRIBUTING.md)
> §断言强度——所有新功能 PR 都适用。

## 已达成（v0.4 → v0.7.x + 测试战役）

- [x] 开源就绪：可移植默认值、引擎插件 entry point、社区文件、零 lint 债
- [x] 任务隔离与断线回放：项目子任务独立目录、轮换 anchor、崩溃补记账
- [x] 交互式出口管控：egress 三态 + 弹卡确认 + 会话级放开
- [x] 全量显式配置化 + 宿主机资源桥接（v0.6.5）
- [x] 测试质量战役：83% 行覆盖 + 47 文件 4055 变异 78% 杀伤
  （M0-M6 41 文件 + M7 平台面 10 文件）+ 周跑突变回归门
- [x] 运维加固（v0.7.x）：非空闲升级守卫、技能教学建议闭环、
  管理中心重设计
- [x] 规划与执行闭环（v0.7.71 → v0.7.83）：平台验收 gate（Done=验收绿）、
  目标契约 GC-1..4、值守兜底 DORMANT + 值守豁免、Plan Mode 三态、
  自动续跑三层根治、@ 提及数字员工、第一批止血（记忆 boundary 死锁 /
  审批接线 fail-fast / hooks 文案）、pipeline-halt 止血

## 平台优化（进行中——后续批待排期）

- [x] 第一批止血：记忆抽取跨会话死锁、审批接线注册表单一真源+fail-fast、
  hooks 文案 GC-4 对齐（v0.7.82）
- [x] 「开工」最小动作批：Web 批准即注码+进会话补拉审批、新会话默认自动
  规划档、判定器修正、规划轮只读强制、计划卡打回修改、宪法规划纪律
  （main 领先 v0.7.83 的九个提交，已推双远程，**未发版**）
- [ ] v0.7.84 发版；上线后复测「批准→执行」延迟基线（p50=64s）
- [ ] 合并批准（同动作重复发起的收敛）——安全语义待拍板
- [ ] MCP 写类工具规划轮禁用（需工具只读属性标注）
- [ ] 计划质量门 / 计划文件化 / 模型自主规划工具化
- [ ] pipeline 一等公民（C 档：blocking/resolve 挂起回调 + `--meta` 结构化
  唤醒 + 与 auto_continue 统一状态机）——已拍板进排期，与第二批
  「契约入库+可观测」并批评估
- [ ] Task 工具 300s 硬超时止血（通用保险丝误伤长任务；止血=不限时/
  3600s + 取消回收）——方案待拍板

> 走不通、不重走的路线：保险库写入死锁——上游 8b5fe16（v0.7.74）已修，
> 重做属浪费；把「修基线 6 例提示词断言失败」算进止血批范围——那是上游
> 提示词批的欠账，清零另列于「质量长尾」。

## 发布与分发

- [x] **PyPI 首发**：`pip install loadn` 已兑现（tag 推送 → release.yml 建
  Release + Trusted Publishing 自动发 PyPI；当前 PyPI 最新 0.7.83）
- [ ] desktop 真机验证（mac/win 引导与迭代——构建链在 CI，缺真机回归）
- [ ] 文档站（GitHub Pages：README/ARCHITECTURE/CONFIG/EXTENDING 汇编）

## 质量长尾

- [ ] M7 突变批收尾：browser/lsp/codemode/ext 与 resources.py 外部端点面
      （routes/settings_admin/workspace/params、mcp 家族、engines、backup
      已于 2026-09-28 完成；余下文件从未做断言强度验证——欢迎认领，
      方法见 TEST-PLAN §七）
- [ ] 子进程覆盖盲区（COVERAGE_PROCESS_START）：83→85%+
- [ ] 性能基准门：启动/turn 延迟/内存的回归防线
- [ ] 时序类 flake 根治：test_scheduler::test_fire_once、
      test_vault::test_put_get_mask_delete、
      test_w0_security::test_admin_approvals_and_vault_readonly（单独跑绿、
      全量才红；服务端扫描与测试 tick 的 claim 窗口竞态已用
      LOADN_TEST_NO_SCHEDULER 关掉服务端循环，窗口仍窄存）
- [ ] 测试基线失败清零：开发机全量 11 failed（2026-11-23：1867 passed；
      2026-11-29 复测：1868 passed，失败集合相同）——6 例提示词断言欠账，
      单独跑也红（上游提示词批改后断言未同步：test_context_sections ×4 /
      test_fingerprint / test_permissions_context）
      + 2 例上游既有（test_attachments::test_settings_env_injection、
      test_m6d_units::test_grep_include_matches_subdir）+ 3 例时序类——
      conftest 统一 monkeypatch LOADN_HOME/ANTHROPIC_* 到 tmp，消除
      "基线失败"话术
- [ ] config.yaml.example 模板补 `plan:` 段（docs/CONFIG.md 已有说明；模板
      路径被宿主策略钩子按敏感配置拦写，待人工补）

## 能力扩展

- [ ] Ollama provider、DeepSeek 原生
- [ ] Terminal-Bench 基线数字
- [x] TUI（textual）：v0.6.19 全屏 TUI + v0.7.34 首跑引导（`loadn setup`）
- [ ] MCP server 模式（loadn 作为 MCP server 被别的 agent 驱动）

## 历史版本线说明

引擎线 0.1→0.7.1（2026-09-22 止）并入平台线（v0.6.5 起统一版本线，
现 v0.7.x），详见 [CHANGELOG](CHANGELOG.md) 分界标注。
