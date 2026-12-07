"""mermaid 服务端预渲染（v0.7.88）：块提取 / SVG 白名单 / convert 内嵌 /
分享页 CSP 收紧 / 渲染器不可用回退 / 熔断 / 超时整组回收；真渲染集成用例
需显式 LOADN_MERMAID_REAL_RENDER=1（本机手动跑，CI 不跑）。"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

from loadn_webui.exporter import md_to_html, mermaid_svg

GOOD = "graph TD\n    A[开始] --> B[结束]"
BAD = "graph TD\n    X[ 未闭合 -- 语法错"
FAKE_SVG = '<svg id="mmd-abc-0" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>'


@pytest.fixture()
def fake_render(monkeypatch):
    """把 render 换成假实现：返回 (按序结果, attempted)，并强制渲染器可用。"""
    calls: list[list[str]] = []
    plan: dict[str, object] = {"results": None, "attempted": True}

    def _render(sources):
        calls.append(list(sources))
        res = plan["results"]
        if res is None:
            res = [None if "语法错" in s else FAKE_SVG for s in sources]
        return list(res), plan["attempted"]
    monkeypatch.setattr(mermaid_svg, "render", _render)
    monkeypatch.setattr(mermaid_svg, "available", lambda: True)
    return calls, plan


# ---------------------------------------------------------------- 块提取
def test_extract_blocks_align_with_fenced_code():
    md = ("引言\n\n```mermaid\ngraph TD\n  A-->B\n```\n\n"
          "~~~mermaid {.wide}\npie title x\n~~~\n\n"
          "  ```mermaid\n  graph LR\n    A\n  ```\n\n"
          "> ```mermaid\n> graph TD\n> ```\n\n"
          "    ```mermaid\n    graph TD\n    ```\n")
    blocks = mermaid_svg.extract_blocks(md)
    assert len(blocks) == 3, [b.code for b in blocks]
    assert blocks[0].code == "graph TD\n  A-->B"
    assert blocks[1].code == "pie title x"                 # 起始围栏属性串不入 code
    assert blocks[2].code == "graph LR\n  A"                # 围栏缩进 2 已去除
    for b in blocks:
        assert md[b.start:b.start + 3] in ("```", "~~~", "  `")   # start 落围栏行首
        assert md[b.end - 3:b.end].strip("`~ \t") == ""              # end 落结束围栏末
    assert [b.indent for b in blocks] == [0, 0, 2]


def test_extract_blocks_requires_closing_fence():
    assert mermaid_svg.extract_blocks("```mermaid\ngraph TD\n  A-->B\n") == []
    assert mermaid_svg.extract_blocks("```python\nprint(1)\n```") == []


# ---------------------------------------------------------------- SVG 白名单
def test_sanitize_svg_whitelist():
    svg = (
        '<svg id="a" viewBox="0 0 1 1" onload="alert(1)" data-x="1">'
        '<script>alert(1)</script><image href="https://evil/x.png"/>'
        '<a href="https://evil">x</a><animate attributeName="x" to="1"/>'
        '<linearGradient id="g"><stop offset="0" stop-color="red"/></linearGradient>'
        '<style>@import url("https://evil/x.css"); #a .p { fill: url(#g); stroke: url(https://evil/c); }</style>'
        '<path d="M0 0" fill="url(#g)" filter="url(https://evil/f)" clip-path="url(#g)"/>'
        '<rect width="1" height="1" style="fill:#000; behavior:url(#x)"/>'
        '<foreignObject width="1" height="1"><div xmlns="http://www.w3.org/1999/xhtml" '
        'style="display: table" onclick="x()"><span class="nodeLabel"><p>节点<br>文字</p></span></div></foreignObject>'
        '<use href="https://evil/#x"/><use href="#ok"/>'
        '<text>1 &lt; 2 &amp; 3</text></svg>')
    out = mermaid_svg.sanitize_svg(svg)
    assert "<script" not in out and "onload" not in out and "onclick" not in out
    assert "evil" not in out and "<image" not in out and "<animate" not in out
    assert "<a " not in out and "</a>" not in out and 'data-x' not in out
    assert "<linearGradient" in out and "</linearGradient>" in out      # 规范大小写
    assert "<stop" in out and 'stop-color="red"' in out            # 渐变属性白名单
    assert "@import" not in out
    assert "fill: url(#g)" in out and "stroke: none" in out            # url() 仅 # 放行
    assert 'fill="url(#g)"' in out and 'clip-path="url(#g)"' in out
    assert "filter=" not in out                                        # 非 # url() 属性整条丢
    assert "behavior" not in out                                       # style 属性内 CSS 消毒
    assert "<foreignObject" in out and "节点" in out and "文字" in out and "<p>" in out
    assert "<use href=\"#ok\"" in out
    assert "1 &lt; 2 &amp; 3" in out                                   # 文本转义输出


def test_sanitize_svg_strips_everything_unlisted():
    assert mermaid_svg.sanitize_svg("<script>x</script>") == ""
    out = mermaid_svg.sanitize_svg("<html><body>hi</body></html>")   # 剥壳留内容
    assert out == "hi" and "<svg" not in out


# ---------------------------------------------------------------- convert 内嵌
def test_convert_embeds_svg_and_drops_script(fake_render):
    calls, _ = fake_render
    md = f"# 标题\n\n前文\n\n```mermaid\n{GOOD}\n```\n\n后文\n\n```mermaid\n{BAD}\n```\n"
    html, has_script = md_to_html.convert_ex(md, title="t", mermaid=True)
    assert has_script is False and "mmd-boot.js" not in html
    assert html.count('<div class="mmd-box">' + FAKE_SVG + "</div>") == 1
    assert '<p>前文</p>' in html and '<p>后文</p>' in html
    # 语法错块保留代码块形态（脚本路线同义）
    assert html.count("language-mermaid") == 1 and "未闭合" in html
    assert "LOADNMMD" not in html
    assert calls == [[GOOD, BAD]]


def test_convert_placeholder_with_indent_keeps_list_item(fake_render):
    calls, _ = fake_render
    # 列表项内缩进 2 的围栏：python-markdown 自身不识别为代码围栏（渲染成
    # 一坨行内 code）；预渲染后照样出图——占位行带缩进、不残留
    md = f"- 项一\n\n  ```mermaid\n  {GOOD}\n  ```\n\n- 项二\n"
    html, has_script = md_to_html.convert_ex(md, mermaid=True)
    assert has_script is False and FAKE_SVG in html and "LOADNMMD" not in html
    assert "language-mermaid" not in html and "```mermaid" not in html
    assert "项一" in html and "项二" in html
    # 普通段落里缩进 2 的围栏（markdown 识别为围栏）：占位段落照常替换
    md2 = f"前文\n\n  ```mermaid\n  {GOOD}\n  ```\n\n后文\n"
    html2, _ = md_to_html.convert_ex(md2, mermaid=True)
    assert html2.count('<div class="mmd-box">' + FAKE_SVG + "</div>") == 1
    assert "LOADNMMD" not in html2 and "<p>前文</p>" in html2 and "<p>后文</p>" in html2
    dedented = GOOD.replace("\n    ", "\n  ")          # 围栏缩进 2 已去除
    assert calls == [[dedented], [dedented]]


def test_convert_placeholder_prefix_avoids_collision(fake_render):
    calls, _ = fake_render
    md = f"LOADNMMD0END\n\n```mermaid\n{GOOD}\n```\n"
    html, _ = md_to_html.convert_ex(md, mermaid=True)
    assert "<p>LOADNMMD0END</p>" in html            # 原文字样不被误替换
    assert FAKE_SVG in html and "LOADNMMDX0END" not in html


def test_convert_falls_back_to_boot_when_not_attempted(fake_render):
    calls, plan = fake_render
    plan["attempted"] = False                      # 抢不到并发闸/子进程失败
    md = f"```mermaid\n{GOOD}\n```\n"
    html, has_script = md_to_html.convert_ex(md, mermaid=True)
    assert has_script is True and "mmd-boot.js" in html
    assert "language-mermaid" in html


def test_convert_without_renderer_keeps_legacy_behaviour(monkeypatch):
    monkeypatch.setattr(mermaid_svg, "available", lambda: False)
    html, has_script = md_to_html.convert_ex(f"```mermaid\n{GOOD}\n```\n", mermaid=True)
    assert has_script is True and "mmd-boot.js" in html
    # 关闭预渲染（prerender=False）同旧行为；无 mermaid 块的文档零脚本
    assert "mmd-boot.js" in md_to_html.convert(
        f"```mermaid\n{GOOD}\n```\n", mermaid=True, prerender=False)
    assert "mmd-boot.js" not in md_to_html.convert("# 仅文本\n\n```python\nx=1\n```", mermaid=True)
    # convert_file 默认走预渲染（渲染器不可用时 = 旧客户端路线，不报错）
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as d:
        src = Path(d) / "r.md"
        src.write_text(f"# a\n\n```mermaid\n{GOOD}\n```\n", encoding="utf-8")
        out = md_to_html.convert_file(src)
        assert out.read_text(encoding="utf-8").count("mmd-boot.js") == 1


# ---------------------------------------------------------------- 消毒器加固
def test_sanitize_html_does_not_revive_escaped_tags():
    html = md_to_html.convert("文本 &lt;script&gt;alert(1)&lt;/script&gt; 结束")
    assert "<script" not in html and "&lt;script&gt;" in html
    html = md_to_html.convert('<a href="#x" title=\'"><script>alert(1)</script>\'>t</a>')
    assert "<script" not in html and 'title="&quot;&gt;&lt;script&gt;' in html


# ---------------------------------------------------------------- 分享路由
async def test_share_md_zero_script_csp(client, monkeypatch):
    """含 mermaid 的 md 预渲染成功 → CSP 纯 sandbox（禁脚本）。"""
    from loadn_webui.config import CONFIG, PATHS
    resp = await client.post("/api/sessions", json={"title": "mermaid 分享"})
    sid = resp.json()["session"]["id"]
    arts = PATHS["workspace"] / sid / "artifacts"
    arts.mkdir(parents=True, exist_ok=True)
    (arts / "m.md").write_text(f"# 图\n\n```mermaid\n{GOOD}\n```\n", encoding="utf-8")
    monkeypatch.setattr(mermaid_svg, "render", lambda s: ([FAKE_SVG for _ in s], True))
    monkeypatch.setattr(mermaid_svg, "available", lambda: True)
    old_base = CONFIG.share.base_url
    CONFIG.share.base_url = "https://example.com/share"
    try:
        r = await client.post(f"/api/sessions/{sid}/share", json={"path": "artifacts/m.md"})
        token = r.json()["token"]
        page = await client.get(f"/share/{token}")
        assert page.status_code == 200 and FAKE_SVG in page.text
        assert "mmd-boot.js" not in page.text
        assert page.headers["content-security-policy"] == "sandbox"
    finally:
        CONFIG.share.base_url = old_base


async def test_share_md_boot_fallback_keeps_script_csp(client, monkeypatch):
    """渲染器不可用 → 回退 boot 脚本路线，CSP 仍放行脚本（v0.7.68 那组）。"""
    from loadn_webui.config import CONFIG, PATHS
    resp = await client.post("/api/sessions", json={"title": "mermaid 回退"})
    sid = resp.json()["session"]["id"]
    arts = PATHS["workspace"] / sid / "artifacts"
    arts.mkdir(parents=True, exist_ok=True)
    (arts / "m.md").write_text(f"```mermaid\n{GOOD}\n```\n", encoding="utf-8")
    monkeypatch.setattr(mermaid_svg, "available", lambda: False)
    old_base = CONFIG.share.base_url
    CONFIG.share.base_url = "https://example.com/share"
    try:
        token = (await client.post(f"/api/sessions/{sid}/share",
                                   json={"path": "artifacts/m.md"})).json()["token"]
        page = await client.get(f"/share/{token}")
        assert "mmd-boot.js" in page.text
        assert page.headers["content-security-policy"] == (
            "sandbox allow-scripts; script-src 'self' https://registry.npmmirror.com")
    finally:
        CONFIG.share.base_url = old_base


# ---------------------------------------------------------------- 熔断/超时回收
def test_render_fuse_after_consecutive_failures(monkeypatch):
    """渲染器连续失败 → 熔断期内不再起子进程（每个请求都白等一次超时会拖垮
    分享路由）；冷却后放行；成功一次清零连击。"""
    mermaid_svg._reset_cache()
    calls: list[int] = []

    def boom(sources):
        calls.append(1)
        raise RuntimeError("chrome 坏了")
    monkeypatch.setattr(mermaid_svg, "_run_chrome", boom)
    for i in range(3):
        assert mermaid_svg.render([f"graph TD; A{i}-->B"]) == ([None], False)
    assert len(calls) == 3 and not mermaid_svg._fuse_open()
    assert mermaid_svg.render(["graph TD; Z-->Y"]) == ([None], False)   # 熔断：不起子进程
    assert len(calls) == 3
    monkeypatch.setattr(mermaid_svg.time, "monotonic",
                        lambda: mermaid_svg._fuse["until"] + 1)          # 冷却过后
    assert mermaid_svg._fuse_open()
    mermaid_svg._reset_cache()
    mermaid_svg._note_render(False)
    mermaid_svg._note_render(False)
    assert mermaid_svg._fuse["streak"] == 2 and mermaid_svg._fuse_open()
    mermaid_svg._note_render(True)                                         # 成功清零连击
    assert mermaid_svg._fuse["streak"] == 0 and mermaid_svg._fuse_open()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="进程组回收/PDEATHSIG 是 Linux 语义")
def test_run_chrome_timeout_kills_whole_group(tmp_path, monkeypatch):
    """假 chrome 赖着不退 + 派生同组子进程：到点整组回收，不留孤儿。"""
    import time
    mermaid_svg._reset_cache()
    pidfile = tmp_path / "pid"
    fake = tmp_path / "fake-chrome"
    fake.write_text("#!/bin/sh\necho $$ > '" + str(pidfile) + "'\n"
                    "sleep 300 &\nsleep 300\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setenv("LOADN_MERMAID_CHROME", str(fake))
    monkeypatch.setattr(mermaid_svg, "find_lib", lambda: fake)   # 库文件只要求存在
    monkeypatch.setattr(mermaid_svg, "RENDER_TIMEOUT_S", 2)
    t0 = time.monotonic()
    with pytest.raises(TimeoutError):
        mermaid_svg._run_chrome([GOOD])
    assert time.monotonic() - t0 < 10
    pid = int(pidfile.read_text().strip())
    time.sleep(1.0)
    alive = Path(f"/proc/{pid}").exists()
    assert not alive, f"假 chrome 主进程 {pid} 仍存活（整组回收失效）"
    mermaid_svg._reset_cache()


# ---------------------------------------------------------------- 真渲染（显式 opt-in：
# LOADN_MERMAID_REAL_RENDER=1，本机手动跑；CI 永不跑——webui job 有 node_modules+
# Chromium，真起 Chrome 会把整个 job 拖到超时（72e2cb7 实证 30 分钟被杀））
def _real_renderer():
    import os
    from pathlib import Path

    from loadn_webui.config import CODE_ROOT
    if os.environ.get("LOADN_MERMAID_REAL_RENDER", "") != "1":
        return False
    has_lib = ((CODE_ROOT / "ui" / "node_modules" / "mermaid" / "dist" / "mermaid.min.js").is_file()
               or (Path(mermaid_svg.__file__).parent / "static" / "mermaid.min.js").is_file())
    chrome = os.environ.get("LOADN_MERMAID_CHROME") or mermaid_svg.find_chrome()
    return bool(has_lib and chrome)


@pytest.mark.skipif(not _real_renderer(),
                    reason="未设 LOADN_MERMAID_REAL_RENDER=1 或无 Chrome/mermaid.min.js（CI 不跑）")
def test_real_headless_render(monkeypatch):
    monkeypatch.setenv("LOADN_MERMAID_PRERENDER", "1")
    mermaid_svg._reset_cache()
    try:
        # 探活：runner 容器里 chrome 可能起不来（沙箱/缺库）——那是环境差异而非
        # 逻辑回归（提取/消毒/内嵌/回退由上面的用例覆盖），skip 不判红
        try:
            mermaid_svg._run_chrome([GOOD])
        except Exception as e:
            pytest.skip(f"headless Chrome 在本环境不可用：{e}")
        res, attempted = mermaid_svg.render([GOOD + "\n", BAD])
        assert attempted is True
        assert res[0] and "<svg" in res[0] and "开始" in res[0]      # 真图：含节点文字
        assert "http" not in res[0].replace("http://www.w3.org/", "")   # 除命名空间外零外链
        assert res[1] is None                                          # 语法错 → None
        # 再来一次：LRU 命中（不起子进程）；不同源码照常渲染
        again, attempted2 = mermaid_svg.render([GOOD + "\n", BAD, "pie title x\n  \"a\": 1"])
        assert attempted2 is True and again[0] == res[0] and again[1] is None and "<svg" in again[2]
        md = f"# 报告\n\n```mermaid\n{GOOD}\n```\n\n```mermaid\n{BAD}\n```\n"
        html, has_script = md_to_html.convert_ex(md, mermaid=True)
        assert has_script is False and "mmd-boot.js" not in html
        assert html.count("<svg") == 1 and html.count("language-mermaid") == 1
    finally:
        mermaid_svg._reset_cache()
