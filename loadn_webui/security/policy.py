"""确定性权限平面（W1-a）——策略在模型之外，粒度到参数，fail-closed。

单一策略源，三处消费：CLI 网关（执行点 B，本版落地）、PreToolUse 钩子
（执行点 A，`loadn-web policy-check --hook`，W1-b 物化时接入）、
engine 编排层（后续）。任何 AI 评判不参与判定。

分层（v1.1 §6.2：glob 误伤 git show/bash build.sh 的教训）：
- L0 绝对红线：文本+AST 双拦，任何模式（含全自动/定时唤醒）都 block
- L1 模式类：仅 bash AST 参数级匹配（curl/wget 目标域 ∈ egress.allow）
- glob 兜底：文本特征命中只 warn（audit 留痕）不硬拦——误拦率优先

bash 解析：bashlex 保守档（M0）。解析失败 = block（fail-closed）。
"""
from __future__ import annotations

import fnmatch
import json
import re
from dataclasses import dataclass
from datetime import UTC
from pathlib import Path
from urllib.parse import urlsplit

from .audit import audit

# ---------------------------------------------------------------- 决策

ACTION_ALLOW, ACTION_BLOCK, ACTION_WARN = "allow", "block", "warn"


@dataclass
class Decision:
    action: str
    reason: str = ""
    matched: str = ""            # 命中的规则（审计用）

    @property
    def ok(self) -> bool:
        return self.action != ACTION_BLOCK

    def __str__(self) -> str:    # deny 理由回模型（钩子 stderr）的形态
        return f"[policy:{self.action}] {self.reason}"


# ---------------------------------------------------------------- L0 红线

# 文本级正则（AST 展平后对单命令再匹配一次；两路都拦）
_L0_TEXT = [
    (r"\bmkfs(\.\w+)?\b", "格式化文件系统"),
    (r":\(\)\s*\{.*\};\s*:", "fork bomb"),
    (r"\bdd\b[^|;&]*\bof=/dev/(sd|nvme|vd|mmcblk)", "dd 直写块设备"),
    (r"\bchmod\s+(-[a-zA-Z]+\s+)*-?R[a-zA-Z]*\s+777\s+/(?:\s|$)", "全盘开放权限"),
]


def _l0_text():
    """内置红线 ∪ security.hard_blocklist_l0（追加语义——配置清不掉内置表）。"""
    from ..config import CONFIG
    extra = [(p, "hard_blocklist_l0 自定义红线")
             for p in (CONFIG.security.hard_blocklist_l0 or [])]
    return _L0_TEXT + extra


def _l0_cmd_names() -> set[str]:
    from ..config import CONFIG
    return _L0_CMD_NAMES | set(CONFIG.security.l0_extra_cmd_names or ())


def _net_cmds() -> set[str]:
    from ..config import CONFIG
    return set(CONFIG.security.net_cmds) or {"curl", "wget"}


def _warn_globs() -> list[str]:
    from ..config import CONFIG
    return [*_WARN_GLOBS, *(CONFIG.security.glob_warn_patterns or [])]


def _rm_redline(cmd: str) -> bool:
    """rm 递归强删根/家目录：flag 段含 r+f 且首个目标以 / 或 ~ 开头。

    两步判定（正则单段对 flag 重复形态不可靠）：先抓 rm 的 flag 串+首目标，
    再验 r 与 f（含 --recursive/--force 长形）。
    """
    for m in re.finditer(r"\brm\s+((?:-{1,2}[\w-]+\s+)+)(\S+)", cmd):
        flags, target = m.group(1), m.group(2)
        # 拦：根/家目录本体、家目录下、系统目录（/etc /usr /var /boot /lib…）。
        # 放：系统临时区（/tmp /var/tmp /dev/shm）与工作区相对路径
        # （误删由 W6.2 快照回滚兜底，误拦优先级更高）。
        if target.startswith("~"):
            pass                      # ~ 或 ~/… 一律拦
        elif target.startswith("/"):
            tmp = ("/tmp/", "/var/tmp/", "/dev/shm/")
            if target in ("/tmp", "/var/tmp", "/dev/shm") or target.startswith(tmp):
                continue              # 临时区放行
        else:
            continue                  # 相对路径（工作区内）放行
        f = flags.replace("-", "")
        if ("r" in f or "recursive" in flags) and ("f" in f or "force" in flags):
            return True
    return False


_L0_CMD_NAMES = {"mkfs", "mkfs.ext2", "mkfs.ext3", "mkfs.ext4", "mkfs.xfs",
                 "mkfs.btrfs", "mkfs.vfat", "mkfs.ntfs", "mkswap", "wipefs"}

# glob 兜底（只 warn）：管到 shell 的下载执行形态
_WARN_GLOBS = ["*curl*|*sh*", "*wget*|*bash*", "*curl*|*bash*", "*wget*|*sh*",
               "*nc *-e*", "*>/dev/tcp/*"]

# L1：网络类命令的目标域白名单
_NET_CMDS = {"curl", "wget"}


def _egress_policy(cwd) -> tuple[str, list[str]]:
    """hook 侧生效策略（与 proxy._gate 同面——两道门语义对齐的落点）。

    回退链：**会话快照** cwd/.loadn/egress.json（平台物化，含会话
    params.egress 合并档——bwrap 沙箱内 hook 读不到数据根 config.yaml，
    快照在 ws 里随 rw 挂载天然可见）> 进程内 CONFIG（直跑/快照缺席）。
    白名单过统一归一化（带 scheme/端口/通配符的手编条目不再永不匹配）。
    """
    import json as _json

    from ..config import CONFIG
    from .net_policy import normalized_allow
    snap = Path(cwd) / ".loadn" / "egress.json"
    try:
        data = _json.loads(snap.read_text(encoding="utf-8"))
        mode = str(data.get("mode") or CONFIG.security.egress_mode)
        if mode not in ("off", "warn", "enforce"):
            mode = CONFIG.security.egress_mode
        allow = normalized_allow(data.get("allow")
                                 if isinstance(data.get("allow"), list)
                                 else None) or normalized_allow(
            CONFIG.security.egress_allow)
        return mode, allow
    except (OSError, ValueError):
        return (str(CONFIG.security.egress_mode),
                normalized_allow(CONFIG.security.egress_allow))


def _host_allowed(url: str, allow) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    return any(host == a or host.endswith("." + a) for a in allow)


# ---------------------------------------------------------------- bash AST

def _iter_command_words(tree) -> list[list[str]]:
    """展平 bashlex 树（node.kind）的 command 节点 → 词列表（逐命令匹配）。"""
    out: list[list[str]] = []
    if tree is None:
        return out
    if getattr(tree, "kind", None) == "command":
        cmd = []
        for w in getattr(tree, "parts", None) or []:
            k = getattr(w, "kind", None)
            if k == "word":
                cmd.append(getattr(w, "word", ""))
            elif k == "literal":
                cmd.append(getattr(w, "value", ""))
            elif k in ("parameter", "commandsubstitution", "tilde"):
                cmd.append(_first_literal(w) or "")
            elif k == "assign":         # VAR=x cmd 形态：跳过赋值词
                continue
        if cmd:
            out.append(cmd)
        return out
    for sub in getattr(tree, "parts", None) or []:
        out.extend(_iter_command_words(sub))
    return out


def _first_literal(node) -> str:
    for attr in ("value", "word", "text"):
        v = getattr(node, attr, None)
        if isinstance(v, str) and v:
            return v
    parts = getattr(node, "parts", None) or []
    for sub in parts:
        v = _first_literal(sub)
        if v:
            return v
    return ""


# ---------------------------------------------------------------- heredoc 剥体

_HEREDOC_OPEN = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1\s*$")


def _strip_heredoc_bodies(cmd: str) -> str:
    """把「起始符在行尾」的 heredoc 体（含终止行）替换为空串占位。

    语义对齐 bash：体到首个「整行==定界符」止（体内出现定界行即结束，
    非贪婪恰好等价）。剥体后命令可交给 bashlex 常规解析——heredoc 体
    是数据不是命令（裸 <<EOF 本就可解析放行，此处引号定界对齐同权）。
    起始符不在行尾（行内还有 && 等复合形态）不剥——保守留给 fail-closed。
    多个 heredoc 顺序处理；未闭合（无终止行）=不剥（整体返回原串）。
    """
    lines = cmd.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        m = _HEREDOC_OPEN.search(lines[i])
        if m:
            delim = m.group(2)
            head = lines[i][:m.start()].rstrip() + " ''"
            j = i + 1
            while j < len(lines) and lines[j].strip() != delim:
                j += 1
            if j >= len(lines):
                return cmd           # 未闭合：整体不剥（fail-closed 兜底）
            out.append(head)
            i = j + 1
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


# ---------------------------------------------------------------- 主判定

def check_command(cmd: str, *, source: str = "cli") -> Decision:
    """命令级策略判定（Bash 工具/CLI 网关共用）。

    source: cli | hook | engine（审计标记判定来源）
    """
    cmd = (cmd or "").strip()
    if not cmd:
        return Decision(ACTION_ALLOW)

    # 1) L0 文本层（内置 ∪ hard_blocklist_l0 追加）
    if _rm_redline(cmd):
        d = Decision(ACTION_BLOCK, "递归强删根/家目录（L0 红线）", matched="rm-rf")
        _audit_decision(d, cmd, source)
        return d
    for pat, why in _l0_text():
        if re.search(pat, cmd):
            d = Decision(ACTION_BLOCK, f"{why}（L0 红线）", matched=pat)
            _audit_decision(d, cmd, source)
            return d

    # 1.5) canary 外渗检测（W5.5；security.canary_enabled 可关——关=失去
    # 检测面，物理层仍在 egress enforce）：内容命中蜜罐值 → block
    try:
        from ..config import CONFIG as _cfg
        from . import canary as _canary
        tok = _canary.hit(cmd) if _cfg.security.canary_enabled else None
        if tok:
            d = Decision(ACTION_BLOCK, f"外发内容含 canary 蜜罐值（{tok[:10]}…）"
                         "——疑似数据外渗，会话已熔断", matched="canary")
            _audit_decision(d, cmd, source)
            audit("canary_hit", {"token": tok[:12] + "…", "subject": cmd[:200],
                                 "source": source})
            return d
    except Exception:                                  # noqa: BLE001
        pass                                            # canary 不可用不阻塞判定

    # 2) bash AST（保守档：解析失败 = block）
    try:
        import bashlex
        trees = bashlex.parse(cmd)
    except Exception:                                  # noqa: BLE001
        # 引号定界 heredoc（<<'EOF'）bashlex 不支持——先尝试剥体重解析：
        # heredoc 体=纯数据（与裸 <<EOF 可解析放行的既有语义对齐：命令词
        # 分析照常跑在剥体后的命令上，无新增绕过面；裸定界本就到不了这）。
        # 剥后仍不可解析 → 保持 fail-closed block。
        stripped = _strip_heredoc_bodies(cmd)
        if stripped != cmd:
            try:
                trees = bashlex.parse(stripped)
            except Exception:                          # noqa: BLE001
                trees = None
            if trees is not None:
                audit("permission_decision", {
                    "action": "allow", "matched": "heredoc_stripped_reparse",
                    "subject": stripped[:200], "source": source})
                cmd = stripped        # 后续 L1+/L0 全量分析作用于剥体命令
            else:
                d = Decision(ACTION_BLOCK, "bash 解析失败（fail-closed）",
                             matched="parse")
                _audit_decision(d, cmd, source)
                return d
        else:
            # 非 heredoc 形态（$((1<<3)) 算术位移等）：通用 fail-closed
            # 文案；真 heredoc 剥不了（起始符不在行尾/嵌套怪形态）定向改道
            # Write/Edit（受治理的文件写路径：diff/审计/LSP 回注）。
            if re.search(r"<<-?\s*['\"A-Za-z_]", cmd):
                d = Decision(ACTION_BLOCK,
                             "命令含 heredoc（<<），bash 解析器不可解析"
                             "（fail-closed 已拦）——写文件请改用 Write/Edit "
                             "工具（受治理路径，先 Read 再写）",
                             matched="heredoc")
            else:
                d = Decision(ACTION_BLOCK, "bash 解析失败（fail-closed）",
                             matched="parse")
            _audit_decision(d, cmd, source)
            return d

    # L1 网络门与 proxy._gate 同面（两道门语义对齐）：off/warn 档不在这里
    # 拦网络命令——warn 由 proxy 层记事件放行，off 全放；只有 enforce 才
    # 在命令级预检（agent 提前拿到可读拒绝文案自救，省一次执行）
    egress_mode, allow = _egress_policy(Path.cwd())
    for words in _iter_command_words(trees[0] if trees else None):
        if not words:
            continue
        name = Path(words[0]).name
        # L0 命令名级（内置 ∪ l0_extra_cmd_names）
        if name in _l0_cmd_names():
            d = Decision(ACTION_BLOCK, f"{words[0]}（L0 红线命令）", matched=name)
            _audit_decision(d, cmd, source)
            return d
        # L1 网络类（net_cmds 可调）：目标域 ∈ egress.allow
        if name in _net_cmds() and egress_mode == "enforce":
            urls = [w for w in words[1:]
                    if w.startswith(("http://", "https://")) or
                    (not w.startswith("-") and "." in w and "/" in w)]
            for u in urls:
                if not _host_allowed(u, allow):
                    d = Decision(ACTION_BLOCK,
                                 f"{name} 目标域不在出口白名单: {u}——改走 server 侧抓取"
                                 f"通道 \"$LOADN_CLI\" r fetch <url>；要把该域加入直连白名单："
                                 f"config.yaml security.egress_allow（改后重启生效）",
                                 matched=u)
                    _audit_decision(d, cmd, source)
                    return d

    # 3) glob 兜底（内置 ∪ glob_warn_patterns）：只 warn
    for g in _warn_globs():
        if fnmatch.fnmatch(cmd, "*" + g + "*"):
            d = Decision(ACTION_WARN, f"命中下载执行形态特征（{g}）——放行留痕",
                         matched=g)
            _audit_decision(d, cmd, source)
            return d

    return Decision(ACTION_ALLOW)


# ---------------------------------------------------------------- 路径判定

_SENSITIVE_PATH_PATTERNS = [
    "var/vault.json", "var/vault.enc", "var/loadn.db", "var/audit.db",
    "config.yaml", "config.yaml.example",
    ".ssh/*", ".aws/*", ".claude/.credentials.json", ".loadn/config.json",
]
_SENSITIVE_ABS = ("/proc/self/environ",)


def _sensitive_patterns() -> list[str]:
    """内置敏感路径 ∪ security.sensitive_path_patterns（追加语义）。"""
    from ..config import CONFIG
    return [*_SENSITIVE_PATH_PATTERNS,
            *(CONFIG.security.sensitive_path_patterns or [])]


def _sensitive_abs() -> set[str]:
    from ..config import CONFIG
    return set(_SENSITIVE_ABS) | set(
        CONFIG.security.sensitive_abs_paths or ())


def check_path(path: str) -> Decision:
    """敏感路径黑名单（W3.4 双保险的无沙箱侧；沙箱物理不挂载为主）。

    相对平台数据根与用户家目录的关键路径：读/写目标命中即 block。
    """
    p = (path or "").strip()
    if not p:
        return Decision(ACTION_ALLOW)
    if p in _sensitive_abs():
        d = Decision(ACTION_BLOCK, f"敏感路径（{p}）", matched=p)
        _audit_decision(d, p, "path")
        return d
    norm = p.replace("\\", "/")
    parts = [x for x in norm.split("/") if x not in ("", ".")]
    for pat in _sensitive_patterns():
        segs = [x for x in pat.split("/") if x]
        n = len(segs)
        for i in range(len(parts) - n + 1):
            window = parts[i:i + n]
            if all(fnmatch.fnmatch(w, s) for w, s in zip(window, segs)):
                d = Decision(ACTION_BLOCK, f"敏感路径（{pat}）", matched=pat)
                _audit_decision(d, p, "path")
                return d
    return Decision(ACTION_ALLOW)


# ---------------------------------------------------------------- W6.2 快照

def _snapshot_before_write(target: str) -> None:
    """Write/Edit 写路径前把原文件快照到 <cwd>/.snapshots/<点>/<rel>。

    内容寻址幂等（同点同文件只存一份）；恢复前先快照现状（rollback-pre）。
    Bash 写目标不可静态知——该面靠 .snapshots 挂 tmpfs（沙箱）+ 快照点内
    人工核对（诚实边界，v1.1 §6.7）。
    """
    import shutil as _sh
    from datetime import datetime as _dt
    t = Path(target)
    if not t.is_file():
        return                                   # 新建文件无原版可快照
    try:
        import hashlib as _hl
        ws = Path.cwd()
        rel = t.resolve().relative_to(ws)
        if any(p == ".." for p in rel.parts):
            return                               # 工作区外不快照（沙箱兜底）
        digest = _hl.sha256(t.read_bytes()).hexdigest()[:16]
        point = _dt.now().strftime("%Y%m%d-%H%M%S")
        dst = ws / ".snapshots" / point / f"{rel}::{digest}"
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            _sh.copy2(t, dst)
    except (OSError, ValueError):
        pass                                     # 快照失败不阻断写（尽力而为）


def list_snapshots(ws: Path) -> list[dict]:
    """快照点清单（点/文件数/时间），供回滚 UI。"""
    root = ws / ".snapshots"
    if not root.exists():
        return []
    out = []
    for point in sorted(root.iterdir()):
        if not point.is_dir():
            continue
        files = list(point.rglob("*"))
        out.append({"point": point.name, "files": len([f for f in files if f.is_file()])})
    return out


def rollback(ws: Path, point: str) -> dict:
    """把快照点内全部文件恢复回工作区（恢复前现状先快照到 rollback-pre 点）。"""
    import shutil as _sh
    from datetime import datetime as _dt
    src_dir = ws / ".snapshots" / point
    if not src_dir.is_dir():
        return {"ok": False, "error": f"快照点不存在: {point}"}
    pre = ws / ".snapshots" / (_dt.now().strftime("rollback-pre-%Y%m%d-%H%M%S"))
    restored = []
    for f in sorted(src_dir.rglob("*::*")):
        if not f.is_file():
            continue
        rel_with_digest = f.relative_to(src_dir)
        rel = Path(str(rel_with_digest).rsplit("::", 1)[0])
        dst = ws / rel
        if dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            pre_dst = pre / rel
            pre_dst.parent.mkdir(parents=True, exist_ok=True)
            _sh.copy2(dst, pre_dst)               # 现状先快照（可再回滚）
        dst.parent.mkdir(parents=True, exist_ok=True)
        _sh.copy2(f, dst)
        restored.append(str(rel))
    from .audit import audit as _audit
    _audit("rollback", {"point": point, "restored": restored[:50]})
    return {"ok": True, "restored": restored, "pre_snapshot": pre.name}


# ---------------------------------------------------------------- 审计

def _audit_decision(d: Decision, subject: str, source: str) -> None:
    audit("permission_decision",
          {"action": d.action, "reason": d.reason, "rule": d.matched,
           "source": source, "subject": subject[:500]})


# ---------------------------------------------------------------- CLI 网关

def cli_gateway(argv_words: list[str], subcommand: str) -> Decision:
    """资源 CLI（loadn-web r …）执行点 B：全 argv 过 L0 + 网络类目标域。

    中介与直连分治（「封网络不封能力」）：
    - fetch/search 是宿主中介 GET（resources._ssrf_check 拦内网/敏感域 +
      只回提取正文 + 审计/缓存）——不吃直连白名单，宽进；
    - browser 是富通道（CDP 真浏览器可登录/POST）——保守沿用直连白名单；
    - 直连（Bash curl/wget）由 check_command 的 L1 段守，语义不变。
    irreversible 子命令（mail/sms/pay/...）的确认码门在 W1-2（approvals）。
    """
    from .approve import R_GATED_COMMANDS
    sig = " ".join(argv_words)
    d = check_command(sig, source="cli-gateway")
    if not d.ok:
        return d
    if subcommand == "browser":
        urls = [w for w in argv_words if w.startswith(("http://", "https://"))]
        egress_mode, allow = _egress_policy(Path.cwd())
        if egress_mode == "enforce":
            for u in urls:
                if not _host_allowed(u, allow):
                    d = Decision(ACTION_BLOCK,
                                 f"{subcommand} 目标域不在白名单: {u}",
                                 matched=u)
                    _audit_decision(d, sig, "cli-gateway")
                    return d
    if subcommand in R_GATED_COMMANDS:
        # 不可逆子命令网关告警（W1-2 已上线：确认码门在 CLI _approval_gate，
        # 此处=网关层旁证留痕）。G5 修复：旧比对 irreversible_tools
        # （action_type 词汇）与 rcmd（"account"）不匹配，对 account 永不
        # 命中；2026-11-16 起单一真源 approve.R_GATED_COMMANDS。
        audit("permission_decision",
              {"action": "warn", "source": "cli-gateway",
               "reason": f"{subcommand}=不可逆工具"
                         f"（{R_GATED_COMMANDS[subcommand]}），"
                         "确认码门在 _approval_gate（W1-2）",
               "subject": sig[:500]})
    return Decision(ACTION_ALLOW)


def _hook_sidelog(tool: str, inp: dict, d: Decision) -> None:
    """沙箱内 hook 判定侧车：append 到 <cwd>/.loadn-hook-audit.jsonl。

    沙箱不挂平台 var/（设计）——hook 无法直写审计库；宿主侧 engine._finish
    回收本文件入账（_drain_hook_audit）。fail-soft：写失败不影响判定。
    """
    if d.action == ACTION_ALLOW:
        return                                        # 只留 block/warn 痕
    try:
        from datetime import datetime as _dt
        entry = {"ts": _dt.now(UTC).isoformat(timespec="seconds"),
                 "tool": tool,
                 "subject": json.dumps(inp, ensure_ascii=False, default=str)[:300],
                 "action": d.action, "reason": d.reason}
        with open(".loadn-hook-audit.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError:
        pass


# ---------------------------------------------------------------- 钩子执行体

def _plan_round_active() -> bool:
    """规划轮标记是否生效（2026-11-23）：引擎在 plan 轮 spawn 前写
    <工作区>/.loadn/plan-round.json、收尾清除（带过期兜底）；hook 以工作区
    为 cwd 执行。文件在但读不出/缺 exp → 仍视为生效（fail-closed：标记在
    即 plan 轮信号，误拦只影响该工作区到过期；引擎层另有工具面硬禁）。"""
    import json as _json
    import os as _os
    import time as _time
    from pathlib import Path as _P
    try:
        p = _P(_os.getcwd()) / ".loadn" / "plan-round.json"
        if not p.exists():
            return False
        try:
            exp = float((_json.loads(p.read_text()) or {}).get("exp") or 0)
        except (ValueError, OSError):
            exp = p.stat().st_mtime + 1800          # 损坏：按 mtime+30min 兜底
        return exp == 0 or exp > _time.time()
    except Exception:                               # noqa: BLE001 — 无法判定=不激活
        return False


def policy_check_hook(stdin_json: str) -> int:
    """`loadn-web policy-check --hook`：PreToolUse 钩子（W1-b 物化时接入）。

    stdin: {"tool_name": "...", "tool_input": {...}}
    exit 2 = block（stderr 回模型）；exit 0 = 放行。

    规划轮只读门（2026-11-23）：plan 轮内写工具/子代理派发一律拒；Bash
    过 bash_policy.readonly_verdict 白名单门（引擎层另有 --disallowedTools
    硬禁，本层覆盖引擎原生工具面与 CLI 网关两条路径，双保险）。"""
    import json
    import sys
    try:
        payload = json.loads(stdin_json or "{}")
    except json.JSONDecodeError:
        print("policy-check: 输入非 JSON（fail-closed）", file=sys.stderr)
        return 2
    # 双字段名兼容：claude CLI（tool_name/tool_input）与 loadn 引擎（tool/input）
    tool = (payload.get("tool_name") or payload.get("tool") or "").lower()
    inp = payload.get("tool_input") or payload.get("input") or {}
    plan_round = _plan_round_active()
    _PLAN_HINT = "——本轮只规划：请把它写进计划的步骤/验证项，批准后的执行轮再做"
    if tool == "bash":
        cmd = str(inp.get("command") or "")
        if plan_round:
            from loadn.bash_policy import readonly_verdict
            rv = readonly_verdict(cmd)
            if rv.decision != "allow":
                d = Decision(ACTION_BLOCK, rv.reason + _PLAN_HINT)
            else:
                d = check_command(cmd, source="hook")     # 只读命令仍过既有红线
        else:
            d = check_command(cmd, source="hook")
    elif tool in ("write", "edit", "multiedit", "notebookedit", "task"):
        if plan_round:
            d = Decision(ACTION_BLOCK, f"规划轮只读：{tool} 不可用" + _PLAN_HINT)
        elif tool in ("write", "edit", "multiedit"):
            target = str(inp.get("file_path") or inp.get("path") or "")
            d = check_path(target)
            if d.ok:
                _snapshot_before_write(target)       # W6.2 写前快照（回滚底座）
        else:                                       # notebookedit/task：无既有守卫
            d = Decision(ACTION_ALLOW)
    elif tool == "read":
        d = check_path(str(inp.get("file_path") or inp.get("path") or ""))
    else:
        d = Decision(ACTION_ALLOW)
    _hook_sidelog(tool, inp, d)                  # 沙箱内审计侧车（宿主回收）
    if not d.ok:
        print(f"{d}", file=sys.stderr)
        return 2
    return 0
