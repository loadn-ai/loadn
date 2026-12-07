// md 渲染引导（v0.7.68）：mermaid 动态加载——npmmirror（阿里，国内稳）
// 优先，失败回退站内 /share/assets/mermaid.min.js（gzip 预压缩）。
// exporter 仅在文档含 ```mermaid 块时才引用本文件（无图文档零 JS）。
// v0.7.88 起仅作回退：服务端预渲染可用时页面根本不引本文件（SVG 已内嵌）。
// v0.7.88 加固：CDN 不再串行干等——失败立即回退，2.5s 仍未到就并发补站内，
// 先到先用（弱网/CDN 被墙下不再长时间停留在代码块）。
(function () {
  var CDN = 'https://registry.npmmirror.com/mermaid/12.2.0/files/dist/mermaid.min.js';
  var LOCAL = '/share/assets/mermaid.min.js';
  var CDN_GRACE_MS = 2500;
  var started = false;
  function boot() {
    if (started) return;
    started = true;
    if (!window.mermaid) return;
    window.mermaid.initialize({ startOnLoad: false, securityLevel: 'strict',
                                theme: 'default' });
    var blocks = document.querySelectorAll('pre code.language-mermaid');
    var chain = Promise.resolve();
    blocks.forEach(function (code, i) {
      chain = chain.then(function () {
        return window.mermaid.render('mm-' + i, code.textContent.trim())
          .then(function (r) {
            var box = document.createElement('div');
            box.className = 'mmd-box';
            box.innerHTML = r.svg;
            code.parentElement.replaceWith(box);
            for (const fo of box.querySelectorAll('foreignObject')) {
              const div = fo.querySelector('div, span, p');
              if (!div) continue;
              const need = Math.ceil(div.getBoundingClientRect().height);
              const have = Math.ceil(fo.getBoundingClientRect().height);
              if (need > have) {
                const grow = need - have;
                fo.setAttribute('height', String(Number(fo.getAttribute('height') || 0) + grow));
                const rect = (fo.closest('.node') || fo.parentElement)
                              ?.querySelector?.('rect');
                if (rect) {
                  rect.setAttribute('y', String(Number(rect.getAttribute('y') || 0) - grow / 2));
                  rect.setAttribute('height', String(Number(rect.getAttribute('height') || 0) + grow));
                }
              }
            }
          })
          .catch(function () { /* 语法错：保留代码块 */ });
      });
    });
  }
  function load(url, onerr) {
    var s = document.createElement('script');
    s.src = url; s.onload = boot; s.onerror = onerr;
    document.head.appendChild(s);
  }
  var localStarted = false;
  function loadLocal() {
    if (localStarted) return;
    localStarted = true;
    load(LOCAL, function () { /* 双失败：静默降级（保留代码块） */ });
  }
  load(CDN, loadLocal);                       // CDN 失败：立即回退站内
  setTimeout(function () { if (!started) loadLocal(); }, CDN_GRACE_MS);  // CDN 迟迟不到：并发补站内
})();
