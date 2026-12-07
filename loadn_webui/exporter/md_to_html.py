"""md → 自包含 html：内嵌 CSS + 本地图片 base64 内联，零外部依赖单文件。

用 python-markdown（已装， extensions: tables/fenced_code/toc）。

W5.3（v1.1 §14-12：T4 升级——原管线零消毒）：产物内容不可信（可含注入的
脚本/事件属性/外链图片），导出前两道处理：
1. http(s) 外链图片 → 占位符「🖼 外链图片（domain）」——自动加载=IP/Referer
   泄漏；点击确认由预览层经代理（W5.1）。
2. HTML 白名单消毒（标准库 html.parser）：script/style/iframe/object 全剥、
   on* 事件属性全剥、href/src 仅放行 http(s)/data:image/# 相对——
   md 里混入的任意 raw HTML 不得直达输出（A4 用例锁定）。

mermaid（v0.7.88）：```mermaid 块优先服务端预渲染成 SVG 内嵌（零 JS、
零外链，见 mermaid_svg 模块）——分享页/预览/导出的 html 任何内核都直接
出图。渲染器不可用（无 Chrome/Chromium 的安装）回退 v0.7.65–68 的客户端
路线：按需引 mmd-boot.js 动态加载 mermaid。convert_ex() 返回 (html, has_script)
供分享路由据此收紧 CSP（零脚本页不再给 allow-scripts）。
"""
from __future__ import annotations

import base64
import re
from pathlib import Path

import markdown as _md

CSS = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body { font-family: "Noto Sans SC","PingFang SC","Microsoft YaHei","Segoe UI",
       -apple-system, sans-serif; line-height: 1.75; color: #1f2328;
       max-width: min(1180px, 94vw); margin: 0 auto; padding: 48px 32px 96px;
       font-size: 16px; background: #fff; }
/* 宽度自适应（v0.7.64）：小屏跟随视口、大屏 1180px 封顶不空旷；
   带 TOC 两栏时正文让位侧栏后仍保有阅读宽度 */
body.has-toc { max-width: min(1480px, 96vw); display: flex; gap: 24px;
                align-items: flex-start; padding: 32px 3vw 96px; }
body.has-toc > main { flex: 1 1 0; min-width: 0; max-width: min(1120px, 100%); margin: 0 auto; }
.doc-toc { position: sticky; top: 24px; flex: 0 0 218px; align-self: flex-start;
           max-height: calc(100vh - 48px); overflow-y: auto;
           border: 1px solid #e5e7eb; border-radius: 10px;
           background: #f8fafc; padding: 12px 10px; font-size: 13px; }
.doc-toc-head { font-weight: 650; letter-spacing: .04em; padding: 2px 8px 8px; color: #1f2328; }
.doc-toc a { display: block; padding: 3px 8px; border-radius: 6px; color: #1f2328;
             white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.doc-toc a.lv2 { padding-left: 18px; } .doc-toc a.lv3 { padding-left: 30px; }
.doc-toc a.lv4 { padding-left: 42px; color: #6b7280; }
.doc-toc a:hover { background: rgba(9,105,218,.08); text-decoration: none; }
.doc-toc a:target, .doc-toc a:focus { background: rgba(9,105,218,.14); }
@media (max-width: 900px) {
  body.has-toc { display: block; padding: 24px 16px 80px; }
  .doc-toc { position: static; max-height: none; margin-bottom: 18px; }
}
h1,h2,h3,h4 { line-height: 1.35; font-weight: 650; margin: 1.6em 0 .7em;
               scroll-margin-top: 16px; }
h1 { font-size: 1.9em; border-bottom: 2px solid #d8dee4; padding-bottom: .35em; }
h2 { font-size: 1.45em; border-bottom: 1px solid #eaeef2; padding-bottom: .3em; }
h3 { font-size: 1.2em; } h4 { font-size: 1.05em; }
p { margin: .8em 0; }
a { color: #0969da; text-decoration: none; } a:hover { text-decoration: underline; }
code { font-family: ui-monospace,"JetBrains Mono",Consolas,monospace;
       background: #f6f8fa; padding: .15em .4em; border-radius: 4px; font-size: .9em; }
pre { background: #f6f8fa; padding: 14px 16px; border-radius: 8px; overflow-x: auto;
      line-height: 1.5; }
pre code { background: none; padding: 0; font-size: .88em; }
blockquote { border-left: 4px solid #d0d7de; color: #57606a; margin: 1em 0;
             padding: .1em 1em; background: #f8fafc; }
table { border-collapse: collapse; margin: 1.2em 0; width: 100%; font-size: .93em; }
th,td { border: 1px solid #d8dee4; padding: 7px 12px; text-align: left; }
th { background: #f2f5f8; font-weight: 600; }
tr:nth-child(even) td { background: #fafbfc; }
img { max-width: 100%; border-radius: 6px; }
hr { border: none; border-top: 1px solid #e1e4e8; margin: 2.2em 0; }
ul,ol { padding-left: 1.6em; } li { margin: .35em 0; }
@media print { body { padding: 12mm; max-width: none; } }
/* mermaid 图（v0.7.88 服务端预渲染内嵌；boot 脚本回退路线同用此容器） */
.mmd-box { margin: 1.2em 0; overflow-x: auto; }
.mmd-box svg { max-width: 100%; height: auto; }
"""

_EXTENSIONS = ["tables", "fenced_code", "toc", "sane_lists", "smarty"]


def _escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;"))
_IMG_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")


def _inline_images(md_text: str, base_dir: Path | None) -> tuple[str, list[str]]:
    """本地图片引用 → data URI（相对 base_dir 解析）；http(s) 不动。返回 (md, 内联清单)。"""
    inlined: list[str] = []

    def repl(m: re.Match) -> str:
        alt, src = m.group(1), m.group(2).strip()
        if src.startswith(("http://", "https://", "data:")):
            return m.group(0)
        if base_dir is None:
            return m.group(0)
        p = (base_dir / src).resolve()
        if not p.is_file():
            return m.group(0)
        ext = p.suffix.lower().lstrip(".")
        ext = {"jpg": "jpeg", "svg": "svg+xml"}.get(ext, ext)
        try:
            b64 = base64.b64encode(p.read_bytes()).decode()
        except OSError:
            return m.group(0)
        inlined.append(src)
        return f"![{alt}](data:image/{ext};base64,{b64})"

    return _IMG_RE.sub(repl, md_text), inlined


# ---------------------------------------------------------------- W5.3

def _strip_remote_images(md_text: str) -> str:
    """http(s) 图片 → 占位符（md 语法形态与 html img 形态各一遍）。"""
    def _ph(src: str) -> str:
        host = re.match(r"https?://([^/\s]+)", src)
        dom = host.group(1) if host else src[:40]
        return f"[🖼 外链图片（{dom}）——已阻断自动加载]"

    md_text = _IMG_RE.sub(
        lambda m: _ph(m.group(2)) if m.group(2).startswith(("http://", "https://"))
        else m.group(0), md_text)
    return re.sub(
        r'<img[^>]*src="(https?://[^"]+)"[^>]*>',
        lambda m: f"<p>{_ph(m.group(1))}</p>", md_text)


_ALLOWED_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li",
                 "code", "pre", "em", "strong", "blockquote", "a", "table",
                 "thead", "tbody", "tr", "th", "td", "img", "div", "span",
                 "br", "hr", "details", "summary", "sup", "sub"}
_ALLOWED_ATTRS = {"href", "src", "class", "id", "alt", "colspan", "rowspan",
                  "title"}


def _sanitize_html(html: str) -> str:
    """白名单消毒（html.parser，零依赖）。非白名单标签剥壳留内容；on*/未知
    属性删除；href/src 协议白名单（http(s)/data:image/#/相对）。"""
    from html.parser import HTMLParser

    class _Clean(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.out: list[str] = []
            self.skip_depth = 0          # script/style/iframe 整段丢

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style", "iframe", "object", "embed", "form"):
                self.skip_depth += 1
                return
            if self.skip_depth or tag not in _ALLOWED_TAGS:
                return
            keep = []
            for k, v in attrs:
                if k.startswith("on") or k not in _ALLOWED_ATTRS:
                    continue
                if k in ("href", "src") and v:
                    ok = (v.startswith(("http://", "https://", "data:image/",
                                        "#", "mailto:"))
                          or not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", v))
                    if not ok:
                        continue
                keep.append(f'{k}="{_escape(v)}"')
            self.out.append(f"<{tag}{' ' + ' '.join(keep) if keep else ''}>")

        def handle_endtag(self, tag):
            if tag in ("script", "style", "iframe", "object", "embed", "form"):
                if self.skip_depth:
                    self.skip_depth -= 1
                return
            if self.skip_depth or tag not in _ALLOWED_TAGS:
                return
            self.out.append(f"</{tag}>")

        def handle_data(self, data):
            if not self.skip_depth:
                # 转义输出（v0.7.88）：convert_charrefs 已把实体还原成字符，原样
                # 写回等于把 &lt;script&gt; 文本「解封」成真标签（分享页靠 CSP
                # 二层兜住、预览 iframe 无 CSP 会执行）
                self.out.append(_escape(data))

    c = _Clean()
    c.feed(html)
    c.close()
    return "".join(c.out)


def _inject_toc(body: str) -> tuple[str, str]:
    """消毒后后处理（v0.7.64）：按序给 h1-h4 注入 id + 生成左侧静态 TOC。

    零 JS（分享页 CSP sandbox 禁脚本）：锚点跳转原生+sticky CSS；
    标题 <4 个不生成（与前端 MdToc 阈值一致）。返回 (正文, toc_html)——
    toc_html 空串=无 TOC。注入在 _sanitize_html 之后，不受白名单影响。
    """
    heads: list[tuple[int, str]] = []   # (level, 纯文本)
    idx = 0
    # 兼容带属性形态（toc extension 已注入 id="1" 等数字锚）——统一重写
    tag_re = re.compile(r"<h([1-4])([^>]*)>(.*?)</h\1>", re.S)

    def _repl(m: re.Match) -> str:
        nonlocal idx
        lvl, inner = int(m.group(1)), m.group(3)
        text = re.sub(r"<[^>]+>", "", inner).strip()
        hid = f"sec-{idx}"
        heads.append((lvl, text))
        idx += 1
        return f'<h{lvl} id="{hid}">{inner}</h{lvl}>'

    body = tag_re.sub(_repl, body)
    if len(heads) < 4:
        return body, ""
    items = "\n".join(
        f'<a class="lv{lvl}" href="#sec-{i}" title="{_escape(t)}">{_escape(t)}</a>'
        for i, (lvl, t) in enumerate(heads))
    toc = (f'<aside class="doc-toc" aria-label="目录">'
           f'<div class="doc-toc-head">目录 · {len(heads)} 节</div>\n{items}\n</aside>')
    return body, toc


# v0.7.68：按需注入——文档含 ```mermaid 块才引 boot（mermaid 由 boot
# 动态加载：npmmirror CDN 优先/站内 gzip 回退）；无图文档零 JS 纯静态。
# v0.7.88：仅作回退——服务端预渲染不可用/未命中时才注入。
_MERMAID_RE = re.compile(r"^\s*(```|~~~)mermaid\b", re.M)
_MERMAID_BOOT = '<script src="/share/assets/mmd-boot.js"></script>\n'


def _placeholder_prefix(md_text: str) -> str:
    """占位行前缀：避开原文已有字样（防误替换）。"""
    prefix = "LOADNMMD"
    while prefix in md_text:
        prefix += "X"
    return prefix


def _prerender_mermaid(md_text: str) -> tuple[str, dict[int, str], bool]:
    """```mermaid 块 → 占位行（渲染成功的），返回 (新 md, {序号: svg},
    是否真的尝试过)。尝试过但失败的块（语法错）原样保留——markdown 仍按
    代码块出，与客户端路线「语法错保留代码块」同义，脚本也救不了。
    attempted=False（渲染器不可用/抢不到并发闸/子进程失败）时原样返回，
    调用方回退客户端脚本路线。"""
    from . import mermaid_svg

    blocks = mermaid_svg.extract_blocks(md_text)
    if not blocks:
        return md_text, {}, True      # 提取不到（引用块/缩进 ≥4）：脚本路线同样渲染不了
    svgs, attempted = mermaid_svg.render([b.code for b in blocks])
    if not attempted:
        return md_text, {}, False
    ok = {i: s for i, s in enumerate(svgs) if s}
    if not ok:
        return md_text, {}, True
    prefix = _placeholder_prefix(md_text)
    parts: list[str] = []
    last = 0
    for i, b in enumerate(blocks):
        parts.append(md_text[last:b.start])
        last = b.end
        parts.append(f"\n{' ' * b.indent}{prefix}{i}END\n" if i in ok
                     else md_text[b.start:b.end])
    parts.append(md_text[last:])
    return "".join(parts), ok, True


def convert_ex(md_text: str, title: str = "Document",
               base_dir: Path | None = None, *, mermaid: bool = False,
               prerender: bool | None = None) -> tuple[str, bool]:
    """md → 自包含 html，返回 (html, has_script)。

    mermaid=True 开启客户端路线（页面需允许脚本+站内 /share/assets/
    mermaid.min.js，或 CDN）；prerender=None 自动探测服务端渲染器（可用则
    内嵌 SVG，页面零脚本），True 强制尝试，False 关闭。"""
    md2, _ = _inline_images(md_text, base_dir)
    md2 = _strip_remote_images(md2)
    svgs: dict[int, str] = {}
    attempted = False
    if prerender is not False and _MERMAID_RE.search(md2):
        from . import mermaid_svg
        if prerender or mermaid_svg.available():
            md2, svgs, attempted = _prerender_mermaid(md2)   # 未尝试=原样返回
    body = _md.markdown(md2, extensions=_EXTENSIONS)
    body = _sanitize_html(body)
    if svgs:
        # 消毒之后注入（与 TOC 同策略：SVG 已过 mermaid_svg.sanitize_svg 白名单，
        # 不再走 html 白名单——那会剥掉 svg/style 标签）。占位行通常落成 <p>，
        # 紧凑列表里是裸文本——两种形态都收。
        pat = re.compile(r"(?:<p>)?" + _placeholder_prefix(md_text) + r"(\d+)END(?:</p>)?")

        def _sub(m: re.Match) -> str:
            svg = svgs.get(int(m.group(1)))
            return f'<div class="mmd-box">{svg}</div>' if svg else m.group(0)
        body = pat.sub(_sub, body)
    body, toc = _inject_toc(body)
    body_cls = ' class="has-toc"' if toc else ""
    inner = (f"{toc}\n<main>\n{body}\n</main>" if toc
             else body)
    # boot 仅在渲染器没尝试时才需要（不可用/抢不到并发闸/子进程失败）：
    # 尝试过的文档一律零脚本——语法错块保留代码块，脚本路线同样救不了；
    # 引用块/缩进 ≥4 的围栏两条路线都不识别。
    has_script = bool(mermaid and not attempted and _MERMAID_RE.search(md2))
    boot = _MERMAID_BOOT if has_script else ""
    return (
        "<!DOCTYPE html>\n<html lang=\"zh-CN\">\n<head>\n"
        "<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        f"<title>{_escape(title)}</title>\n<style>{CSS}</style>\n</head>\n<body{body_cls}>\n"
        f"{inner}\n</body>\n</html>\n{boot}"), has_script


def convert(md_text: str, title: str = "Document",
            base_dir: Path | None = None, *, mermaid: bool = False,
            prerender: bool | None = None) -> str:
    """md → 自包含 html（convert_ex 的只取 html 形态）。"""
    return convert_ex(md_text, title, base_dir, mermaid=mermaid, prerender=prerender)[0]


def convert_file(src: Path, dst: Path | None = None) -> Path:
    """落盘导出：默认走服务端预渲染——本地 file:// 打开也能看图（客户端
    路线引用的是站内绝对路径 /share/assets/，离线不可达）。"""
    dst = dst or src.with_suffix(".html")
    dst.write_text(convert(src.read_text(errors="replace"),
                           title=src.stem, base_dir=src.parent, mermaid=True), encoding="utf-8")
    return dst


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="md → 自包含 html")
    ap.add_argument("src")
    ap.add_argument("-o", "--out")
    a = ap.parse_args()
    out = convert_file(Path(a.src), Path(a.out) if a.out else None)
    print(f"ok: {out}")
