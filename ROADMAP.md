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
  （v0.7.84，2026-12-01）
- [x] v0.7.84 发版（CI 转绿后发：修 5 例测试隔离缺陷 + gitleaks 白名单 +
  audit job 命令修正）
- [x] Python 3.10 退役 + 生产 venv 迁 3.12（v0.7.85，2026-12-02：`requires-python`
  ≥3.11、release build 选解释器+wheelhouse 分键、文件编辑器宽度修复）
- [ ] 上线后复测「批准→执行」延迟基线（p50=64s）
- [ ] 合并批准（同动作重复发起的收敛）——安全语义待拍板
- [ ] MCP 写类工具规划轮禁用（需工具只读属性标注）
- [ ] 计划质量门 / 计划文件化 / 模型自主规划工具化
- [ ] pipeline 一等公民（C 档：blocking/resolve 挂起回调 + `--meta` 结构化
  唤醒 + 与 auto_continue 统一状态机）——已拍板进排期，与第二批
  「契约入库+可观测」并批评估
- [ ] Task 工具 300s 硬超时止血（通用保险丝误伤长任务；止血=不限时/
  3600s + 取消回收）——方案待拍板

> 走不通、不重走的路线：保险库写入死锁——上游 8b5fe16（v0.7.74）已修，
> 重做属浪费；在 loadn 会话里直接跑全量 pytest 判读「基线失败」——平台
> 注入的 `LOADN_STEALTH=cc` 等环境变量会让伪装模式生效，产出 CI 上并不
> 存在的假红（所谓「6 例提示词断言欠账」即此误诊）；CI 的真实失败看
> job annotations（做法见 docs/RELEASE.md「发版前的 CI 核对」）。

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
- [x] 「全量才红、单跑绿」的 3 例根治（v0.7.84）：并非时序 flake——
      test_a3_cli_wiring 的 roundtrip e2e 往 session 共享数据根写入，下游
      test_scheduler / test_vault / test_w0_security 读到脏数据；已改为用例
      自清理 + 只断言自己创建的数据（详见 KNOWN-ISSUES「CI 长期全红」）
- [x] 测试基线清零（v0.7.84）：CI 上真实失败的 5 例全部修复，push CI 9/9 绿；
      另修 Grep 工具 rg 后端带目录前缀的 glob 落空（装有 rg 的开发机才红）
- [x] Python 3.10 下 Pillow / soupsieve 无修复版本（上游修复版要求 ≥ 3.11）
      ——v0.7.85：`requires-python` 提到 3.11、3.10 退役；生产 venv 迁 3.12
      （ops 选 ≥3.11 解释器建 venv，wheelhouse 按解释器版本分键）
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
