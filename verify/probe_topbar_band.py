#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
探针：FnStyle 标题栏横带（.topbar-band）—— 分隔线拉通 + 颜色区分（v1.1.105）

【背景：老板实机截图指出的问题】
  截图上标题栏底部那条分隔线**左右各断一截**。像素实测（1920×420 截图）：
    - 线所在行：y = 275~276（1px）
    - 线的实际范围：x = 133 → 1710
    - 左侧断口：31px
    - 右侧断口：34px
    - 线色：(215,220,226) = #d8dee4 = 浅色模式的 --border（太淡，区分度不足）
  根因：分隔线挂在 .topbar 上，而 .topbar 被包在 .wrap（max-width:1180px +
  padding:1.4rem）里 ⇒ 只画到内容盒宽度，永远通不到窗口两侧。
  正解：把分隔线挂到铺满视口宽度的 header.topbar-band 上（私人手册 v1.3.0 同款）。

【本探针断言的全是「几何 / 像素」，不是源码字符串】
  A. 结构：band 存在、在 body 直接子级、含 .topbar
  B. 几何：band 左右边界贴视口边缘（0 和 clientWidth）⇒ 拉通
  C. 分隔线：左右两端像素都真的有「线色」⇒ 真的贯通，不是只画中间
  D. 颜色：线色 == --border-strong，且 band 背景 != 内容区背景 ⇒ 明显区分
  E. 回归：.topbar 文字/右侧胶囊仍在、.tabs 还在 .wrap 里、update-banner 仍在
  F. 响应式：窄屏下 band 仍然贯通、标题栏不出现巨大空洞

【反向验证】见 verify/verify_topbar_band_revert.sh
"""
import os
import re
import sys
import json
import subprocess
import threading
import functools
import http.server
import socketserver
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(ROOT, "app", "ui")

PASS = []
FAIL = []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("  [PASS] %s" % name)
    else:
        FAIL.append((name, detail))
        print("  [FAIL] %s  <<< %s" % (name, detail))


def free_port():
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=UI, **kw)

    def log_message(self, *a):
        pass


def serve():
    port = free_port()
    httpd = socketserver.TCPServer(("127.0.0.1", port), Handler)
    httpd.allow_reuse_address = True
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return port, httpd


def css_var(page, name):
    return page.evaluate(
        """(n) => {
            const cs = getComputedStyle(document.documentElement);
            return cs.getPropertyValue(n).trim();
        }""",
        name,
    )


def hex2rgb(s):
    """支持 '#rgb' / '#rrggbb' / 'rgb(r,g,b)' / 'rgba(r,g,b,a)' 四种形态。
    ⚠️ computedStyle 返回的是 'rgb(...)'，不是 hex —— 只解析 hex 会全判失败。
    返回 (r,g,b) 三元组；alpha 单独用 alpha_of() 取。"""
    if not s:
        return None
    s = s.strip()
    m = re.match(r"^rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)", s)
    if m:
        return (int(float(m.group(1))), int(float(m.group(2))), int(float(m.group(3))))
    m = re.match(r"^#([0-9a-fA-F]{3,8})$", s)
    if not m:
        return None
    h = m.group(1)
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    if len(h) == 6:
        h += "ff"
    try:
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    except Exception:
        return None


def alpha_of(s):
    """从 'rgba(r,g,b,a)' 里取 alpha；rgb(...) 或 hex 视为 1。"""
    if not s:
        return 1.0
    s = s.strip()
    m = re.match(r"^rgba?\([^)]*?,\s*([\d.]+)\s*\)", s)
    if m:
        try:
            return float(m.group(1))
        except Exception:
            return 1.0
    return 1.0


def rgb2hex(rgb):
    if rgb is None:
        return None
    return "#%02x%02x%02x" % tuple(rgb[:3])


def near(c1, c2, tol=14):
    if c1 is None or c2 is None:
        return False
    return all(abs(int(a) - int(b)) <= tol for a, b in zip(c1[:3], c2[:3]))


def main():
    from playwright.sync_api import sync_playwright

    port, httpd = serve()
    url = "http://127.0.0.1:%d/index.html" % port
    print("harness: %s\n" % url)

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={"width": 1600, "height": 1000})
            page.goto(url, wait_until="load")
            page.wait_for_timeout(700)
            # ⚠️ 本地 harness 没有后端 ⇒ 页面会弹「错误 toast」（DIV.toast.err.show），
            #    它是 fixed 浮层，**会盖住标题栏下边缘那条线** ⇒ 量线结果失真
            #    （曾实测覆盖率 78.6%，缺口段 1233~1572 正是 toast 的位置）。
            #    量线之前先把 toast 全部隐藏，保证量到的是「线本身」。
            page.evaluate(
                """() => {
                    const st = document.createElement('style');
                    st.id = '__probe_hide_toast';
                    st.textContent = '.toast{display:none !important;}';
                    document.head.appendChild(st);
                }"""
            )
            page.wait_for_timeout(200)

            # ---------------- A. 结构 ----------------
            print("=== A. 结构 ===")
            a = page.evaluate(
                """() => {
                    const band = document.querySelector('.topbar-band');
                    const tb = document.querySelector('.topbar');
                    const bodyKids = Array.from(document.body.children).map(e => e.tagName + '.' + e.className);
                    return {
                        hasBand: !!band,
                        bandTag: band ? band.tagName : null,
                        bandIsHeader: band ? band.tagName === 'HEADER' : false,
                        bandParentIsBody: band ? band.parentElement === document.body : false,
                        hasTopbar: !!tb,
                        tbInBand: band && tb ? band.contains(tb) : false,
                        tbHasWrap: tb ? tb.classList.contains('wrap') : false,
                        bandDirectChildren: band ? Array.from(band.children).map(e => e.className) : [],
                        bodyKids: bodyKids,
                        wrapCount: document.querySelectorAll('.wrap').length,
                    };
                }"""
            )
            check("A1 .topbar-band 存在", a["hasBand"], str(a))
            check("A2 band 是 <header> 语义标签", a["bandIsHeader"], str(a))
            check("A3 band 是 body 的直接子级（不在 .wrap 里）", a["bandParentIsBody"], str(a))
            check("A4 band 内含 .topbar", a["tbInBand"], str(a))
            check("A5 .topbar 同时带 .wrap 类（限宽居中）", a["tbHasWrap"], str(a))
            check("A6 band 只有一个直接子元素", len(a["bandDirectChildren"]) == 1, str(a["bandDirectChildren"]))
            check("A7 页面有两个 .wrap（band 内 + 内容区）", a["wrapCount"] == 2, str(a))

            # ---------------- B. 几何：band 铺满 body ----------------
            print("\n=== B. 几何：band 铺满内容区 ===")
            b = page.evaluate(
                """() => {
                    const band = document.querySelector('.topbar-band');
                    const r = band.getBoundingClientRect();
                    const bodyR = document.body.getBoundingClientRect();
                    return {
                        left: r.left, right: r.right, width: r.width,
                        vw: document.documentElement.clientWidth,
                        bodyW: document.body.clientWidth,
                        bodyLeft: bodyR.left, bodyRight: bodyR.right,
                        scrollW: document.documentElement.scrollWidth,
                        hasHScroll: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
                    };
                }"""
            )
            # ⚠️ 度量基准说明：html 上有 scrollbar-gutter: stable，
            #    body 宽度 = clientWidth - 滚动条槽宽（本环境 9px）。
            #    band 铺满的是 **body**（窗口内容区）—— 这才是「拉通」的正解；
            #    滚动条槽是滚动条自己的地盘，线断在那里视觉上被滑块压住，不是断口。
            check("B1 band 左边界贴 body 左缘（left <= 0.5）", b["left"] <= 0.5, str(b))
            check("B2 band 右边界贴 body 右缘（right >= bodyW-0.5）",
                  b["right"] >= b["bodyW"] - 0.5, str(b))
            check("B3 band 宽度 == body 宽度（不再受 .wrap 的 1180px 限制）",
                  abs(b["width"] - b["bodyW"]) <= 1, str(b))
            check("B4 band 比 .wrap 的限宽宽得多（证明已拉通全窗）",
                  b["width"] > 1200, str(b))
            check("B5 改造后没有引入横向滚动条", not b["hasHScroll"], str(b))

            # ---------------- C. 分隔线：真的贯通 ----------------
            print("\n=== C. 分隔线贯通（像素级）===")
            # 用 canvas 量不到「border」，改用 elementFromPoint + computedStyle
            c = page.evaluate(
                """() => {
                    const band = document.querySelector('.topbar-band');
                    const cs = getComputedStyle(band);
                    const r = band.getBoundingClientRect();
                    return {
                        borderBottomWidth: cs.borderBottomWidth,
                        borderBottomStyle: cs.borderBottomStyle,
                        borderBottomColor: cs.borderBottomColor,
                        bandBottom: r.bottom,
                        bandTop: r.top,
                        bandHeight: r.height,
                        overflowX: cs.overflowX,
                    };
                }"""
            )
            check("C1 band 有 border-bottom", c["borderBottomWidth"] not in ("0px", ""), str(c))
            check("C2 border-bottom 是实线", c["borderBottomStyle"] == "solid", str(c))
            check("C3 border-bottom 宽度 >= 1px", float(c["borderBottomWidth"].replace("px", "") or 0) >= 1, str(c))

            # ★ 关键断言：线在窗口**左右两端**都存在。
            #   做法：量 band 的下边缘线，在 x = 1px 处和 x = vw-1px 处
            #   各自取「border-bottom 区域的实际像素颜色」——
            #   通过 elementFromPoint 找到 band，再核对 computed border 色。
            #   更硬的验证：把 band 底边整行截图后逐列统计「线色像素」。
            c2 = page.evaluate(
                """() => {
                    const band = document.querySelector('.topbar-band');
                    const r = band.getBoundingClientRect();
                    const bw = document.body.clientWidth;
                    const out = {};
                    for (const [name, x] of [['left1', 1], ['right1', bw - 2], ['mid', Math.round(bw/2)]]) {
                        const el = document.elementFromPoint(x, r.bottom - 0.5);
                        out[name] = el ? (el.className || el.tagName) : null;
                        out[name + '_inBand'] = el ? (el === band || band.contains(el)) : false;
                    }
                    return out;
                }"""
            )
            check("C4 线左端（x=1）命中 band", c2["left1_inBand"], str(c2))
            check("C5 线右端（x=bodyW-2）命中 band", c2["right1_inBand"], str(c2))

            # ★ 最硬的一条：截图后逐列统计线色像素，验证「贯通率」
            #   线在 band 下边缘的 1px（实测 bandBottom≈100.3 时线落在 y=99）。
            #   裁剪区域要覆盖它 ⇒ 从 bandBottom-3 起、高 6px，多留余量。
            y0 = max(0, c["bandBottom"] - 3)
            shot = page.screenshot(clip={"x": 0, "y": y0, "width": b["bodyW"], "height": 6})
            import base64
            import io
            try:
                from PIL import Image
                raw = shot if isinstance(shot, bytes) else base64.b64decode(shot.split(",", 1)[1])
                img = Image.open(io.BytesIO(raw)).convert("RGB")
                px = img.load()
                w, h = img.size
                line_rgb = hex2rgb(c["borderBottomColor"])
                cols = []
                for x in range(w):
                    # 多行里任意一行命中线色即算该列有线
                    hit = False
                    for y in range(h):
                        if near(px[x, y], line_rgb, 10):
                            hit = True
                            break
                    cols.append(hit)
                cols_with_line = sum(1 for v in cols if v)
                ratio = cols_with_line / float(w)
                # 诊断：把「无线」的连续段列出来，真断口能立刻定位
                gaps = []
                g0 = None
                for x in range(w):
                    if not cols[x] and g0 is None:
                        g0 = x
                    elif cols[x] and g0 is not None:
                        gaps.append((g0, x - 1))
                        g0 = None
                if g0 is not None:
                    gaps.append((g0, w - 1))
                big_gaps = [gp for gp in gaps if gp[1] - gp[0] >= 3]
                check("C6 线在整幅宽度上连续（覆盖率 >= 98%%，实测 %.1f%%）" % (ratio * 100),
                      ratio >= 0.98, "ratio=%.4f  线色=%s  band底部y=%.1f  裁剪y0=%.1f  断口=%s" % (
                          ratio, c["borderBottomColor"], c["bandBottom"], y0, big_gaps[:6]))
                check("C7 没有 >=3px 的断口（线是真正贯通的）",
                      len(big_gaps) == 0, "断口=%s" % (big_gaps[:6],))
            except ImportError:
                print("  [SKIP] C6 需要 PIL，未安装")

            # ---------------- D. 颜色区分 ----------------
            print("\n=== D. 颜色：与内容区明显区分 ===")
            d = page.evaluate(
                """() => {
                    const band = document.querySelector('.topbar-band');
                    const tabs = document.querySelector('.tabs');
                    const cs = getComputedStyle(band);
                    const body = getComputedStyle(document.body);
                    return {
                        lineColor: cs.borderBottomColor,
                        bandBg: cs.backgroundColor,
                        bodyBg: body.backgroundColor,
                        strongVar: getComputedStyle(document.documentElement).getPropertyValue('--border-strong').trim(),
                        borderVar: getComputedStyle(document.documentElement).getPropertyValue('--border').trim(),
                        hasShadow: cs.boxShadow !== 'none',
                        tabsTop: tabs ? tabs.getBoundingClientRect().top : null,
                        bandBgAlpha: (() => {
                            const m = cs.backgroundColor.match(/rgba?\\([^)]*?,\\s*([\\d.]+)\\s*\\)/);
                            return m ? parseFloat(m[1]) : 1;
                        })(),
                    };
                }"""
            )
            strong = hex2rgb(d["strongVar"])
            line = hex2rgb(d["lineColor"])
            check("D1 分隔线用 --border-strong（比 --border 重一档）",
                  near(line, strong, 8), "line=%s strong=%s" % (d["lineColor"], d["strongVar"]))
            check("D2 分隔线不是 --border（旧值）",
                  not near(line, hex2rgb(d["borderVar"]), 4),
                  "line=%s border=%s" % (d["lineColor"], d["borderVar"]))
            band_bg = hex2rgb(d["bandBg"])
            body_bg = hex2rgb(d["bodyBg"])
            # ⚠️ D3 的正确判定（v1.1.105 修正）：
            #   原来的写法 `not near(band_bg, body_bg)` 是**反的** ——
            #   band 背景被删成透明时 backgroundColor = rgba(0,0,0,0)，
            #   与 body 的 #f6f8fa 差得极远 ⇒ near=False ⇒ not near=True ⇒ 断言通过
            #   ⇒ 「去掉背景」这种改动探针抓不到（反向验证 R5 假绿）。
            #   正确判定：band 必须①有实色（alpha>0，且不是纯黑）②且与 body 背景有可见差异。
            band_alpha = d.get("bandBgAlpha", 1)
            check("D3a band 有实色背景（不是 transparent）",
                  band_bg is not None and band_alpha > 0.5 and band_bg != (0, 0, 0),
                  "band=%s alpha=%s" % (d["bandBg"], band_alpha))
            check("D3b band 背景与内容区背景有可见差异（标题栏独立成块）",
                  band_bg is not None and body_bg is not None and not near(band_bg, body_bg, 6),
                  "band=%s body=%s" % (d["bandBg"], d["bodyBg"]))
            check("D4 band 带投影（浮在内容之上）", d["hasShadow"], str(d))

            # ---------------- E. 回归 ----------------
            print("\n=== E. 回归（原有元素不许丢）===")
            e = page.evaluate(
                """() => {
                    const tb = document.querySelector('.topbar');
                    const tabs = document.querySelector('.tabs');
                    const wrap = document.querySelector('.wrap:not(.topbar)');
                    const banner = document.querySelector('#updateBanner');
                    const ver = document.querySelector('#verPill');
                    const upd = document.querySelector('#tbCheckUpdate');
                    const h1 = tb ? tb.querySelector('h1') : null;
                    const sub = tb ? tb.querySelector('.sub') : null;
                    const tr = tb ? tb.querySelector('.topbar-right') : null;
                    return {
                        h1Text: h1 ? h1.textContent.trim() : null,
                        subText: sub ? sub.textContent.trim() : null,
                        verText: ver ? ver.textContent.trim() : null,
                        hasUpdateBtn: !!upd,
                        hasTopbarRight: !!tr,
                        tabsInWrap: tabs ? !!tabs.closest('.wrap') : false,
                        tabsInBand: tabs ? !!tabs.closest('.topbar-band') : false,
                        bannerInWrap: banner ? !!banner.closest('.wrap') : false,
                        bannerInBand: banner ? !!banner.closest('.topbar-band') : false,
                        wrapExists: !!wrap,
                    };
                }"""
            )
            check("E1 标题文字还在", e["h1Text"] == "FnStyle", str(e))
            check("E2 副标题还在", bool(e["subText"]) and "飞牛" in e["subText"], str(e))
            # 版本胶囊的期望值从 manifest 动态读，不写死版本号
            # （写死 ⇒ 每升一版都要改探针，容易漏改变成假红）
            import re as _re
            manifest_path = os.path.join(ROOT, "manifest")
            expect_ver = ""
            try:
                with open(manifest_path, encoding="utf-8") as fh:
                    for ln in fh:
                        if ln.startswith("version"):
                            m = _re.search(r"=\s*([0-9.]+)", ln)
                            if m:
                                expect_ver = "v" + m.group(1)
                            break
            except Exception:
                pass
            check("E3 版本胶囊还在且与 manifest 一致（%s）" % (expect_ver or "?"),
                  bool(expect_ver) and e["verText"] == expect_ver, str(e))
            check("E4 「检查更新」按钮还在", e["hasUpdateBtn"], str(e))
            check("E5 顶栏右侧容器还在", e["hasTopbarRight"], str(e))
            check("E6 标签页仍属于内容区 .wrap（没被卷进 band）",
                  e["tabsInWrap"] and not e["tabsInBand"], str(e))
            check("E7 更新横幅仍在内容区 .wrap 里",
                  e["bannerInWrap"] and not e["bannerInBand"], str(e))

            # 标题栏与标签页之间必须有间距（不能贴着线）
            gap = d["tabsTop"] - c["bandBottom"]
            check("E8 标签页与分隔线之间有留白（>= 12px，实测 %.1fpx）" % gap, gap >= 12, "gap=%.1f" % gap)

            # ---------------- F. 窄屏 ----------------
            print("\n=== F. 窄屏（响应式）===")
            page.set_viewport_size({"width": 620, "height": 900})
            page.wait_for_timeout(400)
            f = page.evaluate(
                """() => {
                    const band = document.querySelector('.topbar-band');
                    const tb = document.querySelector('.topbar');
                    const r = band.getBoundingClientRect();
                    const cs = getComputedStyle(band);
                    const tr = tb.getBoundingClientRect();
                    const bw = document.body.clientWidth;
                    return {
                        left: r.left, right: r.right, vw: document.documentElement.clientWidth,
                        bodyW: bw, width: r.width,
                        borderBottomWidth: cs.borderBottomWidth,
                        tbHeight: tr.height,
                        hasHScroll: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
                    };
                }"""
            )
            check("F1 窄屏 band 仍铺满 body", abs(f["width"] - f["bodyW"]) <= 1, str(f))
            check("F2 窄屏 band 左右仍贴边",
                  f["left"] <= 0.5 and f["right"] >= f["bodyW"] - 0.5, str(f))
            check("F3 窄屏无横向滚动条", not f["hasHScroll"], str(f))
            check("F4 窄屏标题栏高度正常（8 < h < 220，实测 %.1f）" % f["tbHeight"],
                  8 < f["tbHeight"] < 220, str(f))

            browser.close()
    finally:
        httpd.shutdown()

    print("\n" + "=" * 62)
    print("通过 %d 项 / 失败 %d 项" % (len(PASS), len(FAIL)))
    if FAIL:
        print("\n失败明细：")
        for n, d in FAIL:
            print("  ✗ %s   %s" % (n, d))
        sys.exit(1)
    print("✅ 全部通过")


if __name__ == "__main__":
    main()
