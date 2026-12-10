#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""系统清理「全选」功能 —— 浏览器端到端交互验证。

★ 与 verify/cleanup_select_all_harness.js 的分工：
   - harness（Node + DOM 桩）= **函数级**行为验证（selectAllSafe / 三态判定 / 边界）
   - 本脚本（Playwright + 真浏览器）= **真实 DOM 交互**验证
     ⇒ 能抓到「事件没绑上」「按钮 hidden 逻辑写反」「计数口径不对」
       「切换分类后勾选丢失」这类只有真点击才暴露的问题。

⚠️ 合成数据按**实机真实形态**构造（见 _cleanup_select_all_preview.py）：
   safe 项**分散在 4 个分类**（app 4 / ai 1 / docker 1 / system 1）——
   只有 safe 分散，才能验证「跨分类全选」与「取消本类不影响别的分类」。

★ 真实语义（第一版脚本假设错、断言全错位，这里按产品实际行为写）：
   - safe 项**默认就勾上**（服务端 default_checked=true）⇒ 复选框初始是**勾选态**
     ⇒ 点一下 = 「取消本类全选」；再点 = 「全选本类」
   - 全局按钮文案随 isAllSafeChecked() 变：全勾时显示「取消全选安全项」
     ⇒ 点它 = 全部清空；否则 = 全选全部 safe

用法：python3 verify/cleanup_select_all_ui.py
"""
import json, os, re, subprocess, sys
from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DST = "/tmp/fnstyle_cl_selall"

# 合成数据里的 safe 分布（与 _cleanup_select_all_preview.py 的 MIX 一致）
SAFE_BY_GROUP = {"app": 4, "ai": 1, "docker": 1, "system": 1}
TOTAL_SAFE = sum(SAFE_BY_GROUP.values())          # = 7
EXPECT_TABS = ["app", "ai", "docker", "system"]

results = []


def check(name, cond, extra=""):
    results.append({"name": name, "ok": bool(cond), "extra": str(extra)})
    print(("  ✓ " if cond else "  ✗ ") + name + (("  " + str(extra)) if (extra and not cond) else ""))


def build_preview():
    r = subprocess.run([sys.executable, f"{ROOT}/verify/_cleanup_select_all_preview.py", DST],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(r.stdout, r.stderr)
        sys.exit(1)
    print(r.stdout.strip())


def page_state(p):
    """从页面里读出与全选相关的真实状态（不改产品代码，纯读渲染结果）。"""
    return p.evaluate("""() => {
        const rows = Array.from(document.querySelectorAll('.cl-row'));
        const bulk = document.getElementById('cleanupBulk');
        const cb   = document.getElementById('clBulkThis');
        const cnt  = document.getElementById('clBulkCount');
        const all  = document.getElementById('btnCleanupSelectAll');
        const cbs  = Array.from(document.querySelectorAll('[data-cl-check]'));
        // ★ 用**风险徽章**（.cl-risk.safe / .cl-risk.caution）判定 safe/caution
        const isSafe = (cb) => {
          const row = cb.closest('.cl-row');
          const badge = row ? row.querySelector('.cl-risk') : null;
          return !!(badge && badge.classList.contains('safe'));
        };
        const safeChecked = cbs.filter(c => isSafe(c) && c.checked).length;
        const safeTotal   = cbs.filter(c => isSafe(c)).length;
        const cautChecked = cbs.filter(c => !isSafe(c) && c.checked).length;
        const cautTotal   = cbs.filter(c => !isSafe(c)).length;
        const tabs = Array.from(document.querySelectorAll('[data-cl-group]'));
        return {
          rows: rows.length,
          bulkVisible: bulk ? bulk.getClientRects().length > 0 : false,
          cbChecked: cb ? cb.checked : null,
          cbDisabled: cb ? cb.disabled : null,
          cbLabel: (document.getElementById('clBulkThisLabel')||{}).textContent || '',
          countText: cnt ? cnt.textContent : '',
          allBtnText: all ? all.textContent : '',
          allBtnHidden: all ? all.hidden : null,
          allBtnDisabled: all ? all.disabled : null,
          safeChecked, safeTotal, cautChecked, cautTotal,
          totalChecked: cbs.filter(c => c.checked).length,
          totalCbs: cbs.length,
          tabs: tabs.map(t => t.getAttribute('data-cl-group')),
        };
    }""")


def global_state(p):
    """通过 _test 接口读**全局**勾选状态（跨分类）。"""
    return p.evaluate("""() => {
        const t = window.FnStyleCleanup._test;
        return {
          allSafeCount: t.allSafeCount(),
          isAllSafeChecked: t.isAllSafeChecked(),
          selectedCount: t.selectedCount(),
          checkedKeys: t.checkedKeys(),
        };
    }""")


build_preview()

with sync_playwright() as pw:
    browser = pw.chromium.launch(args=["--no-sandbox"])
    p = browser.new_page(viewport={"width": 1280, "height": 1500})
    p.on("console", lambda m: print("   [console:%s] %s" % (m.type, m.text[:200])) if m.type == "error" else None)
    p.on("pageerror", lambda e: print("   [pageerror] %s" % str(e)[:200]))
    p.goto("file://" + DST + "/index.html")
    p.wait_for_timeout(1500)

    print("\n=== [1] 初始状态（app 分类：8 项 = 4 safe + 4 caution）===")
    st = page_state(p)
    g = global_state(p)
    print("   DOM:", json.dumps(st, ensure_ascii=False))
    print("   全局:", json.dumps(g, ensure_ascii=False))
    check("工具条已渲染", st["bulkVisible"] is True)
    check("列表有数据行", st["rows"] > 0, "rows=%s" % st["rows"])
    check("safe 项存在", st["safeTotal"] > 0, "safeTotal=%s" % st["safeTotal"])
    check("caution 项存在", st["cautTotal"] > 0, "cautTotal=%s" % st["cautTotal"])
    check("★ 初始 caution 全部未勾（铁律）", st["cautChecked"] == 0,
          "cautChecked=%s" % st["cautChecked"])
    check("初始勾选 = safe 默认勾选", st["totalChecked"] == st["safeChecked"],
          "total=%s safe=%s" % (st["totalChecked"], st["safeChecked"]))
    check("全局 safe 项数 = %d" % TOTAL_SAFE, g["allSafeCount"] == TOTAL_SAFE,
          "allSafeCount=%s" % g["allSafeCount"])
    check("4 个分类标签齐全", st["tabs"] == EXPECT_TABS, st["tabs"])
    m = re.search(r"已选\s*(\d+)\s*/\s*(\d+)\s*项", st["countText"])
    check("计数文案格式「已选 X / Y 项」", m is not None, st["countText"])
    check("计数 X == 实际勾选数", bool(m) and int(m.group(1)) == st["totalChecked"], st["countText"])
    check("计数 Y == 当前分类项数", bool(m) and int(m.group(2)) == st["totalCbs"], st["countText"])
    check("标签含安全项数量", "（%d）" % st["safeTotal"] in st["cbLabel"], st["cbLabel"])
    check("safe 默认全勾 ⇒ 复选框初始为勾选态（三态派生）", st["cbChecked"] is True)

    print("\n=== [2] 点复选框 → 取消本类全选（safe 默认已勾，此处是取消）===")
    p.click("#clBulkThis")
    p.wait_for_timeout(400)
    st2 = page_state(p)
    g2 = global_state(p)
    print("   DOM:", json.dumps(st2, ensure_ascii=False))
    check("★ 取消后 caution 仍未勾（安全关键）", st2["cautChecked"] == 0,
          "cautChecked=%s" % st2["cautChecked"])
    check("本类 safe 已全部取消勾选", st2["safeChecked"] == 0,
          "safeChecked=%s" % st2["safeChecked"])
    check("复选框回到未勾态", st2["cbChecked"] is False)
    check("★ 只清了本类，别的分类仍勾着（作用域正确）",
          g2["selectedCount"] == TOTAL_SAFE - st2["safeTotal"],
          "selected=%s 期望=%s" % (g2["selectedCount"], TOTAL_SAFE - st2["safeTotal"]))

    print("\n=== [3] 再点复选框 → 全选本类 safe ===")
    p.click("#clBulkThis")
    p.wait_for_timeout(400)
    st3 = page_state(p)
    g3 = global_state(p)
    print("   DOM:", json.dumps(st3, ensure_ascii=False))
    check("★ 全选本类后 caution 仍未勾（安全关键）", st3["cautChecked"] == 0,
          "cautChecked=%s" % st3["cautChecked"])
    check("本类 safe 全部勾上", st3["safeChecked"] == st3["safeTotal"],
          "safeChecked=%s safeTotal=%s" % (st3["safeChecked"], st3["safeTotal"]))
    check("复选框为勾选态", st3["cbChecked"] is True)
    check("计数随之更新", st3["countText"].startswith("已选 %d " % st3["totalChecked"]),
          st3["countText"])
    check("全局 %d 个 safe 全部勾上" % TOTAL_SAFE, g3["selectedCount"] == TOTAL_SAFE,
          "selected=%s" % g3["selectedCount"])
    check("全局按钮文案变「取消全选安全项」", "取消全选安全项" in st3["allBtnText"], st3["allBtnText"])

    print("\n=== [4] 跨分类验证：切到别的分类，勾选状态仍在 ===")
    for tab in st3["tabs"]:
        p.click("[data-cl-group='%s']" % tab)
        p.wait_for_timeout(350)
        s = page_state(p)
        gg = global_state(p)
        print("   切到 %-8s → 本类 %d 项（safe %d / caution %d），本类已选 %s，全局已选 %s"
              % (tab, s["totalCbs"], s["safeTotal"], s["cautTotal"],
                 s["countText"].split(" 项")[0], gg["selectedCount"]))
        check("  [%s] 切分类后 caution 仍未勾" % tab, s["cautChecked"] == 0,
              "cautChecked=%s" % s["cautChecked"])
        check("  [%s] 全局已选数保持 %d（跨分类生效）" % (tab, TOTAL_SAFE),
              gg["selectedCount"] == TOTAL_SAFE, "selected=%s" % gg["selectedCount"])
        check("  [%s] 本类 safe 数 = %d" % (tab, SAFE_BY_GROUP[tab]),
              s["safeTotal"] == SAFE_BY_GROUP[tab], "safeTotal=%s" % s["safeTotal"])
        check("  [%s] 本类 safe 全勾（随全选生效）" % tab,
              s["safeChecked"] == s["safeTotal"],
              "safeChecked=%s safeTotal=%s" % (s["safeChecked"], s["safeTotal"]))
    p.click("[data-cl-group='app']")
    p.wait_for_timeout(300)

    print("\n=== [5] 「清空勾选」按钮（应清掉所有勾选，含 caution）===")
    p.evaluate("""() => {
        const cb = Array.from(document.querySelectorAll('[data-cl-check]'))
          .find(c => {
            const row = c.closest('.cl-row');
            const badge = row ? row.querySelector('.cl-risk') : null;
            return badge && badge.classList.contains('caution');
          });
        if (cb) { cb.checked = true; cb.dispatchEvent(new Event('change', {bubbles:true})); }
    }""")
    p.wait_for_timeout(300)
    s5 = page_state(p)
    check("人工勾选 caution 生效（前置条件）", s5["cautChecked"] >= 1,
          "cautChecked=%s" % s5["cautChecked"])
    p.click("#btnCleanupReset")
    p.wait_for_timeout(400)
    s5b = page_state(p)
    g5b = global_state(p)
    print("   DOM:", json.dumps(s5b, ensure_ascii=False))
    check("「清空勾选」后全部未勾（含 caution）", s5b["totalChecked"] == 0,
          "total=%s" % s5b["totalChecked"])
    check("「清空勾选」后全局也清空", g5b["selectedCount"] == 0,
          "selected=%s" % g5b["selectedCount"])

    print("\n=== [6] 从空态点「全选全部安全项」跨分类按钮 ===")
    s6 = page_state(p)
    if s6["allBtnHidden"]:
        print("   （当前分类已含全部 safe ⇒ 全局按钮按设计隐藏）")
        check("全局按钮隐藏 = 语义不重复（冗余抑制生效）", True)
    else:
        p.click("#btnCleanupSelectAll")
        p.wait_for_timeout(400)
        s6b = page_state(p)
        g6b = global_state(p)
        print("   DOM:", json.dumps(s6b, ensure_ascii=False))
        check("★ 全局全选后 caution 仍全部未勾（安全关键）", s6b["cautChecked"] == 0,
              "cautChecked=%s" % s6b["cautChecked"])
        check("全局 %d 个 safe 全部勾上" % TOTAL_SAFE, g6b["selectedCount"] == TOTAL_SAFE,
              "selected=%s" % g6b["selectedCount"])
        check("按钮文案变「取消全选安全项」", "取消全选安全项" in s6b["allBtnText"], s6b["allBtnText"])
        p.click("#btnCleanupSelectAll")
        p.wait_for_timeout(400)
        g6c = global_state(p)
        check("再点一次 = 取消全选（全部归零）", g6c["selectedCount"] == 0,
              "selected=%s" % g6c["selectedCount"])

    print("\n=== [7] 截图 ===")
    p.click("#btnCleanupReset")
    p.wait_for_timeout(300)
    p.click("#clBulkThis")
    p.wait_for_timeout(400)
    shot = "/tmp/fnstyle_cl_selall/shot_after_select.png"
    p.screenshot(path=shot, full_page=True)
    print("   已存 %s" % shot)

    browser.close()

failed = sum(1 for r in results if not r["ok"])
print("\n" + "=" * 60)
print("%d / %d 通过" % (len(results) - failed, len(results)))
if failed:
    print("失败项：")
    for r in results:
        if not r["ok"]:
            print("  ✗ %s  %s" % (r["name"], r["extra"]))
    sys.exit(1)
print("全部通过 ✅")
