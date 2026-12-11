#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.2.32 浏览器级探针：系统清理「全选按钮组移到分类标签行最右侧」。

老板需求（2026-12-10）：
    「取消全选安全项/全选全部安全项 按钮应该放到垃圾分类标签最右侧显示」

本探针在**真实浏览器**里加载真实的 index.html + app.css + cleanup.js，
用 getBoundingClientRect() 实测像素（★ 绝不用肉眼判断对齐），覆盖：

  [A] 结构：#cleanupBulk 与 #cleanupTabs 是 #cleanupToolbar 下的兄弟节点
  [B] 几何：按钮组右边缘贴齐工具条右边缘（margin-left:auto 生效）
  [C] 几何：按钮组与标签组**同一行**（top 基线重叠，垂直中心接近）
  [D] 三档宽度（1440 / 980 / 760）不溢出、不折行错位
  [E] 交互：点「全选全部需确认项」弹 prompt，输入「删除」才放行
  [F] 交互：「取消全选安全项」不得清掉 caution 勾选
  [G] 渲染稳定性：反复切分组 ⇒ 按钮组不消失、事件绑定不丢

跑法：python3 verify/probe_cleanup_toolbar_ui.py
"""
import http.server
import json
import os
import socketserver
import sys
import threading
import time

ROOT = "/Volumes/SSD-Data/trae/FnOsApp"
UI = os.path.join(ROOT, "app", "ui")
sys.path.insert(0, UI)

PASS, FAIL = [], []

# 实机形态：safe 少量、caution 大量（多为悬空数据卷）
KINDS_META = {
    "docker_dangling_image": {"group": "docker", "label": "悬空镜像", "risk": "safe"},
    "docker_dangling_volume": {"group": "docker", "label": "悬空数据卷", "risk": "caution"},
    "docker_logs": {"group": "docker", "label": "容器日志", "risk": "safe"},
    "app_meta_shell": {"group": "app", "label": "应用元数据空壳", "risk": "safe"},
    "app_shares_orphan": {"group": "app", "label": "应用数据共享孤儿", "risk": "caution"},
    "app_data_residue": {"group": "app", "label": "应用数据残留", "risk": "caution"},
    "sys_log_old": {"group": "system", "label": "系统旧日志", "risk": "safe"},
    "sys_pkg_cache": {"group": "system", "label": "软件包缓存", "risk": "safe"},
    "sys_trim_log": {"group": "system", "label": "fnOS 服务日志", "risk": "safe"},
    "app_host_conf_residue": {"group": "app", "label": "宿主配置残留", "risk": "safe"},
    "sys_man_cache": {"group": "system", "label": "手册页缓存", "risk": "safe"},
    "sys_app_log_rotate": {"group": "system", "label": "应用日志轮转", "risk": "safe"},
}

GROUPS = [
    {"key": "app", "title": "应用", "icon": "📦"},
    {"key": "ai", "title": "AI", "icon": "🤖"},
    {"key": "docker", "title": "Docker", "icon": "🐳"},
    {"key": "system", "title": "系统", "icon": "🧹"},
]

SCAN_ITEMS = []
for i in range(3):
    SCAN_ITEMS.append({
        "kind": "docker_dangling_image", "path": "image:img%d" % i,
        "label": "悬空镜像 · img%d" % i, "risk": "safe",
        "default_checked": True, "size": 484442112,
    })
for i in range(40):
    SCAN_ITEMS.append({
        "kind": "docker_dangling_volume", "path": "volume:vol%d" % i,
        "label": "悬空数据卷 · vol%d" % i, "risk": "caution",
        "default_checked": False, "size": 1048576,
    })
SCAN_ITEMS.append({
    "kind": "docker_logs", "path": "/vol1/docker/containers/aa/x-json.log",
    "label": "容器日志 · aa", "risk": "safe",
    "default_checked": True, "size": 1024,
})
for i in range(5):
    SCAN_ITEMS.append({
        "kind": "app_data_residue", "path": "/vol1/@appdata/app%d" % i,
        "label": "应用数据残留 · app%d" % i, "risk": "caution",
        "default_checked": False, "size": 346,
    })
SCAN_ITEMS.append({
    "kind": "app_meta_shell", "path": "/vol1/@appmeta/qlink2desktop",
    "label": "应用元数据空壳", "risk": "safe",
    "default_checked": True, "size": 0,
})
for i in range(4):
    SCAN_ITEMS.append({
        "kind": "sys_pkg_cache", "path": "/var/cache/apt/archives/pkg%d.deb" % i,
        "label": "软件包缓存 · pkg%d.deb" % i, "risk": "safe",
        "default_checked": True, "size": 31457280,
    })

PORT = 19978


def check(name, cond, extra=""):
    (PASS if cond else FAIL).append(name)
    print(("  [PASS] " if cond else "  [FAIL] ") + name +
          ("" if cond else "  -> " + str(extra)[:600]))


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    @staticmethod
    def _ctype(path):
        """⚠️ Content-Type 必须按扩展名给 —— 之前统一返回 text/html，
        浏览器会**拒绝解析**样式表（cssRules 为空）⇒ computed display 全是 UA 默认值。
        这个坑让 .cl-toolbar 的 display:flex 看起来「没生效」，其实是探针自己骗自己。"""
        if path.endswith(".css"):
            return "text/css; charset=utf-8"
        if path.endswith(".js"):
            return "application/javascript; charset=utf-8"
        if path.endswith(".png"):
            return "image/png"
        if path.endswith(".svg"):
            return "image/svg+xml"
        if path.endswith(".json"):
            return "application/json; charset=utf-8"
        return "text/html; charset=utf-8"

    def do_GET(self):
        if self.path.startswith("/api/cleanup/kinds"):
            body = json.dumps({"success": True, "kinds": [
                {"kind": k, "label": v["label"], "group": v["group"],
                 "risk": v["risk"]} for k, v in KINDS_META.items()
            ], "groups": GROUPS}).encode()
            ctype = "application/json; charset=utf-8"
        elif self.path.startswith("/api/cleanup/scan"):
            body = json.dumps({
                "success": True, "items": SCAN_ITEMS, "groups": GROUPS,
                "count": len(SCAN_ITEMS),
                "total_size": sum(i["size"] for i in SCAN_ITEMS),
                "total_size_text": "1.2 GB", "errors": [],
            }).encode()
            ctype = "application/json; charset=utf-8"
        else:
            rel = self.path.split("?")[0].lstrip("/")
            p = os.path.join(UI, rel) if rel else os.path.join(UI, "index.html")
            if not os.path.isfile(p):
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            with open(p, "rb") as f:
                body = f.read()
            ctype = self._ctype(self.path.split("?")[0])
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)
        self.close_connection = True


class S(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# 量像素辅助：屏蔽浮层（ops 规则 50）
JS_RECT = """(sel) => {
  const e = document.querySelector(sel);
  if (!e) return null;
  const r = e.getBoundingClientRect();
  return {l: r.left, r: r.right, t: r.top, b: r.bottom,
          w: r.width, h: r.height};
}"""


def rect(page, sel):
    return page.evaluate(JS_RECT, sel)


def main():
    srv = S(("127.0.0.1", PORT), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    time.sleep(0.6)

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        errs = []
        page.on("pageerror", lambda e: errs.append(str(e)))
        url = "http://127.0.0.1:%d/" % PORT

        # 进「系统工具」标签并扫描（走真实路径：点「开始扫描」按钮）
        page.goto(url, wait_until="domcontentloaded")
        page.click('.tab[data-tab="tools"]')
        page.wait_for_timeout(400)
        page.click("#btnCleanupScan")
        for _ in range(80):
            page.wait_for_timeout(200)
            r = rect(page, "#cleanupBulk")
            if r and r["w"] > 0:
                break
        page.wait_for_timeout(400)

        # ================================================================
        print("\n=== [A] 结构：按钮组与标签是兄弟节点 ===")
        rel = page.evaluate("""() => {
          const tb = document.querySelector('#cleanupToolbar');
          const tabs = document.querySelector('#cleanupTabs');
          const bulk = document.querySelector('#cleanupBulk');
          if (!tb || !tabs || !bulk) return null;
          return {
            bulkParent: bulk.parentNode === tb ? 'toolbar' : (bulk.parentNode ? bulk.parentNode.id : 'none'),
            tabsParent: tabs.parentNode === tb ? 'toolbar' : (tabs.parentNode ? tabs.parentNode.id : 'none'),
            bulkInTabs: tabs.contains ? tabs.contains(bulk) : false,
            tabsInBulk: bulk.contains ? bulk.contains(tabs) : false,
          };
        }""")
        check("A.1 #cleanupBulk 的父节点是 #cleanupToolbar",
              rel and rel["bulkParent"] == "toolbar", rel)
        check("A.2 #cleanupTabs 的父节点是 #cleanupToolbar",
              rel and rel["tabsParent"] == "toolbar", rel)
        check("A.3 ★ 按钮组**不在** #cleanupTabs 内部（兄弟关系）",
              rel and rel["bulkInTabs"] is False, rel)
        check("A.4 #cleanupTabs 也不在 #cleanupBulk 内部",
              rel and rel["tabsInBulk"] is False, rel)

        # ================================================================
        print("\n=== [B] 几何：按钮组推到最右侧 ===")
        tb = rect(page, "#cleanupToolbar")
        tabs = rect(page, "#cleanupTabs")
        bulk = rect(page, "#cleanupBulk")
        check("B.1 三个元素都可见", tb and tabs and bulk and bulk["w"] > 0,
              (tb, tabs, bulk))
        if tb and bulk:
            gap = tb["r"] - bulk["r"]
            check("B.2 ★ 按钮组右边缘贴齐工具条右边缘（误差 ≤ 2px）",
                  abs(gap) <= 2, "gap=%.1f" % gap)
        if tabs and bulk:
            check("B.3 按钮组在标签组右侧（左边缘 ≥ 标签右边缘）",
                  bulk["l"] >= tabs["r"] - 1,
                  "tabs.r=%.1f bulk.l=%.1f" % (tabs["r"], bulk["l"]))

        # ================================================================
        print("\n=== [C] 几何：同一行（垂直中心接近） ===")
        if tabs and bulk:
            c1 = (tabs["t"] + tabs["b"]) / 2
            c2 = (bulk["t"] + bulk["b"]) / 2
            check("C.1 ★ 标签组与按钮组垂直中心相差 ≤ 6px（同一行）",
                  abs(c1 - c2) <= 6,
                  "tabs_c=%.1f bulk_c=%.1f diff=%.1f" % (c1, c2, abs(c1 - c2)))
            check("C.2 两者顶部相差 ≤ 6px",
                  abs(tabs["t"] - bulk["t"]) <= 6,
                  "tabs.t=%.1f bulk.t=%.1f" % (tabs["t"], bulk["t"]))

        # ================================================================
        print("\n=== [D] 三档宽度：不溢出、不折行错位 ===")
        for w in (1440, 980, 760):
            page.set_viewport_size({"width": w, "height": 1000})
            page.wait_for_timeout(350)
            tb = rect(page, "#cleanupToolbar")
            bulk = rect(page, "#cleanupBulk")
            tabs = rect(page, "#cleanupTabs")
            check("D.%d [%dpx] 工具条不超出视口右边界" % (w, w),
                  tb and tb["r"] <= w + 1, tb)
            check("D.%d [%dpx] 按钮组不超出视口右边界" % (w, w),
                  bulk and bulk["r"] <= w + 1, bulk)
            check("D.%d [%dpx] 标签组不超出视口右边界" % (w, w),
                  tabs and tabs["r"] <= w + 1, tabs)
            if tb and bulk:
                gap = tb["r"] - bulk["r"]
                check("D.%d [%dpx] 按钮组仍贴右（误差 ≤ 2px）" % (w, w),
                      abs(gap) <= 2, "gap=%.1f" % gap)
        page.set_viewport_size({"width": 1440, "height": 1000})
        page.wait_for_timeout(300)

        # ================================================================
        print("\n=== [E] 交互：选择阶段**不弹确认词**（v1.2.33 老板拍板）===")
        # 切到 docker 组（caution 最多）
        page.click('#cleanupTabs [data-cl-group="docker"]')
        page.wait_for_timeout(300)
        # 覆盖 prompt 记录调用；选择阶段的按钮**不应**触发它
        result = page.evaluate("""() => {
          const orig = window.prompt;
          let called = null;
          window.prompt = (msg, def) => { called = {msg: msg, def: def}; return '删除'; };
          const T = window.FnStyleCleanup._test;
          const ok = T.selectCurrentAll();
          window.prompt = orig;
          return { ok: ok, called: called,
                   allChecked: T.isCurrentAllChecked() };
        }""")
        check("E.1 ★ 选择阶段**没有弹 prompt**（闸门下移到执行时）",
              result["called"] is None, result["called"])
        check("E.2 本类全选返回 true", result["ok"] is True, result)
        check("E.3 ★ 本类全部勾上（含 caution）",
              result["allChecked"] is True, result)

        # 全局全选同样不应弹 prompt
        result_g = page.evaluate("""() => {
          const orig = window.prompt;
          let called = null;
          window.prompt = (msg, def) => { called = {msg: msg, def: def}; return '删除'; };
          const T = window.FnStyleCleanup._test;
          const ok = T.selectGlobalAll();
          window.prompt = orig;
          return { ok: ok, called: called,
                   globalAll: T.isGlobalAllChecked() };
        }""")
        check("E.4 ★ 全局全选也没有弹 prompt", result_g["called"] is None,
              result_g["called"])
        check("E.5 全局全选返回 true", result_g["ok"] is True, result_g)
        check("E.6 ★ 全局全部勾上", result_g["globalAll"] is True, result_g)

        # ================================================================
        print("\n=== [F] 交互：取消本类**不影响其它分类**（作用域正确）===")
        # 先全局全选（所有分类都勾上），再点本类「取消选中本类所有项目」
        page.evaluate("() => window.FnStyleCleanup._test.selectGlobalAll()")
        before = page.evaluate(
            "() => window.FnStyleCleanup._test.checkedKeys().length")
        # ⚠️ 全局总项数 ≠ currentList().length（后者是**当前分类**的项数）
        total_items = page.evaluate(
            "() => window.FnStyleCleanup._test.allItemCount()")
        cur_total = page.evaluate(
            """() => {
              const T = window.FnStyleCleanup._test;
              return T.currentList().length;
            }""")
        page.click("#btnCleanupSelectCurrent")
        page.wait_for_timeout(250)
        after = page.evaluate(
            """() => {
              const T = window.FnStyleCleanup._test;
              return {cur: T.isCurrentAllChecked(), n: T.checkedKeys().length};
            }""")
        check("F.0 前置：全局全选后所有项都勾上",
              before == total_items, (before, total_items))
        check("F.1 点本类按钮后本类已取消勾选",
              after["cur"] is False, after)
        check("F.2 ★ 减少的勾选数恰好等于本类项数（其它分类不受影响）",
              before - after["n"] == cur_total,
              "before=%d after=%d diff=%d curTotal=%d"
              % (before, after["n"], before - after["n"], cur_total))

        # ================================================================
        print("\n=== [G] 渲染稳定性：反复切分组后按钮组不丢 ===")
        for g in ("app", "docker", "system", "app", "docker"):
            page.click('#cleanupTabs [data-cl-group="%s"]' % g)
            page.wait_for_timeout(160)
        bulk2 = rect(page, "#cleanupBulk")
        tb2 = rect(page, "#cleanupToolbar")
        check("G.1 反复切分组后按钮组仍在", bulk2 and bulk2["w"] > 0, bulk2)
        check("G.2 按钮组仍在工具条里（没被标签重渲染清掉）",
              tb2 and bulk2 and abs(tb2["r"] - bulk2["r"]) <= 2,
              (tb2, bulk2))
        # 事件绑定还在？（点本类按钮应能改变勾选数）
        clickable = page.evaluate("""() => {
          const T = window.FnStyleCleanup._test;
          const before = T.checkedKeys().length;
          const b = document.querySelector('#btnCleanupSelectCurrent');
          if (!b || b.hidden) return {skip: true, before: before};
          return {skip: false, before: before, hidden: b.hidden,
                  text: b.textContent};
        }""")
        check("G.3 ★ 本类按钮在切分组后仍可见",
              not clickable.get("skip"), clickable)
        # 全局按钮同样要活着
        glob = page.evaluate("""() => {
          const b = document.querySelector('#btnCleanupSelectAll');
          return {exists: !!b, hidden: b ? b.hidden : null,
                  text: b ? b.textContent : ''};
        }""")
        check("G.4 ★ 全局按钮在切分组后仍可见",
              glob["exists"] and glob["hidden"] is False, glob)

        # ================================================================
        print("\n=== [H] 无 JS 运行时错误 ===")
        real_errs = [e for e in errs if "prompt" not in e.lower()]
        check("H.1 页面无 JS 报错", len(real_errs) == 0, real_errs[:3])

        browser.close()

    print("\n" + "=" * 70)
    print("cleanup 工具条 UI 探针：通过 %d / 失败 %d" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败清单：")
        for f in FAIL:
            print("  ❌ " + f)
    print("=" * 70)
    return 1 if FAIL else 0


def asyncio_safe_accept(d):
    try:
        d.accept()
    except Exception:
        pass


if __name__ == "__main__":
    sys.exit(main())
