#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""承载页标题栏注入 —— 多窗口归属正确性探针（★ 2026-11-29 老板实测反馈驱动）

老板反馈原文：
    「第一次打开如图…关闭软件再打开后如图…请核实修正」
    图1：OpenList 窗口标题栏**有**「刷新 / 新标签页」，FnStyle 窗口**空**
    图2：反过来 —— FnStyle 窗口**有**按钮，OpenList 窗口**空**

根因：老实现用 `window.top.document.querySelector('.trim-ui__app-layout--header')`
      取的是**整个文档里第一个** header。fnOS 桌面多窗口并存时，
      哪个窗口的 iframe 先执行 / DOM 里谁排前面都是不确定的
      ⇒ 按钮被注入到**别的窗口**的标题栏。

本探针模拟 fnOS 桌面：**一个顶层文档里同时开两个应用窗口**，
每个窗口各有自己的 header 与 iframe；承载页跑在其中一个 iframe 里。
断言：按钮**必须**出现在自己所属窗口的 header 里，且**绝不能**出现在另一个窗口。

跑法：python3 verify/probe_shell_titlebar.py
"""
import json
import os
import re
import sys
import tempfile

ROOT = "/Volumes/SSD-Data/trae/FnOsApp"
sys.path.insert(0, os.path.join(ROOT, "app", "ui"))

PASS, FAIL = [], []


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  ✓ " if cond else "  ✗ ") + name + ("" if cond else "  " + str(extra)[:400]))


def render_shell(appname, title, target):
    """渲染承载页 HTML（取真实生产代码，保证探针与线上同源）。"""
    import docker_desktop as dd
    return dd.SHELL_HTML.format(
        title=title, target=target, appname=appname,
        target_js=json.dumps(target), title_js=json.dumps(title))


# ---------------------------------------------------------------------------
# 模拟 fnOS 桌面：顶层文档 + 两个应用窗口（各自 header + iframe）
# ---------------------------------------------------------------------------
FNOS_DESK_HTML = """<!doctype html>
<html lang="zh-CN">
<head><meta charset="utf-8"><title>fnOS 桌面</title>
<style>
  body {{ margin:0; font-family:sans-serif; background:#2b2b3a; }}
  .trim-ui__app-layout {{ position:absolute; border-radius:10px; background:#fff;
                         box-shadow:0 8px 30px rgba(0,0,0,.4); overflow:hidden; }}
  .trim-ui__app-layout--header {{ height:44px; display:flex; justify-content:space-between;
                                  align-items:center; padding:0 8px 0 12px; background:#f5f5f7; }}
  .trim-ui__app-layout--header-title {{ display:flex; align-items:center; gap:8px; font-size:14px; }}
  .ctrl {{ display:flex; align-items:center; }}
  .ctrl > div {{ width:46px; height:44px; display:flex; align-items:center; justify-content:center; }}
  .body {{ height:300px; }}
</style></head>
<body>
<div id="winA" class="trim-ui__app-layout" style="left:20px;top:20px;width:640px;">
  <div class="trim-ui__app-layout--header">
    <div class="trim-ui__app-layout--header-title"><span>OpenList</span></div>
    <div class="ctrl">
      <div id="aMin"><svg width="12" height="12"><rect x="1" y="6" width="10" height="1"/></svg></div>
      <div id="aMax"><svg width="12" height="12"><rect x="1" y="1" width="10" height="10"/></svg></div>
      <div id="aClose"><svg width="12" height="12"><path d="M1 1 L11 11 M11 1 L1 11"/></svg></div>
    </div>
  </div>
  <div class="body"><iframe id="frameA" src="about:blank" style="width:100%;height:100%;border:0;"></iframe></div>
</div>

<div id="winB" class="trim-ui__app-layout" style="left:20px;top:400px;width:640px;">
  <div class="trim-ui__app-layout--header">
    <div class="trim-ui__app-layout--header-title"><span>FnStyle</span></div>
    <div class="ctrl">
      <div id="bMin"><svg width="12" height="12"><rect x="1" y="6" width="10" height="1"/></svg></div>
      <div id="bMax"><svg width="12" height="12"><rect x="1" y="1" width="10" height="10"/></svg></div>
      <div id="bClose"><svg width="12" height="12"><path d="M1 1 L11 11 M11 1 L1 11"/></svg></div>
    </div>
  </div>
  <div class="body"><iframe id="frameB" src="about:blank" style="width:100%;height:100%;border:0;"></iframe></div>
</div>
</body></html>
"""


def main():
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        print("需要 playwright：%r" % (e,))
        sys.exit(2)

    tmp = tempfile.mkdtemp(prefix="shelltb-")
    desk = os.path.join(tmp, "desk.html")
    shell = os.path.join(tmp, "shell.html")

    with open(desk, "w", encoding="utf-8") as f:
        f.write(FNOS_DESK_HTML.format())
    with open(shell, "w", encoding="utf-8") as f:
        f.write(render_shell("fnstyle-dk-openlist", "OpenList", "/app/fnstyle-dk-openlist/"))

    # 🔴🔴 必须用**真实 HTTP 服务**（同源）而不是 file://。
    #    file:// 是跨域的 ⇒ iframe 读 window.top.document 会被浏览器拦，
    #    而 fnOS 桌面是**同源**的（承载页 /cgi/ThirdParty/<app>/index.cgi
    #    与桌面同 host）⇒ 注入本来就依赖同源。
    #    用 file:// 测会得到「假红」，测不到真实行为。
    import http.server
    import socketserver
    import threading

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=tmp, **kw)

        def log_message(self, *a):
            pass

    httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = "http://127.0.0.1:%d" % port

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 900})
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append("console:" + m.text)
                if m.type == "error" else None)

        # 顶层文档 = fnOS 桌面
        page.goto(base + "/desk.html")
        page.wait_for_timeout(200)

        # 把承载页塞进 **B 窗口（FnStyle）** 的 iframe 里
        page.evaluate(
            "url => { document.getElementById('frameB').src = url; }",
            base + "/shell.html")
        page.wait_for_timeout(1500)

        print("\n[T1] 按钮必须注入到**自己所属窗口**（frameB / FnStyle 窗口）")
        where = page.evaluate("""() => {
          const out = {};
          for (const win of ['winA','winB']) {
            const w = document.getElementById(win);
            const acts = w.querySelectorAll('[data-shell-actions]');
            out[win] = Array.from(acts).map(a => ({
              app: a.getAttribute('data-shell-actions'),
              btns: Array.from(a.querySelectorAll('[role=button]')).map(b => b.getAttribute('title'))
            }));
          }
          return out;
        }""")
        check("B 窗口（FnStyle）拿到了注入按钮", len(where.get("winB") or []) == 1, where)
        check("B 窗口按钮归属正确（fnstyle-dk-openlist）",
              (where.get("winB") or [{}])[0].get("app") == "fnstyle-dk-openlist", where)

        print("\n[T2] 按钮**绝不能**跑到 A 窗口（OpenList 窗口）")
        check("A 窗口没有任何注入按钮", len(where.get("winA") or []) == 0, where)

        print("\n[T3] 按钮内容正确（刷新 / 在浏览器新标签页打开）")
        btns = (where.get("winB") or [{}])[0].get("btns") or []
        check("含「重新加载」按钮", "重新加载" in btns, btns)
        check("含「在浏览器新标签页打开」按钮", "在浏览器新标签页打开" in btns, btns)

        print("\n[T4] 注入位置在控制按钮组**最前**（最小化按钮左侧）")
        order = page.evaluate("""() => {
          const w = document.getElementById('winB');
          const ctrl = w.querySelector('.ctrl');
          return Array.from(ctrl.children).map(c =>
            c.getAttribute('data-shell-actions') ? 'ACTIONS'
              : (c.id || c.tagName));
        }""")
        check("ACTIONS 在 ctrl 首位", order and order[0] == "ACTIONS", order)
        check("其后是原生三键（bMin/bMax/bClose）",
              order[1:4] == ["bMin", "bMax", "bClose"], order)

        print("\n[T5] 幂等：重复执行注入不产生重复按钮")
        # 重新加载承载页（= 关闭后重新打开）
        page.evaluate(
            "url => { document.getElementById('frameB').src = url; }",
            base + "/shell.html")
        page.wait_for_timeout(1500)
        cnt = page.evaluate("""() => {
          const w = document.getElementById('winB');
          const a = document.getElementById('winA');
          return {b: w.querySelectorAll('[data-shell-actions]').length,
                  a: a.querySelectorAll('[data-shell-actions]').length};
        }""")
        check("重开后 B 窗口仍只有 1 组按钮", cnt["b"] == 1, cnt)
        check("重开后 A 窗口仍为 0 组按钮", cnt["a"] == 0, cnt)

        print("\n[T6] 残留清理：把按钮故意放到 A 窗口，承载页应主动清掉")
        page.evaluate("""() => {
          const a = document.getElementById('winA');
          const d = document.createElement('div');
          d.id = '__shell_actions__fnstyle-dk-openlist';
          d.setAttribute('data-shell-actions', 'fnstyle-dk-openlist');
          d.innerHTML = '<div role="button">伪造残留</div>';
          a.querySelector('.ctrl').insertBefore(d, a.querySelector('.ctrl').firstChild);
        }""")
        # 再触发一次注入轮询（重新载入承载页）
        page.evaluate(
            "url => { document.getElementById('frameB').src = url; }",
            base + "/shell.html")
        page.wait_for_timeout(1500)
        after = page.evaluate("""() => {
          const w = document.getElementById('winB');
          const a = document.getElementById('winA');
          return {b: w.querySelectorAll('[data-shell-actions]').length,
                  a: a.querySelectorAll('[data-shell-actions]').length,
                  btxt: (w.querySelector('[data-shell-actions]')||{}).textContent || ''};
        }""")
        check("A 窗口的伪造残留被清掉", after["a"] == 0, after)
        check("B 窗口按钮完好", after["b"] == 1, after)
        check("B 窗口按钮不是伪造内容",
              "伪造残留" not in after["btxt"], after)

        print("\n[T7] 无 JS 报错")
        real = [e for e in errors if "favicon" not in e.lower()
                and "404" not in e
                and "Failed to load resource" not in e]
        check("无 JS 报错", not real, real[:5])

        page.screenshot(path="/tmp/shell_titlebar.png", full_page=True)
        browser.close()

    print("\n================ 结果 ================")
    print("通过 %d / 失败 %d" % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("  FAILED: %s" % f)
        sys.exit(1)
    print("标题栏注入全部通过 ✅  截图：/tmp/shell_titlebar.png")


if __name__ == "__main__":
    main()
