#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔴 回归：Docker 面板**发布形态选择器**的 UI 几何（v1.2.1 新增）。

★ 为什么要有这个探针（老板铁律：像素对齐用脚本实测，不靠肉眼）
--------------------------------------------------------------------------
新增了「形态」下拉（同源网关 / 直连端口），它与「端口」输入框、
「发布到桌面」按钮在**同一行 flex 容器**（.di-action）里。
⇒ 一旦宽度不够或高度不一致，会出现：
  · 「端口」二字被挤成上下两行（老板明确反感这种排版）
  · 下拉与输入框基线错位
  · 窄屏（980/760）下整行溢出

⇒ 本探针用无头浏览器**实测像素**：getBoundingClientRect 逐项量。

★★ 为什么是「自托管」模式（2026-12-04 实测踩坑后重构）
--------------------------------------------------------------------------
第一版依赖外部 `preview.py` 服务（http://127.0.0.1:8770/），
结果**切 tab 一直超时**，排查了 40 分钟才定位到真凶：
  ★ WorkBuddy 的沙箱 broker 会 hook 后台子进程的**文件读取**。
    父 Bash 调用结束后 attempt 关闭 ⇒ 服务进程里
    `path.read_bytes()` 抛 `_BrokerProtocolError` ⇒
    send_file 捕获 OSError ⇒ **全部 404**。
    ⇒ 「进程还活着、端口还监听，但一读文件就 404」。
    ⇒ 这不是 preview.py 的 bug，是 WorkBuddy 环境特性。
⇒ 现在改为：**探针自己用 route.fulfill 从磁盘供给资源**，
  浏览器不经过任何外部进程 ⇒ 跨调用也稳定，且不依赖 NAS、不占端口。

用法：
    python3 verify/verify_docker_desktop_modes_ui.py            # 自托管（推荐）
    python3 verify/verify_docker_desktop_modes_ui.py --url ...  # 连外部服务（调试用）
"""

import argparse
import json
import os
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI_DIR = os.path.join(ROOT, "app", "ui")

FAILURES = []
CHECKS = [0]

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
}


def check(name, cond, detail=""):
    CHECKS[0] += 1
    if cond:
        print("  ✅ %s" % name)
    else:
        print("  ❌ %s%s" % (name, ("  —— %s" % detail) if detail else ""))
        FAILURES.append(name)


# 注入的 mock 容器列表（覆盖：普通容器 / labels 声明 direct / 已发布容器）
MOCK_ITEMS = [
    {"id": "aaa111", "name": "mockapp", "image": "mock/img:1", "state": "running",
     "status": "Up 2 hours", "ports": [{"public": 5244, "private": 5244,
                                        "type": "tcp"}],
     "suggestPort": 5244, "published": False, "mode": "gateway"},
    {"id": "bbb222", "name": "mockdirect", "image": "mock/direct:1",
     "state": "running", "status": "Up 1 hour",
     "ports": [{"public": 8080, "private": 8080, "type": "tcp"}],
     "suggestPort": 8080, "published": False, "mode": "direct"},
    {"id": "ccc333", "name": "mockdone", "image": "mock/done:1", "state": "running",
     "status": "Up 3 hours",
     "ports": [{"public": 9000, "private": 9000, "type": "tcp"}],
     "suggestPort": 9000, "published": True, "pkgName": "fnstyle-dk-mockdone"},
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="", help="外部服务地址（留空=自托管，推荐）")
    ap.add_argument("--shot", default="")
    args = ap.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        print("❌ 缺 playwright：%r" % (e,))
        return 2

    print("=" * 70)
    print("Docker 面板 · 发布形态选择器 UI 几何回归")
    print("=" * 70)
    print("模式：%s" % ("外部服务 %s" % args.url if args.url else "自托管（从磁盘供给资源）"))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = browser.new_context(viewport={"width": 1440, "height": 960})
        page = ctx.new_page()

        def _route(route):
            """拦截所有请求：
               · api/docker/apps ⇒ 注入 mock 数据（不依赖真 NAS）
               · 其它静态资源 ⇒ 从磁盘读出来 fulfill（自托管模式）
               · 外部服务模式 ⇒ 直接放行
            """
            url = route.request.url or ""
            if "api/docker/apps" in url:
                body = json.dumps({"success": True, "items": MOCK_ITEMS,
                                   "hidden": []})
                route.fulfill(status=200, content_type="application/json",
                              body=body)
                return
            if args.url:
                route.continue_()
                return
            # ---- 自托管：从 app/ui/ 取文件 ----
            from urllib.parse import urlparse
            path = urlparse(url).path
            if path in ("", "/"):
                path = "/index.html"
            rel = path.lstrip("/")
            target = os.path.join(UI_DIR, rel)
            if not os.path.isfile(target):
                route.fulfill(status=404, content_type="text/plain",
                              body="not found: %s" % rel)
                return
            ext = os.path.splitext(target)[1].lower()
            with open(target, "rb") as f:
                data = f.read()
            route.fulfill(status=200,
                          content_type=MIME.get(ext, "application/octet-stream"),
                          body=data)
        page.route("**/*", _route)

        # 首页 URL：自托管时用 about:blank + 直接注入 DOM 更稳，
        # 但 index.html 里的 tab 切换逻辑在 app.js 里，
        # ⇒ 自托管也要真加载 index.html 才能测到真实交互。
        target_url = args.url or "http://fnstyle.local/index.html"

        try:
            page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
        except Exception as e:
            print("❌ 打开页面失败：%r" % (e,))
            browser.close()
            return 2

        # 切到「系统工具」tab
        try:
            page.click('[data-tab="tools"]', timeout=8000)
            page.wait_for_timeout(700)
        except Exception as e:
            print("❌ 切 tab 失败：%r" % (e,))
            try:
                print("   页面标题：%r" % page.title())
                print("   页面正文前 300 字：%r" % (page.inner_text("body") or "")[:300])
            except Exception:
                pass
            browser.close()
            return 2

        # 等待列表渲染
        try:
            page.wait_for_selector(".docker-item", timeout=10000)
            page.wait_for_timeout(400)
        except Exception as e:
            print("❌ Docker 列表未渲染：%r" % (e,))
            browser.close()
            return 2

        # ------------------------------------------------------------ ①
        print("\n【①】形态下拉存在且默认 gateway")
        sel_count = page.locator(".docker-item .di-mode").count()
        check("未发布态容器各有一个形态下拉（2 个）", sel_count == 2,
              "实际=%d" % sel_count)

        first = page.locator(".docker-item").first
        sel0 = first.locator(".di-mode")
        check("第 1 个容器（普通）下拉值为 gateway",
              sel0.input_value() == "gateway",
              "实际=%r" % sel0.input_value())

        # ------------------------------------------------------------ ⑧
        print("\n【⑧】反向用例：labels 声明 direct 的容器 ⇒ 下拉预选 direct")
        second = page.locator(".docker-item").nth(1)
        sel1 = second.locator(".di-mode")
        check("第 2 个容器（声明 direct）下拉值为 direct",
              sel1.input_value() == "direct",
              "实际=%r" % sel1.input_value())

        # ------------------------------------------------------------ ②
        print("\n【②】下拉与端口输入框同高（基线对齐）")
        geo = page.evaluate("""() => {
          const out = [];
          document.querySelectorAll('.docker-item').forEach((item, i) => {
            const port = item.querySelector('.di-port');
            const mode = item.querySelector('.di-mode');
            const btn  = item.querySelector('[data-publish]');
            if (!port || !mode) return;
            const pr = port.getBoundingClientRect();
            const mr = mode.getBoundingClientRect();
            const br = btn ? btn.getBoundingClientRect() : null;
            const itemR = item.getBoundingClientRect();
            out.push({
              i, portH: pr.height, modeH: mr.height,
              portW: pr.width, modeW: mr.width,
              modeRight: mr.right, itemRight: itemR.right,
              btnH: br ? br.height : null,
              modeTop: mr.top, portTop: pr.top,
              overflow: mr.right > itemR.right + 0.5
            });
          });
          return out;
        }""")
        check("量到至少 2 个容器", len(geo) >= 2, repr(geo))
        for g in geo:
            d = abs(g["portH"] - g["modeH"])
            check("容器%d 下拉与端口输入框同高（差 %.1fpx）" % (g["i"], d),
                  d <= 1.0,
                  "port=%.1f mode=%.1f" % (g["portH"], g["modeH"]))
            check("容器%d 顶部对齐（差 %.1fpx）" % (g["i"],
                                                abs(g["modeTop"] - g["portTop"])),
                  abs(g["modeTop"] - g["portTop"]) <= 1.5,
                  "portTop=%.1f modeTop=%.1f" % (g["portTop"], g["modeTop"]))
            check("容器%d 下拉未溢出容器右边界" % g["i"], not g["overflow"],
                  "modeRight=%.1f itemRight=%.1f" % (g["modeRight"],
                                                     g["itemRight"]))

        # ------------------------------------------------------------ ③
        print("\n【③】「端口」「形态」标签单行不换行")
        lab = page.evaluate("""() => {
          const out = [];
          document.querySelectorAll('.docker-item').forEach((item, i) => {
            const pl = item.querySelector('.di-port-label');
            const ml = item.querySelector('.di-mode-label');
            if (!pl) return;
            const pr = pl.getBoundingClientRect();
            const mr = ml ? ml.getBoundingClientRect() : null;
            out.push({i, portLabH: pr.height, portLabW: pr.width,
                      modeLabH: mr ? mr.height : null,
                      modeLabW: mr ? mr.width : null});
          });
          return out;
        }""")
        for l in lab:
            # 单行判定：高度 < 20px（16px 字号 × 1.6 行高 ≈ 25.6px 是两行；
            # 单行约 18~19px）
            check("容器%d 「端口」标签单行（高 %.1fpx）" % (l["i"], l["portLabH"]),
                  l["portLabH"] < 22, "实际=%.1f" % l["portLabH"])
            if l["modeLabH"] is not None:
                check("容器%d 「形态」标签单行（高 %.1fpx）"
                      % (l["i"], l["modeLabH"]),
                      l["modeLabH"] < 22, "实际=%.1f" % l["modeLabH"])

        # ------------------------------------------------------------ ④
        print("\n【④】说明文字存在且不溢出")
        hint = page.evaluate("""() => {
          const out = [];
          document.querySelectorAll('.di-mode-hint').forEach((h, i) => {
            const r = h.getBoundingClientRect();
            const p = h.parentElement.getBoundingClientRect();
            out.push({i, h: r.height, w: r.width, overflow: r.right > p.right + 1,
                      text: (h.textContent || '').slice(0, 12)});
          });
          return out;
        }""")
        check("有说明文字（2 条）", len(hint) == 2, repr(len(hint)))
        for h in hint:
            check("说明%d 不溢出父容器" % h["i"], not h["overflow"], repr(h))
            check("说明%d 有内容" % h["i"], len(h["text"]) > 4, repr(h["text"]))

        # ------------------------------------------------------------ ⑤
        print("\n【⑤】切换到 direct ⇒ 说明文字变化且带 warn 样式")
        before = sel0.input_value()
        hint0 = first.locator(".di-mode-hint")
        t_before = hint0.text_content() or ""
        sel0.select_option("direct")
        page.wait_for_timeout(250)
        t_after = hint0.text_content() or ""
        cls = hint0.get_attribute("class") or ""
        check("下拉值切到 direct", sel0.input_value() == "direct",
              "实际=%r（原 %r）" % (sel0.input_value(), before))
        check("说明文字随形态变化", t_before != t_after,
              "前=%r 后=%r" % (t_before[:24], t_after[:24]))
        check("direct 形态说明带 warn 样式", "warn" in cls, "实际=%r" % cls)
        # 切回 gateway，warn 应消失
        sel0.select_option("gateway")
        page.wait_for_timeout(200)
        cls2 = hint0.get_attribute("class") or ""
        check("gateway 形态说明不带 warn", "warn" not in cls2,
              "实际=%r" % cls2)

        # ------------------------------------------------------------ ⑦
        print("\n【⑦】已发布态不渲染形态下拉")
        third = page.locator(".docker-item").nth(2)
        check("已发布容器没有形态下拉",
              third.locator(".di-mode").count() == 0,
              "实际=%d" % third.locator(".di-mode").count())
        check("已发布容器端口输入框是禁用的",
              third.locator(".di-port").is_disabled())

        # ------------------------------------------------------------ ⑥
        print("\n【⑥】窄屏（980 / 760）不溢出")
        for w in (980, 760):
            page.set_viewport_size({"width": w, "height": 960})
            page.wait_for_timeout(450)
            ov = page.evaluate("""(w) => {
              const out = {docOverflow: document.documentElement.scrollWidth >
                           document.documentElement.clientWidth + 1, items: []};
              document.querySelectorAll('.docker-item').forEach((item, i) => {
                const r = item.getBoundingClientRect();
                const act = item.querySelector('.di-action');
                const ar = act ? act.getBoundingClientRect() : null;
                const hint = item.querySelector('.di-mode-hint');
                const hr = hint ? hint.getBoundingClientRect() : null;
                const btn = item.querySelector('[data-publish]');
                const br = btn ? btn.getBoundingClientRect() : null;
                out.items.push({
                  i,
                  itemRight: r.right,
                  itemLeft: r.left,
                  itemW: r.width,
                  actionRight: ar ? ar.right : null,
                  actionW: ar ? ar.width : null,
                  overflow: ar ? (ar.right > r.right + 1) : false,
                  // 说明文字是卡片层子元素，必须也在卡片内
                  hintOverflow: hr ? (hr.right > r.right + 1) : false,
                  // 按钮必须落在卡片可视范围内（不能被反向溢出挤出去）
                  btnVisible: br ? (br.right <= r.right + 1 && br.left >= r.left - 1)
                                 : null,
                  btnRight: br ? br.right : null
                });
              });
              return out;
            }""", w)
            check("%dpx：整页无横向溢出" % w, not ov["docOverflow"],
                  "scrollWidth > clientWidth")
            for it in ov["items"]:
                check("%dpx 容器%d：操作区未溢出" % (w, it["i"]),
                      not it["overflow"],
                      "actionRight=%s actionW=%s itemRight=%.1f itemW=%.1f"
                      % (it["actionRight"], it["actionW"], it["itemRight"],
                         it["itemW"]))
                check("%dpx 容器%d：说明文字未溢出" % (w, it["i"]),
                      not it["hintOverflow"], "hintRight > itemRight")
                check("%dpx 容器%d：发布按钮在可视区内" % (w, it["i"]),
                      it["btnVisible"] is not False,
                      "btnRight=%s itemRight=%.1f" % (it["btnRight"],
                                                     it["itemRight"]))

        # 截图存档
        if args.shot:
            page.set_viewport_size({"width": 1440, "height": 960})
            page.wait_for_timeout(400)
            try:
                page.screenshot(path=args.shot, full_page=False)
                print("\n  📷 截图已保存：%s" % args.shot)
            except Exception as e:
                print("  ⚠️ 截图失败：%r" % (e,))

        browser.close()

    print("\n" + "=" * 70)
    if FAILURES:
        print("❌ 失败 %d / %d 项：%s" % (len(FAILURES), CHECKS[0],
                                          ", ".join(FAILURES)))
        return 1
    print("✅ 全部通过（%d 项）" % CHECKS[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
