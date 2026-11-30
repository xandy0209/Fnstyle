#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
探针：内容区顶部空白（标签栏与内容区之间那一段）（v1.1.107）

【老板要求】
  「如图标签栏顶部的红框部分的高度还可以调小啊」
  ⇒ 指的是**标题栏分隔线下方、标签栏所在行上方**的那段空白。

【根因（实测）】
  band（标题栏横带）底边 与 内容区之间**本来就零间距**：
    band.bottom == 内容区 .wrap.top == 69.34px
  ⇒ 那段空白**全部来自内容区 .wrap 的 padding-top: 1.6rem（25.6px）**。
  ⇒ 修法：给**内容区**的 .wrap 单独设 padding-top: 12px，
     不动全局 .wrap 简写（标题栏内的 .wrap.topbar 有自己的覆盖规则）。

【为什么单独写探针，而不是在 probe_compact_header 里加一条？】
  probe_compact_header 的 C2 断言是「内容区至少上移 30px」——
  那是 v1.1.106 的粗粒度目标（压掉 40px）。
  本次改动是**精确取值**（25.6 → 12.00px），
  必须有独立断言把「12px」这个值锁死，否则以后任何人改 CSS 都不会被探针发现。

【本探针断言的全是「真实几何 / 计算样式」，不是源码字符串】
  A. 内容区 .wrap 的 padding-top 精确等于 12px
  B. band 底边与内容区之间**没有额外 margin/gap**（证明空白全部来自 padding）
  C. 实际空白像素 = 12px（用 band.bottom 与首张卡片/首元素 top 的差值反推）
  D. 窄屏（640px）同样为 12px
  E. 无横向滚动条、无 JS 错误
  F. 回归：内容区起始位置不得比 v1.1.107 基线更靠上（防止过度压缩）
"""
import os
import sys
import threading
import http.server
import socketserver

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(ROOT, "app", "ui")

PASS = []
FAIL = []

# v1.1.107 目标值：老板在三方案对比图中选定 C = 12px
TARGET_PAD_TOP = 12.0
TOL = 0.5

# 压缩前基线（v1.1.106 实测）
BASE_PAD_TOP = 25.6

# 内容区起始位置基线（v1.1.107 实测：146.42 → 132.83）
BASE_PANEL_TOP = 132.83
# ★ 用**相对量**判据，而不是绝对值：
#   panelTop 会随标题栏自身高度变化（窄屏 band 更高 ⇒ 108.28 vs 69.34），
#   所以绝对区间不能共用。真正稳定的量是「panelTop − band.bottom」——
#   实测宽屏 132.83−69.34 = 63.49、窄屏 171.77−108.28 = 63.49（完全一致）。
#   ⇒ 允许区间 [55, 75]，防止有人过度压缩或退回旧值。
BASE_OFFSET = 63.49
MIN_OFFSET = 55.0
MAX_OFFSET = 75.0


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
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return port, httpd


def measure(page):
    """统一的几何测量（宽屏/窄屏共用）。"""
    return page.evaluate(
        """() => {
            const q = s => document.querySelector(s);
            const cs = e => e ? getComputedStyle(e) : null;
            const rt = e => e ? e.getBoundingClientRect() : null;

            const band = q('.topbar-band');
            const topbarWrap = q('.wrap.topbar');
            // 内容区 .wrap：排除 .topbar 那个
            const wraps = [...document.querySelectorAll('.wrap')]
                .filter(e => !e.classList.contains('topbar'));
            const wrap = wraps[0] || null;
            const panel = q('.panel.active');
            const card = q('.panel.active .card');
            const tabs = q('.tabs');

            const bw = band ? rt(band) : null;
            const ww = wrap ? rt(wrap) : null;
            const pw = panel ? rt(panel) : null;
            const cw = card ? rt(card) : null;

            const wcs = cs(wrap);
            const bandCs = cs(band);

            // 内容区 wrap 内部的第一个可见子元素（用来算「真实空白」）
            let firstKid = null;
            if (wrap) {
                for (const k of wrap.children) {
                    const r = rt(k);
                    if (r && r.height > 0) { firstKid = k; break; }
                }
            }

            return {
                wrapExists: !!wrap,
                wrapCount: wraps.length,
                padTop: wcs ? wcs.paddingTop : null,
                padLeft: wcs ? wcs.paddingLeft : null,
                marginTop: wcs ? wcs.marginTop : null,
                wrapTop: ww ? +ww.top.toFixed(2) : null,
                wrapBottom: ww ? +ww.bottom.toFixed(2) : null,
                bandBottom: bw ? +bw.bottom.toFixed(2) : null,
                bandMarginBottom: bandCs ? bandCs.marginBottom : null,
                bandPaddingBottom: bandCs ? bandCs.paddingBottom : null,
                // 「空白」= 第一个子元素 top - wrap top（含 padding，不含 margin 塌陷）
                realGap: (firstKid && ww) ? +(rt(firstKid).top - ww.top).toFixed(2) : null,
                firstKidTag: firstKid ? firstKid.tagName + '.' + firstKid.className : null,
                firstKidMarginTop: firstKid ? cs(firstKid).marginTop : null,
                panelTop: pw ? +pw.top.toFixed(2) : null,
                cardTop: cw ? +cw.top.toFixed(2) : null,
                tabsTop: tabs ? +rt(tabs).top.toFixed(2) : null,
                tabsBottom: tabs ? +rt(tabs).bottom.toFixed(2) : null,
                topbarWrapPadTop: topbarWrap ? cs(topbarWrap).paddingTop : null,
                topbarWrapExists: !!topbarWrap,
                hasHScroll: document.documentElement.scrollWidth > document.documentElement.clientWidth + 1,
                bodyClientW: document.body.clientWidth,
                docClientW: document.documentElement.clientWidth,
            };
        }"""
    )


def run(page, label, width):
    m = measure(page)
    print("\n=== %s（viewport %dpx）===" % (label, width))

    # ---------------- A. padding-top 精确值 ----------------
    print("--- A. 内容区 padding-top 精确取值 ---")
    check("[A] %s 存在且唯一的非 topbar .wrap（找到 %d 个）" % (label, m["wrapCount"]),
          m["wrapExists"] and m["wrapCount"] == 1, str(m))
    pt = float(m["padTop"].replace("px", "")) if m["padTop"] else None
    check("[A] %s 内容区 padding-top == %.1fpx（实测 %s，压缩前 %.1f）"
          % (label, TARGET_PAD_TOP, m["padTop"], BASE_PAD_TOP),
          pt is not None and abs(pt - TARGET_PAD_TOP) <= TOL, str(m))
    check("[A] %s 相对压缩前至少省 %.1fpx" % (label, BASE_PAD_TOP - TARGET_PAD_TOP),
          pt is not None and (BASE_PAD_TOP - pt) >= 13.0, str(m))

    # ---------------- B. band 与内容区之间无额外间距 ----------------
    print("--- B. band 与内容区之间零额外间距（证明空白全部来自 padding）---")
    check("[B] %s band 底边 == 内容区 wrap 顶边（实测 %s / %s）"
          % (label, m["bandBottom"], m["wrapTop"]),
          m["bandBottom"] is not None and m["wrapTop"] is not None
          and abs(m["bandBottom"] - m["wrapTop"]) <= 1.0, str(m))
    check("[B] %s 内容区 wrap margin-top == 0（实测 %s）" % (label, m["marginTop"]),
          m["marginTop"] in ("0px", "0"), str(m))

    # ---------------- C. 真实空白像素 ----------------
    print("--- C. 真实空白像素 ---")
    rg = m["realGap"]
    check("[C] %s 空白（首个子元素 top − wrap top）≈ %.1fpx（实测 %s）"
          % (label, TARGET_PAD_TOP, rg),
          rg is not None and abs(rg - TARGET_PAD_TOP) <= 2.0, str(m))
    check("[C] %s 首个子元素无额外 margin-top（实测 %s）" % (label, m["firstKidMarginTop"]),
          m["firstKidMarginTop"] in ("0px", "0"), str(m))

    # ---------------- F. 回归区间 ----------------
    print("--- F. 内容区起始位置回归区间（相对 band 底边）---")
    off = (m["panelTop"] - m["bandBottom"]) if (m["panelTop"] is not None
                                           and m["bandBottom"] is not None) else None
    check("[F] %s panelTop−band.bottom 在 [%.0f, %.0f] 区间（实测 %s，基线 %.2f）"
          % (label, MIN_OFFSET, MAX_OFFSET,
             ("%.2f" % off) if off is not None else None, BASE_OFFSET),
          off is not None and MIN_OFFSET <= off <= MAX_OFFSET, str(m))

    # ---------------- E. 无横向滚动 ----------------
    print("--- E. 无横向滚动 ---")
    check("[E] %s 无横向滚动条（body %s / doc %s）"
          % (label, m["bodyClientW"], m["docClientW"]),
          not m["hasHScroll"], str(m))

    return m


def main():
    from playwright.sync_api import sync_playwright

    port, httpd = serve()
    url = "http://127.0.0.1:%d/index.html" % port
    print("harness: %s\n" % url)

    errs = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page(viewport={"width": 1600, "height": 1000})
            page.on("pageerror", lambda e: errs.append(str(e)))
            page.goto(url, wait_until="load")
            page.wait_for_timeout(900)
            # ⚠️ 记忆铁律：本地无后端 ⇒ 页面弹错误 toast（fixed 浮层）
            #   会盖住分隔线 ⇒ 量几何前先屏蔽浮层（否则量到的是遮挡物）
            page.evaluate(
                """() => {
                    const st = document.createElement('style');
                    st.id = '__probe_hide_toast';
                    st.textContent = '.toast{display:none !important;}';
                    document.head.appendChild(st);
                }"""
            )
            page.wait_for_timeout(200)

            m_wide = run(page, "宽屏", 1600)

            # 窄屏
            page.set_viewport_size({"width": 560, "height": 1000})
            page.wait_for_timeout(600)
            m_narrow = run(page, "窄屏", 560)

            # 标题栏的 .wrap.topbar 必须**不受**本次改动影响
            # ⚠️ 实测：.wrap.topbar 的 padding-top 并不是媒体查询里那个 11px，
            #   而是 `.topbar` 规则自身的 `padding: 13px 1.4rem 10px`（第 248 行，
            #   在 .wrap 之后 ⇒ 胜出）；窄屏媒体查询里才被覆盖成 11px。
            #   ★ 所以判据是「等于该视口下 .topbar 的既有值」，
            #     而不是写死某个字面值（窄屏/宽屏本就不同）。
            print("\n=== G. 标题栏 .wrap.topbar 未被波及 ===")
            check("[G] 标题栏 .wrap.topbar 存在（实测 %s）" % m_wide["topbarWrapExists"],
                  m_wide["topbarWrapExists"], str(m_wide))
            check("[G] 宽屏 .wrap.topbar padding-top == 13px（.topbar 自身规则值，实测 %s）"
                  % m_wide["topbarWrapPadTop"],
                  m_wide["topbarWrapPadTop"] == "13px", str(m_wide))
            check("[G] 窄屏 .wrap.topbar padding-top == 11px（窄屏媒体查询值，实测 %s）"
                  % m_narrow["topbarWrapPadTop"],
                  m_narrow["topbarWrapPadTop"] == "11px", str(m_narrow))
            check("[G] 宽屏 .wrap.topbar padding-top ≠ 内容区 12px（未被 :not(.topbar) 误伤）",
                  m_wide["topbarWrapPadTop"] != "12px", str(m_wide))
            check("[G] 窄屏 .wrap.topbar padding-top ≠ 内容区 12px（未被 :not(.topbar) 误伤）",
                  m_narrow["topbarWrapPadTop"] != "12px", str(m_narrow))

            # 无 JS 错误
            print("\n=== H. 无 JS 错误 ===")
            check("[H] 页面无 JS 错误", not errs, errs[:3])

            browser.close()
    finally:
        try:
            httpd.shutdown()
        except Exception:
            pass

    print("\n" + "=" * 60)
    print("通过 %d 项 / 失败 %d 项" % (len(PASS), len(FAIL)))
    if FAIL:
        print("\n失败项:")
        for n, d in FAIL:
            print("  - %s  <<< %s" % (n, d))
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
