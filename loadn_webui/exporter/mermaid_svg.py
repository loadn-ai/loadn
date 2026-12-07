"""mermaid 服务端预渲染（v0.7.88）：把 ```mermaid 块在本机 headless
Chrome/Chromium 里一次渲染成 SVG 字符串，供 exporter 内嵌到 html。

为什么不再只靠客户端 JS（v0.7.65–68 的 mmd-boot.js 路线）：分享页出图要同时
满足「浏览器执行 CSP sandbox 里的脚本 + 'self' 命中 + CDN 5.5MB 脚本可达
（或回退站内）」——任一环节因浏览器/网络/内核而异就只剩代码块；html 产物
分享页 CSP sandbox 禁脚本更是永远不渲染。预渲染后分享页/预览/导出 html
零 JS、零外链、任何内核都看得到图；渲染器不可用（PyPI 用户无浏览器）时
原样回退 boot 脚本路线，行为不退化。

渲染器 = 系统 Chrome/Chromium 可执行文件（``$LOADN_MERMAID_CHROME`` 指定
优先）+ 包内 exporter/static/mermaid.min.js（release build 时拷入；源码树
走 ui/node_modules）。临时 file:// 页 + ``--dump-dom``：一次性串行渲染全部
块，结果以转义文本落在 <pre> 里带回（不解析嵌套 DOM）；``--virtual-time-
budget`` 让异步链跑完才 dump。加固：chrome 自带沙箱保持开启、
``--host-resolver-rules=MAP * ~NOTFOUND`` 整页断网（产物里的外链引不出
请求）、子进程独立进程组超时整组回收。

产物内容不可信：带回的 SVG 经 sanitize_svg 白名单重建后才内嵌（svg 标签/
属性白名单、事件属性全剥、href 仅 #片段、CSS 去 @import 与非 # 的 url()）。
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from html import escape, parser
from pathlib import Path

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- 上限与开关
MAX_BLOCKS = 60            # 每文档最多预渲染块数（超出整体不预渲染）
MAX_SRC_CHARS = 20_000     # 单块源码上限（超大图交渲染超时兜底）
RENDER_TIMEOUT_S = 30      # chrome 子进程 wall 超时
_VIRTUAL_BUDGET_MS = 20_000
_CACHE_MAX = 512
_FAIL_STREAK_MAX = 3       # 连续失败这么多次 → 熔断
_FAIL_COOLDOWN_S = 600     # 熔断时长：期间直接回退脚本路线，不再起子进程

_lock = threading.Lock()
_cache: OrderedDict[str, str | None] = OrderedDict()   # sha1(src) → svg | None(语法错)
_gate = threading.BoundedSemaphore(2)                  # 同时最多 2 个 chrome
_found: dict[str, str | None] = {}                     # 探测缓存
_fuse: dict[str, float] = {"streak": 0, "until": 0.0}  # 熔断器（渲染器连续失败）


def _reset_cache() -> None:
    """测试用：清探测/结果缓存与熔断器（monkeypatch 环境变量/候选后重新探测）。"""
    with _lock:
        _cache.clear()
        _found.clear()
        _fuse["streak"], _fuse["until"] = 0, 0.0


def _fuse_open() -> bool:
    """熔断器是否放行（冷却期内的每个请求都白等一次子进程超时——生产上
    chrome 一坏就会这样拖垮分享路由，连续失败后直接回退）。"""
    return time.monotonic() >= _fuse["until"]


def _note_render(ok: bool) -> None:
    with _lock:
        if ok:
            _fuse["streak"] = 0
            return
        _fuse["streak"] += 1
        if _fuse["streak"] >= _FAIL_STREAK_MAX:
            _fuse["until"] = time.monotonic() + _FAIL_COOLDOWN_S
            log.warning("mermaid 预渲染连续失败 %s 次，熔断 %ss（期间回退脚本路线）",
                        _fuse["streak"], _FAIL_COOLDOWN_S)


def find_chrome() -> str | None:
    """系统 Chrome/Chromium 可执行文件；找不到返回 None（= 预渲染不可用）。"""
    if "chrome" in _found:
        return _found["chrome"]
    env = os.environ.get("LOADN_MERMAID_CHROME", "").strip()
    cands: list[str] = []
    if env:
        cands.append(env)
    cands += [shutil.which(n) or "" for n in (
        "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
        "chrome", "microsoft-edge", "msedge")]
    cands += [
        "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium", "/usr/bin/chromium-browser", "/snap/bin/chromium",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    exe = next((c for c in cands if c and os.path.isfile(c)), None)
    _found["chrome"] = exe
    return exe


def find_lib() -> Path | None:
    """mermaid UMD 单文件：包内 exporter/static 优先（release），源码树
    ui/node_modules 回落（开发态）。"""
    if "lib" in _found:
        p = _found["lib"]
        return Path(p) if p else None
    from ..config import CODE_ROOT
    here = Path(__file__).resolve().parent / "static" / "mermaid.min.js"
    cands = [here, CODE_ROOT / "ui" / "node_modules" / "mermaid" / "dist" / "mermaid.min.js"]
    lib = next((c for c in cands if c.is_file()), None)
    _found["lib"] = str(lib) if lib else ""
    return lib


def available() -> bool:
    """预渲染可用 = 未被显式关闭（LOADN_MERMAID_PRERENDER=0，测试树默认关，
    仅真渲染集成用例显式开）+ 浏览器可执行文件 + mermaid 库都在。"""
    off = os.environ.get("LOADN_MERMAID_PRERENDER", "").strip().lower()
    if off in ("0", "off", "false", "no"):
        return False
    return bool(find_chrome()) and find_lib() is not None


# ---------------------------------------------------------------- 块提取
_FENCE_RE = re.compile(
    r"^(?P<indent>[ ]{0,3})(?P<fence>`{3,}|~{3,})mermaid[^\n]*\n"
    r"(?P<code>.*?)"
    r"\n[ ]{0,3}(?P=fence)[`~]*[ \t]*(?=\n|$)",
    re.S | re.M)


@dataclass(frozen=True)
class Block:
    start: int
    end: int
    code: str
    indent: int


def extract_blocks(md_text: str) -> list[Block]:
    """与 python-markdown fenced_code 对齐：缩进 ≤3 空格的 ``` / ~~~ mermaid
    围栏（起始围栏后可跟属性串，结束围栏同字符不短于起始）。引用块/列表内
    缩进 ≥4 的不算（markdown 也不当代码围栏）。code 已去除围栏缩进；
    indent 留给调用方拼占位行（保持列表项归属）。"""
    out: list[Block] = []
    for m in _FENCE_RE.finditer(md_text):
        code, indent = m.group("code"), len(m.group("indent"))
        if indent:
            lines = code.split("\n")
            code = "\n".join(ln[indent:] if ln[:indent].strip() == "" else ln.lstrip()
                             for ln in lines)
        out.append(Block(m.start(), m.end(), code, indent))
    return out


# ---------------------------------------------------------------- SVG 消毒
_CANON = {"foreignobject": "foreignObject", "lineargradient": "linearGradient",
          "radialgradient": "radialGradient", "clippath": "clipPath",
          "textpath": "textPath", "fedropshadow": "feDropShadow",
          "fegaussianblur": "feGaussianBlur", "feoffset": "feOffset",
          "feblend": "feBlend", "feflood": "feFlood", "fecomposite": "feComposite",
          "femerge": "feMerge", "femergenode": "feMergeNode",
          "fecolormatrix": "feColorMatrix",
          "fecomponenttransfer": "feComponentTransfer", "fefunca": "feFuncA",
          "fefuncb": "feFuncB", "fefuncg": "feFuncG", "fefuncr": "feFuncR"}
_SVG_TAGS = {
    "svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
    "text", "tspan", "textpath", "defs", "marker", "pattern", "style", "title",
    "desc", "filter", "fedropshadow", "fegaussianblur", "feoffset", "feblend",
    "feflood", "fecomposite", "femerge", "femergenode", "fecolormatrix",
    "fecomponenttransfer", "fefunca", "fefuncb", "fefuncg", "fefuncr",
    "lineargradient", "radialgradient", "stop", "clippath", "mask", "symbol",
    "use", "foreignobject",
    # foreignObject 内的节点标签（xhtml）
    "div", "span", "p", "br", "b", "strong", "i", "em", "code", "small",
    "table", "thead", "tbody", "tr", "th", "td", "ul", "ol", "li",
}
_VOID_SVG = {"br"}   # html 空元素（无自闭合写法时也不补闭合）
_DROP_ALL = {"script", "iframe", "object", "embed"}             # 整段丢
_DROP_EMPTY = {"image", "animate", "set", "animatetransform",   # 空元素：直接丢
               "animatemotion"}
_SVG_ATTRS = {
    "id", "class", "style", "transform", "d", "x", "y", "x1", "y1", "x2", "y2",
    "width", "height", "viewbox", "rx", "ry", "cx", "cy", "r", "points",
    "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity",
    "stroke-dasharray", "stroke-dashoffset", "stroke-linecap", "stroke-linejoin",
    "opacity", "stop-color", "stop-opacity", "marker-end", "marker-start", "marker-mid", "markerwidth",
    "markerheight", "markerunits", "refx", "refy", "orient",
    "font-family", "font-size", "font-weight", "font-style", "text-anchor",
    "dominant-baseline", "alignment-baseline", "dx", "dy", "rotate", "lengthadjust",
    "textlength", "clip-path", "clip-rule", "filter", "mask", "flood-color",
    "flood-opacity", "stddeviation", "in", "in2", "result", "mode", "type",
    "values", "tablevalues", "slope", "intercept", "amplitude", "exponent",
    "gradientunits", "gradienttransform", "spreadmethod", "patternunits",
    "patterncontentunits", "patterntransform", "preserveaspectratio", "xmlns",
    "xmlns:xlink", "href", "xlink:href", "role", "aria-roledescription",
    "aria-label", "tabindex", "startoffset", "method", "spacing", "name",
    "display", "visibility", "color", "letter-spacing", "word-spacing",
    "paint-order", "shape-rendering", "text-rendering", "vector-effect",
    "data-id", "data-et", "data-edge", "data-from", "data-to", "data-points",
    "data-look", "data-type",
}
_CSS_UNSAFE = re.compile(
    r"@import|@charset|@namespace|@document|expression\s*\(|behavior\s*:|-moz-binding|"
    r"javascript:", re.I)
# 逐段移除（不按分号重组——那会丢分号破坏相邻声明）
_CSS_STRIP = [
    re.compile(r"@(import|charset|namespace|document)[^;{}]*[;{]?", re.I),
    re.compile(r"expression\s*\([^)]*\)?", re.I),
    re.compile(r"(behavior|-moz-binding)\s*:[^;}]*;?", re.I),
    re.compile(r"javascript:[^;}]*;?", re.I),
]
_CSS_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.S | re.I)


def _clean_css(css: str) -> str:
    """SVG 内 CSS：禁 @import/表达式/行为绑定；url() 仅放行 #片段。"""
    css = css.replace("<", "")
    if _CSS_UNSAFE.search(css):
        for rx in _CSS_STRIP:
            css = rx.sub("", css)
    if _CSS_UNSAFE.search(css):
        return ""

    def _url(m: re.Match) -> str:
        u = m.group(2).strip()
        return m.group(0) if u.startswith("#") else "none"
    return _CSS_URL.sub(_url, css)


def _clean_attr(k: str, v: str) -> str | None:
    """白名单属性：on*/未知丢；href 仅 #；style 做 CSS 消毒；其余含非 # url() 丢。"""
    k = k.lower()
    if k.startswith("on") or k not in _SVG_ATTRS:
        return None
    v = v or ""
    if k in ("href", "xlink:href") and not v.startswith("#"):
        return None
    if k == "style":
        v = _clean_css(v)
        return v or None
    for _, u in _CSS_URL.findall(v):
        if not u.strip().startswith("#"):
            return None
    return v


def sanitize_svg(svg: str) -> str:
    """白名单重建 SVG：非白名单标签剥壳留内容；on*/未知属性删；href 仅
    #片段；style 元素/属性做 CSS 消毒；文本与属性值转义输出。"""
    out: list[str] = []
    skip = 0                 # script/iframe/object/embed 整段丢的嵌套深度
    style_buf: list[str] = []
    state = {"style": False}

    class _S(parser.HTMLParser):
        def _open(self, tag, attrs) -> bool:
            nonlocal skip
            if tag in _DROP_ALL:
                skip += 1
                return False
            if skip or tag in _DROP_EMPTY:
                return False
            if tag not in _SVG_TAGS:
                return False                      # 剥壳留内容
            keep = []
            for k, v in attrs:
                cv = _clean_attr(k, v or "")
                if cv is not None:
                    keep.append(f'{k.lower()}="{escape(cv, quote=True)}"')
            name = _CANON.get(tag, tag)
            if tag == "style":
                state["style"] = True
                style_buf.clear()
                return False
            out.append(f"<{name}{' ' + ' '.join(keep) if keep else ''}>")
            return True

        def handle_starttag(self, tag, attrs):
            self._open(tag, attrs)

        def handle_startendtag(self, tag, attrs):
            if self._open(tag, attrs):            # 自闭合：开标签改写为 />
                out[-1] = out[-1][:-1] + " />"

        def handle_endtag(self, tag):
            nonlocal skip
            if tag in _DROP_ALL:
                if skip:
                    skip -= 1
                return
            if skip or tag not in _SVG_TAGS or tag in _DROP_EMPTY or tag in _VOID_SVG:
                return
            if tag == "style":
                css = _clean_css("".join(style_buf))
                state["style"] = False
                if css:
                    out.append(f"<style>{css}</style>")
                return
            out.append(f"</{_CANON.get(tag, tag)}>")

        def handle_data(self, data):
            if skip:
                return
            if state["style"]:
                style_buf.append(data)
            else:
                out.append(escape(data, quote=False))

    p = _S(convert_charrefs=True)
    p.feed(svg)
    p.close()
    return "".join(out)


# ---------------------------------------------------------------- 渲染
_PAGE = """<!doctype html><html><head><meta charset="utf-8">
<style>body{{font-family:"Noto Sans SC","PingFang SC","Microsoft YaHei","Segoe UI",sans-serif}}</style>
<script src="file://{lib}"></script></head><body>
{slots}
<script>
mermaid.initialize({{ startOnLoad: false, securityLevel: 'strict', theme: 'default',
  fontFamily: '"Noto Sans SC","PingFang SC","Microsoft YaHei","Segoe UI",sans-serif',
  flowchart: {{ htmlLabels: false, useMaxWidth: true, padding: 14 }} }});
var SRC = {sources};
var chain = Promise.resolve();
SRC.forEach(function (src, i) {{
  chain = chain.then(function () {{
    return mermaid.render({tag} + '-' + i, src).then(function (r) {{
      var box = document.createElement('div'); box.innerHTML = r.svg;
      for (const fo of box.querySelectorAll('foreignObject')) {{
        const div = fo.querySelector('div, span, p'); if (!div) continue;
        const need = Math.ceil(div.getBoundingClientRect().height);
        const have = Math.ceil(fo.getBoundingClientRect().height);
        if (need > have) {{
          const grow = need - have;
          fo.setAttribute('height', String(Number(fo.getAttribute('height') || 0) + grow));
          const rect = (fo.closest('.node') || fo.parentElement)?.querySelector?.('rect');
          if (rect) {{
            rect.setAttribute('y', String(Number(rect.getAttribute('y') || 0) - grow / 2));
            rect.setAttribute('height', String(Number(rect.getAttribute('height') || 0) + grow));
          }}
        }}
      }}
      var pre = document.getElementById('mm-out-' + i);
      pre.textContent = box.innerHTML; pre.setAttribute('data-ok', '1');
    }}).catch(function (e) {{
      var pre = document.getElementById('mm-out-' + i);
      pre.setAttribute('data-err', String((e && e.message) || e).slice(0, 300));
    }});
  }});
}});
chain.then(function () {{ document.documentElement.setAttribute('data-done', '1'); }});
</script></body></html>"""


def _js_str(s: str) -> str:
    """JSON 风格字符串字面量（</ 与 <!-- 防提前闭合 script）。"""
    s = s.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
    s = s.replace("\r", "").replace("</", "<\\/").replace("<!--", "<\\!--")
    return f'"{s}"'


def _dump_results(dom: str) -> list[str | None]:
    """从 dump-dom 输出按 id 序取回 <pre id="mm-out-i"> 的文本（转义已还原）。"""
    res: dict[int, str | None] = {}
    cur = -1

    class _R(parser.HTMLParser):
        def handle_starttag(self, tag, attrs):
            nonlocal cur
            a = dict(attrs)
            if tag == "pre" and a.get("id", "").startswith("mm-out-"):
                cur = int(a["id"].rsplit("-", 1)[1])
                res[cur] = None if a.get("data-err") else ""

        def handle_endtag(self, tag):
            nonlocal cur
            if tag == "pre":
                cur = -1

        def handle_data(self, data):
            if cur >= 0 and res.get(cur) == "":
                res[cur] = data
    r = _R(convert_charrefs=True)
    r.feed(dom)
    r.close()
    n = max(res) + 1 if res else 0
    return [res.get(i) or None for i in range(n)]


# Linux 经极小 python 包装启动（父进程=服务进程 fork 出的子进程，单线程）：
# PR_SET_PDEATHSIG=1 → 父进程（服务）死亡时内核自动 SIGKILL 渲染进程（防泄漏）；
# 随后 execv 换成 chrome（pid 不变 → 仍是本进程组首进程，killpg 可整组回收）。
# 不用 preexec_fn：服务是多线程进程，fork 后在子进程里跑 ctypes 有死锁风险。
_WRAP = ("import ctypes, signal, sys\n"
         "ctypes.CDLL(None).prctl(1, signal.SIGKILL)\n"
         "os = __import__('os')\n"
         "os.execv(sys.argv[1], [sys.argv[1]] + sys.argv[2:])\n")


def _spawn(cmd: list[str], stdout) -> subprocess.Popen:
    argv = [sys.executable, "-c", _WRAP, *cmd] if sys.platform.startswith("linux") else cmd
    return subprocess.Popen(argv, stdout=stdout, stderr=subprocess.DEVNULL,
                            start_new_session=True)   # 新进程组：首进程 pid = 组 id


def _kill_group(proc: subprocess.Popen) -> None:
    """整组回收（仅超时路径调用）：chrome 的 renderer/gpu 子进程同组。"""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    if proc.poll() is None:
        try:
            proc.kill()
        except Exception:                              # noqa: BLE001
            pass


def _run_chrome(sources: Sequence[str]) -> list[str | None]:
    """起一个 headless chrome 渲染全部块；任一环节失败抛异常（调用方回退）。

    stdout 落临时文件、只等 chrome 主进程退出：走管道要读到 EOF，而 EOF 取决于
    所有持有写端的进程——chrome 派生的脱离进程（crashpad 等）会让 communicate
    永远等不到（CI webui job 被拖到超时的形态），等主进程则不受影响。"""
    chrome, lib = find_chrome(), find_lib()
    if not chrome or lib is None:
        raise RuntimeError("mermaid 预渲染不可用：缺少浏览器或 mermaid.min.js")
    tag = "'mmd-" + secrets.token_hex(3) + "'"
    slots = "".join(f'<pre id="mm-out-{i}"></pre>' for i in range(len(sources)))
    srcs_js = "[" + ",".join(_js_str(s) for s in sources) + "]"
    with tempfile.TemporaryDirectory(prefix="loadn-mmd-") as td:
        page = Path(td) / "r.html"
        page.write_text(_PAGE.format(lib=lib, slots=slots, tag=tag, sources=srcs_js),
                        encoding="utf-8")
        cmd = [chrome, "--headless=new", "--disable-gpu", "--no-first-run",
               "--no-default-browser-check", "--disable-extensions",
               "--disable-background-networking", "--disable-sync",
               "--disable-component-update", "--disable-default-apps",
               "--disable-dev-shm-usage",          # /dev/shm 小的容器里 chrome 会崩
               "--disable-crash-reporter", "--disable-breakpad", "--noerrdialogs",
               "--host-resolver-rules=MAP * ~NOTFOUND",
               f"--user-data-dir={td}/ud", "--window-size=1280,900",
               f"--virtual-time-budget={_VIRTUAL_BUDGET_MS}",
               f"--timeout={_VIRTUAL_BUDGET_MS + 5000}",   # chrome 自身兜底：到点自行退出
               "--dump-dom", page.as_uri()]
        dom_path = Path(td) / "dom.html"
        with open(dom_path, "wb") as out:
            proc = _spawn(cmd, out)
            try:
                rc = proc.wait(timeout=RENDER_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                _kill_group(proc)         # 仅超时路径整组回收（正常退出不再碰 pid：
                proc.wait()               #  组 id 可能已被回收复用）
                raise TimeoutError("mermaid 预渲染超时") from None
        dom = dom_path.read_text(encoding="utf-8", errors="replace")
        if rc != 0 or 'data-done="1"' not in dom:
            raise RuntimeError(f"mermaid 预渲染失败：exit={rc}")
        got = _dump_results(dom)
        if len(got) < len(sources):
            raise RuntimeError("mermaid 预渲染结果不完整")
        return got


def render(sources: Sequence[str]) -> tuple[list[str | None], bool]:
    """批量渲染，返回 (每块 svg | None, 是否真的尝试过)。
    sha1 命中进程内 LRU 直接返回；缺失的合并一次 chrome 调用。
    渲染器不可用 / 超限 / 抢不到并发闸 / 子进程失败 → attempted=False（调用方
    回退脚本路线）；尝试过但某块为 None = 语法错（保留代码块，脚本也救不了，
    不向请求层抛异常）。"""
    sources = list(sources)
    keys = [hashlib.sha1(s.encode()).hexdigest() for s in sources]
    res: list[str | None] = [None] * len(sources)
    if len(sources) > MAX_BLOCKS or any(len(s) > MAX_SRC_CHARS for s in sources):
        return res, False
    todo: dict[int, str] = {}
    with _lock:
        for i, k in enumerate(keys):
            if k in _cache:
                _cache.move_to_end(k)
                res[i] = _cache[k]
            else:
                todo[i] = sources[i]
    if not todo:
        return res, True
    if not _fuse_open():
        return res, False                 # 渲染器熔断中：不再起子进程，直接回退
    if not _gate.acquire(blocking=False):
        return res, False                 # 已有 2 个 chrome 在跑：不排队，直接回退
    try:
        got = _run_chrome(list(todo.values()))
    except Exception as exc:                              # noqa: BLE001
        _note_render(False)
        log.info("mermaid 预渲染失败（回退脚本路线）：%s", exc)
        return res, False
    finally:
        _gate.release()
    _note_render(True)
    with _lock:
        for (i, _), svg in zip(todo.items(), got):
            clean = None
            if svg:
                clean = sanitize_svg(svg)
                if "<svg" not in clean:
                    clean = None
            _cache[keys[i]] = clean
            while len(_cache) > _CACHE_MAX:
                _cache.popitem(last=False)
            res[i] = clean
    return res, True
