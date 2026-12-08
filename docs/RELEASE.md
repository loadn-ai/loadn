# loadn 发布-升级-回滚手册（R7）

## 架构

```
/opt/loadn/                          # 部署根（与代码仓彻底分离）
├── releases/v0.7.83/                # 每版自包含（代码+venv+前端+RELEASE.json）
├── current -> releases/v0.7.83      # 原子符号链接
├── build/<tag>/                     # release build 的临时导出目录（venv 建好前即 mv 走）
├── wheelhouse/<lock哈希>/           # 离线 wheel 缓存（按 requirements.prod.lock 哈希复用）
├── state/deploy.json                # current/previous/操作历史（ops.lock flock 互斥）
└── logs/ops.log                     # 操作审计

/data/code/loadn                    # 代码仓（开发/构建，不直接跑生产）
/data/code/workdaddy                # 数据根（LOADN_WEBUI_HOME，永不搬家）
```

## 日常操作

### 发布新版本（代码仓内）

前置（版本单一真源门，ops.py `verify_engine_version`）：`pyproject.toml` 的
`version` 与 `loadn/__init__.py` 的 `__version__` 必须先 bump 到目标版本（不带
v）再打 tag——`release build` 校验两者 == tag，不一致直接拒发。CHANGELOG.md 把
`## [Unreleased]` 节改名为 `## [X.Y.Z] - YYYY-MM-DD`。提交信息惯例
`release vX.Y.Z: <摘要>`（`git log --grep='^release v'`），版本 bump + CHANGELOG
+ tag 同一提交。

```bash
cd /data/code/loadn

# 0. bump 版本（两处缺一不可）+ CHANGELOG 收口
#    pyproject.toml:     version = "0.7.83"
#    loadn/__init__.py:  __version__ = "0.7.83"

# 1. 全量测试（与 ci.yml test job 同形）
LOADN_PROVIDER=fake .venv/bin/python -m pytest tests/ -q

# 2. 提交 + 打 tag
git add -A && git commit -m "release v0.7.83: <摘要>"
git tag v0.7.83

# 3. 构建 release（前端+venv+冒烟，零停机）—— --tag 必填，无参被 argparse 拒绝
.venv/bin/python -m loadn_webui release build --tag v0.7.83

# 4. 升级生产（不等 idle：活跃 turn 先优雅停再切；--yes 兜底门禁/超时确认）
loadn-web upgrade --wait-idle 0 --yes
# 被优雅停的 turn 在 healthcheck 通过后自动投平台续跑（--no-resume 关）。
# 在 loadn 会话内发起升级时带上 LOADN_SESSION_ID（sudo env 会清环境）——
# 否则升级续跑会给自己也投一条，与仍在运行的执行体并行。
# 缺省=最新：loadn-web upgrade（默认 --wait-idle 1800，超时仍非 idle 则退出 2）
# 发版后复核：loadn-web release status（current 应为 v0.7.83）

# 5. 推送（tag 推上去后 GitHub 侧全自动，见下节）
git push origin main && git push origin v0.7.83
```

`release build` 的门禁与排障（ops.py `cmd_release_build`，失败一律 exit 2、不切换）：

- 必须在代码仓内（cwd 有 `.git`），tag 必须已存在（`git tag -l`）；
- **脏树门禁**：按 `git status --porcelain` 全量判——未跟踪文件（`??`）也算，
  任何输出即拒发。他人留下的未跟踪目录先 `git stash -u` 临时收起，build 完
  `git stash pop`；仅调试可用 `--skip-smoke` 跳过（它同时跳过冒烟与脏树检查）；
- 前端在仓库 `ui/` 内 `npm run build`（复用仓库 node_modules，写 `ui/dist` 再拷进
  release）——`ui/dist` 若被 root 占了属主会在此步失败，chown 回运行用户后复跑；
- wheelhouse 按 `requirements.prod.lock` 哈希 **+ 解释器版本**（`<hash>-py312`）缓存，
  首次预热用**同一个目标解释器**走 `pip download`（需出网，轮子带 cpXY 标签不跨版本），
  之后命中即离线；无后缀的旧目录是 v0.7.84 及更早的 3.10 时代产物，只有 repair-venv
  老 release 时才用；
- **基础解释器 ≥ 3.11**（包 `requires-python >=3.11`，v0.7.85 起 3.10 退役）：按序
  `$LOADN_BUILD_PYTHON` → `/usr/bin/python3` → `/usr/local/bin/python3.12|3.11` →
  `/opt/py312|py311/bin/python3.12|3.11` 取首个版本达标的，找不到 exit 2 并打印指引。
  解释器树必须在沙箱可见路径（`/usr`、`/opt`）——uv 家目录树（`~/.local/share/uv`）
  不行，引擎子进程会 exit 126。**Ubuntu 22.04（系统 python 3.10）须显式指定**：
  `sudo env LOADN_BUILD_PYTHON=/opt/py312/bin/python3.12 … loadn-ops release build --tag …`；
  选定结果记进 RELEASE.json 的 `python`/`python_version`（`loadn-ops versions` 可见），
  `repair-venv` 复用（无此键的老 release 走 3.10 旧路径）；
- 冒烟在临时 HOME 起实例验 `/api/health`，不碰生产数据根；冒烟失败会删掉刚建
  的 release 目录。

### GitHub 侧自动化链（push tag 后）

`.github/workflows/release.yml` 监听 `v*` tag 推送：

1. **建 GitHub Release**（`generate_release_notes` 按 commit/PR 自动
   生成 notes，无需手写）；
2. 同链 **publish-pypi** job → 构建 sdist/wheel（先把 ui/dist、prompts、profiles
   拷进包数据）→ Trusted Publishing（OIDC）发 PyPI；
3. `desktop.yml` 同样监听 `v*` tag：构建 macOS dmg / Windows msi 并挂到该
   Release（只进 Release 附件，不进 PyPI）。

> 历史教训（v0.7.30 前后）：PyPI 发布曾挂在 `on: release` 触发的
> publish.yml 上，但 GITHUB_TOKEN 创建的 Release 其 `published` 事件
> **不会级联触发**新 workflow（GitHub 防递归），导致 publish 链从未
> 跑过（PyPI 停在占位版）。修复=发布并进 release.yml 同一 workflow；
> publish.yml 保留为 workflow_dispatch 手动重发通道。

注意：tag 推送**不经过 ci.yml**（CI 只在 main push/PR/定时跑），发版前自行确认
main 上 CI 为绿。

**发版前的 CI 核对**（2026-12-01 v0.7.84 发版实战沉淀）：

- push 触发只跑 lint / test×3 / coverage / webui / secrets / ui / models-catalog；
  audit、mutation、perf 仅定时或 `workflow_dispatch`——发版前在 Actions 页对
  ci.yml 点 **Run workflow** 一次，即可把全部门跑一遍。
- 某 job 红了又拿不到日志（日志下载需仓库 admin 权限，匿名 403）时，读该
  job 的 annotations——ci.yml 各 pytest job 的「失败清单上抛」步骤把统计行与
  FAILED 行写在这里，匿名 API 可读：
  `GET https://api.github.com/repos/loadn-ai/loadn/check-runs/<job_id>/annotations`
  （job_id 取自 `GET .../actions/runs/<run_id>/jobs`）。
- **不要在 loadn 会话里直接跑全量 pytest 来判断 CI**：平台注入的环境变量
  （如 `LOADN_STEALTH=cc`）会污染用例，产出 CI 上并不存在的假红。本地复现
  CI 用清空环境：`env -i PATH="$PATH" HOME=/tmp/x LOADN_PROVIDER=fake pytest …`。

前提（一次性）：pypi.org → 项目 `loadn` → Settings → Publishing →
Add publisher：owner=`loadn-ai`, repository=`loadn`,
workflow=`release.yml`（若此前只登记了 publish.yml 需补这一条）。
未配置时 publish job 会失败——Release 页不受影响。

补建历史 tag 的 Release：Actions → release → Run workflow，填 tag 名。
dispatch 只补 Release 页（publish-pypi 带 `if: github.event_name == 'push'`，
不重发 PyPI）。

### 查看状态

```bash
loadn-web release versions    # 列全部 release（版本/git_sha/built_at/current·previous 标记/venv ✓✗）
loadn-web release status      # current/previous/git_sha/部署根磁盘可用/仍引用旧 release 的进程
```

### 回滚

```bash
loadn-web rollback            # 回到 previous
loadn-web rollback v0.7.82    # 回到指定版本
# schema 门禁有警告时需加 --yes 确认（没有 --force 开关）
```

### 清理旧版本

```bash
loadn-web release gc --keep 4   # 保留 4 个（保护 current/previous/被进程引用）
```

## 升级流水线（全自动）

```
build（代码仓内，零停机）:
  校验 tag 存在 + 脏树门禁 → git archive tag → 版本对齐校验（pyproject/__init__ == tag）
  → 仓库 ui/ npm build 拷入 → wheelhouse 预热（lock 哈希）→ mv 到 releases/<tag>/
  → 选 ≥3.11 基础解释器建 venv 离线安装（wheelhouse 按 lock 哈希+解释器版本分键）
  → RELEASE.json → 冒烟测试（临时 HOME，不碰生产数据根）

upgrade（[1/5]…[5/5]）:
  preflight（release 布局完整 + venv 可 import + 数据根 config.yaml/var/loadn.db/
            var/server_token 可读 + 部署根磁盘 ≥2G）
  → DB 备份（sqlite backup API → var/backups/db-pre-<目标>.db，保留 3 份；--no-backup 跳过）
  → 默认资产/会话 settings 刷新（失败只告警不阻断）
  → 等 idle（每 30s 轮询 turns 无 queued/running；--wait-idle 0 跳过；超时加 --yes 强切否则退出 2）
  → 活跃 turn 优雅停（stop，可续）
  → 原子换 current 指针（ln -s 临时名 + mv -T rename(2)）
  → sudo -n systemctl restart loadn
  → healthcheck（/api/health 200 + release 版本匹配，默认 90s，带 Bearer token）
  → 升级续跑（v0.7.89）：对 3.5 步优雅停掉的 turn 各投一条「【平台通知】服务刚升级到
            vX…请从中断处继续」（POST /api/sessions/{sid}/messages，mode 随原 turn；
            排除发起会话 LOADN_SESSION_ID；--no-resume 关；投递失败只提示不回滚）
  → 失败自动回滚（翻回 previous + restart + 30s 复验）
```

**停机窗口 = 一次 systemctl restart（秒级）**。turn 子进程分两档：直跑档靠
KillMode=process 幸存 + 收养续跑；沙箱档带 `--die-with-parent`，主进程死=同死——
强切必打断，需用户手动「继续」（故非空闲升级须可见；`--require-idle` 严格模式下
有活跃 turn 直接拒绝升级）。

**「stopped 可续」现在真的会续**（v0.7.89 起；2026-12-08 v0.7.88 发版实证：优雅停
把另一会话的 turn 停在半路，之后只剩一个按钮，要等用户自己发现）：healthcheck
通过后 upgrade 对每个被优雅停的 turn 投一条平台续跑消息（前缀 `【平台通知`，
引擎取「当前任务」时跳过它），mode 随原 turn。发起升级的会话自身不投（环境变量
`LOADN_SESSION_ID`）——`sudo env` 会清环境，从会话内发起时记得显式带上。
`--no-resume` 关闭并点名被停 turn；未能优雅停的（lingering）不在名单，restart 前
已点名。

## 应急恢复（L3——current venv 坏了）

```bash
# 方法 1：loadn-ops wrapper（源码 release/loadn-ops）自动回落 previous
/opt/loadn/bin/loadn-ops rollback

# 方法 2：手动两命令（写死在脑子里的应急卡）
sudo ln -sfn /opt/loadn/releases/v0.7.82 /opt/loadn/current
sudo systemctl restart loadn

# 方法 3：venv 重建（L4——所有 venv 都坏；需 wheelhouse/<lock_hash> 仍在）
loadn-web release repair-venv v0.7.82
```

## L5：极端情况（连 DB 一起退）

```bash
sudo systemctl stop loadn
cp /data/code/workdaddy/var/backups/db-pre-v0.7.83.db \
   /data/code/workdaddy/var/loadn.db
loadn-web rollback v0.7.82
```

仅在出现破坏性 schema 迁移时需要（additive-only 契约下不应发生）。

## 回滚门禁

- `_schema_gate`（ops.py）：读 DB `kv.schema_rev` 与目标 `RELEASE.json` 的
  `schema_rev`，**仅两者都有时比对**；目标 < 当前 → 警告（additive-only：旧代码
  可跑新 schema，多余列无害），需 `--yes` 确认，否则 exit 2；缺任一侧视为同版
  直接放行。没有 `--force` 开关。
- **现状**：`release build` 写的 RELEASE.json 只含 version/git_sha/tag/built_at/
  lock_hash（v0.7.85 起另记 venv 基础解释器 `python`/`python_version`），不记 schema_rev——该门禁对所有现行 release 等于不生效。回滚跨大版本
  前请人工确认目标版本能读当前 DB。

## 退出码

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 2 | preflight/参数失败（未切换）；含脏树门禁、版本未对齐、ops.lock 被持有、门禁未 `--yes` |
| 3 | 已切换但 healthcheck 失败，**已自动回滚** |
| 4 | 回滚也失败（走 L3 应急卡）；rollback 命令 restart/复验失败亦为 4 |
