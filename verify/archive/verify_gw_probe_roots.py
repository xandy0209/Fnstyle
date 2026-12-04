#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify_gw_probe_roots.py —— 网关「运行时路径根探测」回归（v1.2.0 新增）

背景
----
v1.2.0 之前，gw_proxy.py 靠**硬编码**的 _ASSET_ROOTS 白名单决定哪些
绝对路径要加网关前缀。白名单是按已知框架（Vite/Next/Nuxt/SvelteKit）写的。

⇒ 产品化后的问题：**客户装的是任意版本的任意 Docker 应用**，
   路径约定可能不同（例如 /staticfiles/、/dist/）⇒ 漏覆盖 ⇒ 404 ⇒ 白屏。

⇒ v1.2.0 引入**运行时探测**：首次拿到上游 HTML 时扫描真实用到的路径根，
   补充进白名单。

本脚本锁住以下行为：
  ① 探测能发现内置白名单之外的路径根
  ② 探测到的**资产根**可加 ?v=（缓存作废）
  ③ 探测到的**路由根**绝不能加 ?v=（会污染后端 query ⇒ 签名失败）
  ④ 内置白名单**只增不减**（已知框架零回归）
  ⑤ 接口路径永远不被当成静态资产
  ⑥ 探测幂等（重复探测不产生重复项）
  ⑦ 探测失败不抛异常（降级为内置白名单）

⚠️ 反向验证：断言「旧实现（只有内置白名单）」必须判失败 ——
   保证这个回归真的在测新逻辑，不是恒绿。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
UI = os.path.join(os.path.dirname(HERE), "app", "ui")
sys.path.insert(0, UI)

FAIL = []
PASSED = 0


def ck(cond, label):
    global PASSED
    if cond:
        PASSED += 1
        print("  ✅ %s" % label)
    else:
        FAIL.append(label)
        print("  ❌ %s" % label)


def section(t):
    print("\n【%s】" % t)


try:
    import gw_proxy as g
except Exception as e:
    print("无法导入 gw_proxy: %r" % (e,))
    sys.exit(1)

P = g.ProxyHandler

# ⚠️ 每个用例前重置运行时探测结果（类级状态，跨用例会串）
def reset_probe():
    P._runtime_asset_roots = ()
    P._runtime_route_roots = ()


# --------------------------------------------------------------------
section("① 探测能发现内置白名单之外的路径根")

reset_probe()
html = """<!doctype html><html><head>
<link rel="stylesheet" href="/staticfiles/theme.css">
<script src="/dist/main.js"></script>
</head><body></body></html>"""
added = P._apply_probed_roots(html)
ck(added >= 2, "探测到 2 个新根（added=%s）" % added)
ck("/staticfiles/" in P._runtime_asset_roots,
   "/staticfiles/ 被识别为资产根")
ck("/dist/" in P._runtime_asset_roots,
   "/dist/ 被识别为资产根")

# --------------------------------------------------------------------
section("② 探测到的资产根可加 ?v=（缓存作废）")

ck(P._is_versionable(P, "/staticfiles/theme.css") is True,
   "/staticfiles/theme.css 可加版本号")
ck(P._is_versionable(P, "/dist/main.js") is True,
   "/dist/main.js 可加版本号")

# --------------------------------------------------------------------
section("③ 探测到的路由根绝不能加 ?v=（污染 query 会致签名失败）")

reset_probe()
html2 = """<!doctype html><html><head>
<script>var c={"cfg":"/customconf/app.json","ref":"/api/fs/list"};</script>
</head><body></body></html>"""
P._apply_probed_roots(html2)
ck("/api/" not in P._runtime_asset_roots,
   "/api/ 不在资产根里")
ck(P._is_versionable(P, "/api/fs/list") is False,
   "/api/fs/list 不可加版本号（接口路径）")
if "/customconf/" in P._runtime_route_roots:
    ck(P._is_versionable(P, "/customconf/app.json") is False,
       "/customconf/app.json 判为路由根 ⇒ 不加版本号")
else:
    # 未识别为独立路由根也必须**不加**版本号（不能误伤接口）
    ck(P._is_versionable(P, "/customconf/app.json") is False,
       "/customconf/app.json 不会加版本号（保守）")

# --------------------------------------------------------------------
section("④ 内置白名单只增不减（已知框架零回归）")

reset_probe()
before_roots = P._all_prefix_roots()
ck("/assets/" in before_roots, "内置 /assets/ 仍在")
ck("/_next/" in before_roots, "内置 /_next/ 仍在")
ck("/api/" in before_roots, "内置 /api/ 仍在")

P._apply_probed_roots("""<html><head><script src="/assets/a.js"></script></head></html>""")
after_roots = P._all_prefix_roots()
for r in ("/assets/", "/_next/", "/static/", "/api/", "/_nuxt/", "/icons/"):
    ck(r in after_roots, "探测后内置根 %s 仍在" % r)

# --------------------------------------------------------------------
section("⑤ 接口路径永远不被当成静态资产")

reset_probe()
P._apply_probed_roots("""<html><head>
<script>fetch("/api/v1/items");fetch("/graphql");</script>
</head></html>""")
ck(P._is_versionable(P, "/api/v1/items") is False,
   "/api/v1/items 不可加版本号")
ck(P._is_versionable(P, "/graphql") is False,
   "/graphql 不可加版本号")

# --------------------------------------------------------------------
section("⑥ 探测幂等（重复探测不产生重复项）")

reset_probe()
h = """<html><head><script src="/staticfiles/a.js"></script></head></html>"""
P._apply_probed_roots(h)
n1 = len(P._runtime_asset_roots)
P._apply_probed_roots(h)
n2 = len(P._runtime_asset_roots)
ck(n1 == n2, "重复探测后根数量不变（%s → %s）" % (n1, n2))
ck(len(set(P._runtime_asset_roots)) == len(P._runtime_asset_roots),
   "无重复项")

# --------------------------------------------------------------------
section("⑦ 探测失败不抛异常（降级为内置白名单）")

reset_probe()
try:
    P._probe_roots_from_html(None)
    ck(True, "输入 None 不抛异常")
except Exception as e:
    ck(False, "输入 None 抛异常: %r" % (e,))
try:
    P._probe_roots_from_html("")
    ck(True, "输入空串不抛异常")
except Exception as e:
    ck(False, "输入空串抛异常: %r" % (e,))
try:
    P._apply_probed_roots("x" * 100000)
    ck(True, "超长输入不抛异常")
except Exception as e:
    ck(False, "超长输入抛异常: %r" % (e,))

# --------------------------------------------------------------------
section("⑧ 反向验证：旧实现（仅内置白名单）必须判失败")

reset_probe()
# 模拟「没有运行时探测」的旧行为：只看内置 _VERSIONABLE_ROOTS
old_versionable = P._VERSIONABLE_ROOTS
old_result = any("/staticfiles/theme.css".startswith(r) for r in old_versionable)
ck(old_result is False,
   "旧实现（仅内置白名单）对 /staticfiles/ 判为不可加版本号 ⇒ 证明新逻辑确实生效")

# 同时验证：若白名单不含 /staticfiles/，该路径就**不会被加前缀**（=漏覆盖）
old_prefix_roots = P._ASSET_ROOTS
old_needs = any("/staticfiles/theme.css".startswith(r) for r in old_prefix_roots)
ck(old_needs is False,
   "旧实现（仅内置白名单）对 /staticfiles/ 不加前缀 ⇒ 即 404 根因")

# 🔴 新实现必须能加前缀 —— 且必须**先探测**（这正是 _rewrite_html 的顺序：
#    探测 → 改写，同一次请求内生效）。
P._apply_probed_roots("""<html><head><script src="/staticfiles/a.js"></script></head></html>""")
new_needs = any("/staticfiles/theme.css".startswith(r)
                for r in P._all_prefix_roots())
ck(new_needs is True,
   "新实现（探测后）对 /staticfiles/ 能加前缀 ⇒ 修复生效")
ck(P._is_versionable(P, "/staticfiles/a.js") is True,
   "新实现（探测后）对 /staticfiles/ 能加版本号 ⇒ 缓存作废生效")

# --------------------------------------------------------------------
section("⑧.2 ★ 同一次改写内探测即生效（不用等第二次请求）")


def _make(prefix="/app/test"):
    """构造一个只用于调改写方法的 handler 替身。

    ⚠️ socketserver.BaseRequestHandler.__init__ 需要 request/client_address/server，
       不能直接实例化 ⇒ 用 object.__new__ 绕过（只调改写方法，不碰网络）。
    ⚠️ asset_version 是**类属性**（_with_version 是 classmethod，读 cls.asset_version），
       ⇒ 必须设类属性，设实例属性不生效。
    """
    inst = object.__new__(_Fake)
    inst.prefix = prefix
    P.asset_version = "deadbeef1234"
    return inst


class _Fake(P):
    """最小可用的 handler 替身（只需要 prefix 与改写相关方法）。"""

    def __init__(self, prefix="/app/test"):
        self.prefix = prefix
        self.asset_version = "deadbeef1234"


reset_probe()
# 模拟 _rewrite_html 的真实顺序：先探测，再改写
src = """<!doctype html><html><head>
<link rel="stylesheet" href="/staticfiles/theme.css">
</head><body></body></html>"""
P._apply_probed_roots(src)
# 用真实的改写入口验证（_prefix_asset_paths 用 self ⇒ 必须走实例）
inst = _make("/app/test")
out = inst._prefix_asset_paths(src)
ck("/app/test/staticfiles/theme.css" in out,
   "同一次改写内 /staticfiles/ 已带前缀（无需第二次请求）")
ck("?v=" in out,
   "同一次改写内已带版本号（缓存作废）")

# 反向：清掉探测后再改写 ⇒ 必须**不加**前缀（证明确实是探测起的作用）
reset_probe()
inst2 = _make("/app/test")
out2 = inst2._prefix_asset_paths(src)
ck("/app/test/staticfiles/theme.css" not in out2,
   "无探测时 /staticfiles/ 不加前缀 ⇒ 反向验证探测是唯一变量")

# --------------------------------------------------------------------
section("⑨ 探测不应把协议/锚点路径当成站内根")

reset_probe()
P._apply_probed_roots("""<html><head>
<script src="https://cdn.example.com/x.js"></script>
<a href="//evil.com/y">x</a>
</head></html>""")
ck("/https://" not in P._runtime_asset_roots and
   not any(r.startswith("/https") for r in P._runtime_asset_roots),
   "绝对外链未被当成站内根")

# --------------------------------------------------------------------
print("\n" + "=" * 66)
if FAIL:
    print("❌ 失败 %d 项：" % len(FAIL))
    for f in FAIL:
        print("   - %s" % f)
    print("通过 %d / 失败 %d" % (PASSED, len(FAIL)))
    sys.exit(1)
print("✅ 全部通过（%d 项）" % PASSED)
