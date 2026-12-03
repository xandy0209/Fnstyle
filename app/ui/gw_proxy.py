#!/usr/bin/env python3
"""fnOS 桌面同源网关代理：unix socket → 本机 TCP 端口。

为什么需要它
------------
fnOS 桌面页面是 **HTTPS**（https://<host>:5443/）。浏览器规定 HTTPS 页面不能内嵌
明文 HTTP 的 iframe（混合内容）→ 直接把 `http://<nas>:8888/` 塞进 iframe 会被拦截，
只能退化成「新标签页打开」。

fnOS 自己提供了同源网关机制（FnDesk / QLink2Desktop / FnStyle 都在用）：
应用声明 `gatewaySocket` + `gatewayPrefix`，网关把 `/app/<name>/*` 整段转发到
应用自己的 unix socket → URL 始终是 `https://<host>:5443/app/<name>/`，
**与桌面同源同协议**，iframe 内嵌毫无障碍。

本脚本就是那个 unix socket 服务：接 HTTP 请求 → 转发到容器端口 → 回响应。

路径改写
--------
容器里的 SPA 用的是**绝对路径**（如 `/assets/index-xxx.js`、`/favicon.ico`），
而网关路径是 `/app/pansou/assets/xxx.js`。若原样转发，容器会 404。
→ 本代理把请求路径里的 `/app/<prefix>` 剥掉后再发给容器。

用法:
    python3 gw_proxy.py --sock <unix.sock> --target <http://127.0.0.1:PORT> \
                         --prefix /app/<name>

设计要点
--------
* **每个应用一个 socket**（网关按 app_service.gateway_socket 精确定位，
  且前缀剥离决定了不同应用无法共享同一 socket）。
* 纯标准库，NAS 上有 python3.11。
* 崩溃自愈：主线程守护，socket 文件残留时先 unlink。
"""
import argparse
import http.client
import os
import re
import signal
import socket
import socketserver
import sys
import threading
import time
import urllib.parse

# 需要透传的请求头（HOP_BY_HOP 之外的都带上）
# ⚠️ 故意**不**透传 accept-encoding：后端若返回 gzip，我们会丢掉 content-encoding
#   响应头 → 浏览器把 gzip 当明文解析 → 乱码/白屏。
#   → 请求不带 accept-encoding，后端就返回明文，content-encoding 自然不存在。
PASS_HEADERS = (
    "accept", "accept-language", "user-agent",
    "cookie", "authorization", "referer", "origin", "x-requested-with",
    "content-type", "range", "if-modified-since", "if-none-match",
)
# 不透传的响应头（Connection/Transfer-Encoding 由我们自己重写）
SKIP_RESP_HEADERS = {
    "connection", "keep-alive", "transfer-encoding", "upgrade",
    "content-length", "content-encoding", "proxy-authenticate",
    "proxy-authorization", "te", "trailer",
}

# 🔴🔴🔴 iframe 阻断头 —— 必须剥掉，否则桌面内嵌直接空白。
#    浏览器规则：X-Frame-Options: DENY/SAMEORIGIN 与 CSP 的 frame-ancestors
#    会直接**拒绝**把响应嵌进 iframe（不是警告，是拒绝）。
#    实测 trackferry(18561) 回：X-Frame-Options: DENY +
#      Content-Security-Policy: default-src 'self'; ...; frame-ancestors 'none';
#    → 不剥这两个头，桌面图标点开就是白屏。
#    同源网关（https://host:5443/app/<name>/）本来就是同源 → 剥掉是安全的。
SKIP_RESP_HEADERS |= {"x-frame-options"}

# CSP 头需要**改写**而不是整条丢弃：
#   - 整条丢掉 → 页面自身的 CSP 保护失效（不是我们想要的）
#   - 保留      → frame-ancestors 'none' 会阻止 iframe
#   → 只把 frame-ancestors 子句去掉，其余原样保留。
_CSP_FRAME_ANCESTORS_RE = re.compile(
    r";?\s*frame-ancestors\s+[^;]*", re.IGNORECASE)


def _strip_frame_ancestors(csp: str) -> str:
    """从 CSP 头里摘掉 frame-ancestors 子句，其余 directives 原样保留。"""
    if not csp or "frame-ancestors" not in csp.lower():
        return csp
    out = _CSP_FRAME_ANCESTORS_RE.sub("", csp).strip()
    # 清掉可能残留的空 directive（连续分号）
    while ";;" in out:
        out = out.replace(";;", ";")
    return out.strip(";").strip()


# ---------------------------------------------------------------------------
# 🔴🔴🔴 Set-Cookie 的 Domain 属性必须剥掉（QLink2Desktop 范式）
# ---------------------------------------------------------------------------
# 现象：后端常回 `Set-Cookie: session=xxx; Domain=192.168.1.10; Path=/`
#   ⇒ 浏览器会**拒绝**把它存到当前域名（NAS 的真实域名）下
#   ⇒ 用户「登录成功，但一刷新就掉登录」。
#
# 为什么必须剥而不是改写：Domain 是**精确匹配**，写错一个字符浏览器直接丢弃
#   ⇒ 与其猜对，不如整个属性去掉 ⇒ 浏览器按「当前主机」存 ⇒ 一定能存下。
#
# ⚠️ 只剥 Domain，**不动**其它属性（Path / HttpOnly / Secure / SameSite）
#   ⇒ 那些是安全属性，动了会降级会话安全。
#
# 参考：QLink2Desktop internal/proxy/rewrite.go 的 modifyResponse 第 5 项。
_SET_COOKIE_DOMAIN_RE = re.compile(r";\s*Domain\s*=[^;]*", re.IGNORECASE)


def _strip_cookie_domain(set_cookie: str) -> str:
    """剥掉 Set-Cookie 里的 Domain 属性，其余原样保留。"""
    if not set_cookie or "domain" not in set_cookie.lower():
        return set_cookie
    return _SET_COOKIE_DOMAIN_RE.sub("", set_cookie).strip()


# ---------------------------------------------------------------------------
# 🔴🔴🔴 CORS 头补齐（QLink2Desktop 范式）
# ---------------------------------------------------------------------------
# 现象：应用页面在 fnOS 同源网关里，但页面内 AJAX 打的是**上游自己的 origin**
#   （例如 axios 硬编码了 http://127.0.0.1:5244 或用了相对路径之外的绝对地址）
#   ⇒ 浏览器按「跨源」处理 ⇒ 预检失败 / 响应被拦。
#
# 为什么网关补 CORS 是安全的：网关与页面**同源**（都在 https://host:5443 下），
#   补的这几个头只在「上游自己声明了跨源」时起作用，属于兜底而非放宽。
#
# ⚠️ Access-Control-Allow-Credentials: true 必须与 Allow-Origin **精确匹配**，
#   不能用 `*` ⇒ 这里回显请求的 Origin（没有 Origin 时用 `*`）。
CORS_ALLOW_HEADERS = ("Content-Type, Authorization, X-Requested-With, "
                      "Accept, Origin, Content-Length, X-CSRF-Token")


def _cors_headers(origin: str) -> list:
    """生成 CORS 响应头（origin 为空时用 `*`）。"""
    allow = origin.strip() or "*"
    out = [
        ("Access-Control-Allow-Origin", allow),
        ("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, "
                                         "HEAD, OPTIONS"),
        ("Access-Control-Allow-Headers", CORS_ALLOW_HEADERS),
        ("Access-Control-Expose-Headers", "Content-Length, Content-Type, "
                                          "Content-Disposition, X-Total-Count"),
    ]
    # 带凭据时 Allow-Origin 不能是 `*`
    if allow != "*":
        out.append(("Access-Control-Allow-Credentials", "true"))
    return out


class ProxyHandler(socketserver.StreamRequestHandler):
    """一个连接一个线程，读完请求 → 转发 → 回响应。"""

    # 由 serve() 注入
    target_host = "127.0.0.1"
    target_port = 0
    prefix = ""
    target_scheme = "http"
    timeout = 60
    debug = False
    # HTML 改写：给绝对路径资源加前缀（让它们落到网关前缀下）
    rewrite_html = True
    # 🔴 默认**不**注入 <base>：<base> 会改变 CSS 内相对 url() 的解析基准，
    #    导致 Next.js 的 ../media/x.woff2 解析成 /media/x.woff2 → 404。
    inject_base = False

    # 🔴🔴🔴🔴 资产版本号（**缓存作废的唯一可靠手段**，2026-12-01 实机定案）
    #
    # 实机证据（NAS nginx access.log，老板 IP 182.148.48.134）：
    #   · 老板 IP 请求带前缀资产 /app/*/assets/  = **0 条**
    #   · 老板 IP 请求根路径  /assets/            = 40 条（TrackFerry chunk 全 404）
    #   · 老板 IP 请求主 JS / 主 CSS              = **日志里一条都没有**
    # ⇒ 老板浏览器**完全没向我的网关回源**，全部用磁盘缓存里的旧文件。
    #
    # 为什么 no-cache 救不了：
    #   网关返回的 `Cache-Control: no-cache, must-revalidate` 只对**下一次
    #   真正回源**的响应生效。浏览器已经缓存的旧条目（当时是
    #   `public, max-age=31536000, immutable`）**不会因为新响应头而失效**，
    #   旧 HTML / 旧主 JS 继续被直接使用 ⇒ 改写永远送不到浏览器。
    #
    # 对策：让**资源 URL 本身**变化 —— 加 `?v=<asset_version>` 查询串。
    #   URL 变了 ⇒ 浏览器不可能命中旧缓存 ⇒ 必然回源 ⇒ 拿到改写后的内容。
    #   版本号在**每次发布新 fpk 时**变化（由 --asset-version 传入），
    #   同一次发布内保持稳定（否则每请求都变 ⇒ 缓存彻底失效、流量暴涨）。
    #
    #   空字符串 = 不加版本号（保持旧行为，便于回归对比）。
    asset_version = ""

    @classmethod
    def _with_version(cls, url):
        """给资产 URL 追加 `?v=<asset_version>`（已有查询串则用 &）。"""
        ver = cls.asset_version
        if not ver:
            return url
        if not url:
            return url
        # 已经带版本号（同一 URL 被改写两次）→ 不重复加
        if ("?v=%s" % ver) in url or ("&v=%s" % ver) in url:
            return url
        sep = "&" if "?" in url else "?"
        return "%s%sv=%s" % (url, sep, ver)

    # 🔴🔴🔴 **资产类**路径根（加前缀时**还要**追加版本号）
    #    与 _ASSET_ROOTS 的区别：_ASSET_ROOTS 里混了 "/api/" 等**接口路径**，
    #    接口路径加 `?v=` 会污染后端收到的 query string（签名校验会失败），
    #    所以版本号只加给真正的静态资产。
    _VERSIONABLE_ROOTS = (
        "/assets/", "/_next/", "/static/", "/_app/", "/icons/", "/images/",
        "/img/", "/_nuxt/", "/media/", "/fonts/", "/css/", "/js/",
        "/manifest.json", "/manifest.webmanifest", "/favicon.ico",
        "/robots.txt", "/sw.js", "/service-worker.js", "/workbox-",
        "/apple-touch-icon",
    )

    # =====================================================================
    # ★★★ v1.2.0 产品化：运行时探测路径根（解决「客户机上的应用版本
    #     与我们不一样 ⇒ 硬编码白名单漏覆盖 ⇒ 样式丢失/白屏」）
    #
    # 为什么必须探测：
    #   _ASSET_ROOTS 是**按已知框架**硬编码的（Vite/Next/Nuxt/SvelteKit…）。
    #   客户装的是**任意版本**的任意 Docker 应用 —— 路径约定可能不同
    #   （例如某应用把静态资源放在 /staticfiles/ 或 /dist/）。
    #   ⇒ 漏覆盖 ⇒ 该路径**不加前缀** ⇒ 浏览器请求 https://host:5443/staticfiles/x.js
    #     → 网关无此路由 → 404 → 「功能在、样式没了」或直接白屏。
    #
    # 探测做法（**保守、不猜**）：
    #   ① 首次拿到上游 HTML 时，扫描其中**真实出现**的绝对路径引用
    #      （src=/href=/srcset=/url() 以及 JSON/JS 字面量里的路径）；
    #   ② 取每条路径的**第一段目录**（/staticfiles/x.js → /staticfiles/）
    #      作为候选根；
    #   ③ 只把「看起来像静态资源」的候选根加入**资产根**（加前缀 + 加 ?v=）；
    #   ④ 其余候选根加入**接口/路由根**（只加前缀，**绝不加 ?v=**）——
    #      因为给接口加 ?v= 会污染 query ⇒ 后端签名校验失败（规则 75.10）。
    #
    # ⚠️ 关键安全约束：
    #   · 探测**只增不减**（内置白名单永远保留）⇒ 已知框架零回归。
    #   · 探测结果**只影响前缀改写**，不改变转发逻辑 ⇒ 不会把请求打错地方。
    #   · 探测失败（上游没 HTML / 是纯 API 服务）⇒ 退化为内置白名单，行为不变。
    #   · 探测只在**首次**做一次并缓存 ⇒ 不引入每请求开销。
    # =====================================================================

    # 运行时探测出来的路径根（实例级，进程内共享）
    _runtime_asset_roots = ()
    _runtime_route_roots = ()

    # 探测时**排除**的路径根 —— 这些是接口/动态路由，绝不能当静态资产
    _PROBE_EXCLUDE_ROOTS = (
        "/api/", "/cgi-bin/", "/cgi/", "/graphql", "/rest/", "/rpc/",
        "/oauth/", "/auth/", "/login", "/logout", "/signin", "/signup",
        "/ws", "/socket.io/", "/admin", "/user/", "/users/", "/dashboard",
        "/upload", "/uploads/", "/pub/", "/dav/", "/d/", "/s/",
        "/@", "/#", "//",
    )

    # 探测时**识别为静态资产**的路径根特征
    _PROBE_ASSET_HINTS = (
        "assets", "static", "dist", "build", "public", "media", "images",
        "image", "img", "icons", "icon", "fonts", "font", "css", "style",
        "styles", "js", "javascript", "chunk", "chunks", "bundle", "vendor",
        "_next", "_nuxt", "_app", "_astro", "resources", "files", "assets",
        "svelte", "astro", "remix", "manifest", "favicon", "sw.js",
        "service-worker", "workbox",
    )

    @classmethod
    def _probe_roots_from_html(cls, txt):
        """从上游 HTML 里探测真实用到的路径根。

        返回 (asset_roots, route_roots)，都是 tuple，元素形如 "/staticfiles/"。
        """
        if not txt:
            return (), ()
        found = set()

        # ① HTML 属性形式：src="/x/y.js"  href="/x/y.css"  srcset="..."
        for m in re.finditer(r'''\b(?:src|href|data-src|poster|action)\s*=\s*(["'])(/[^"'\s>]*)\1''',
                             txt):
            found.add(m.group(2))
        for m in re.finditer(r'''\bsrcset\s*=\s*(["'])([^"']*)\1''', txt):
            for chunk in m.group(2).split(","):
                u = chunk.strip().split(None, 1)[0] if chunk.strip() else ""
                if u.startswith("/"):
                    found.add(u)

        # ② CSS url(/x/y.woff2)
        for m in re.finditer(r'''url\(\s*(["']?)(/[^)"'\s]+)\1\s*\)''', txt):
            found.add(m.group(2))

        # ③ 字符串字面量里的绝对路径（JSON / 内联 JS）
        for m in re.finditer(r'''["'](/[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)*/[^"'\s]*)["']''',
                             txt):
            found.add(m.group(1))

        asset_roots = set()
        route_roots = set()
        for u in found:
            if not u.startswith("/") or u.startswith("//"):
                continue
            base = u.split("?", 1)[0].split("#", 1)[0]
            if not base or base == "/":
                continue
            # 排除已知接口/动态根
            if any(base.startswith(r) or base == r.rstrip("/")
                   for r in cls._PROBE_EXCLUDE_ROOTS):
                continue
            # 取第一段目录：/staticfiles/x.js → /staticfiles/
            seg = base.split("?", 1)[0].split("#", 1)[0].lstrip("/")
            if not seg:
                continue
            parts = seg.split("/")
            if len(parts) == 1:
                # 单段：/favicon.ico 这类文件 → 精确匹配（带斜杠形式）
                root = "/" + parts[0]
            else:
                root = "/" + parts[0] + "/"
            # 判别静态资产 vs 接口/路由
            low = root.lower()
            if any(h in low for h in cls._PROBE_ASSET_HINTS):
                asset_roots.add(root)
            else:
                route_roots.add(root)
        return tuple(sorted(asset_roots)), tuple(sorted(route_roots))

    @classmethod
    def _apply_probed_roots(cls, txt):
        """探测并合并到运行时白名单（**只增不减**，幂等）。

        返回本次新增的根数（用于日志）。
        """
        try:
            a, r = cls._probe_roots_from_html(txt)
        except Exception:
            return 0
        if not a and not r:
            return 0
        before = len(cls._runtime_asset_roots) + len(cls._runtime_route_roots)
        cls._runtime_asset_roots = tuple(sorted(
            set(cls._runtime_asset_roots) | set(a)))
        cls._runtime_route_roots = tuple(sorted(
            set(cls._runtime_route_roots) | set(r)))
        after = len(cls._runtime_asset_roots) + len(cls._runtime_route_roots)
        return after - before

    @classmethod
    def _all_prefix_roots(cls):
        """全部需要加前缀的根（内置 + 运行时探测）。"""
        return tuple(cls._ASSET_ROOTS) + tuple(cls._runtime_asset_roots) \
            + tuple(cls._runtime_route_roots)

    @classmethod
    def _all_versionable_roots(cls):
        """全部**可以加 ?v=** 的根（内置 + 探测到的资产根）。

        ⚠️ 探测到的**路由根**绝不在此列 —— 给接口加 ?v= 会污染 query。
        """
        return tuple(cls._VERSIONABLE_ROOTS) + tuple(cls._runtime_asset_roots)

    def _is_versionable(self, u):
        """这个路径加 `?v=` 是否安全（静态资产 ⇒ 安全；接口 ⇒ 不安全）。"""
        if not u or not u.startswith("/"):
            return False
        base = u.split("?", 1)[0]
        return any(base.startswith(r) for r in self._all_versionable_roots())

    def _prefix_url(self, u):
        """加前缀 + （静态资产时）追加版本号。"""
        out = self.prefix + u
        if self._is_versionable(u):
            out = self._with_version(out)
        return out

    def _log(self, *a):
        if self.debug:
            print("[gw]", *a, flush=True)

    # 🔴 入站路径日志（排查用）：每个进来的请求路径记一行。
    #    定位「浏览器请求了无前缀路径」这类问题的唯一可靠手段 ——
    #    因为 404 是浏览器侧发起的，代理侧只能看到「我收到了什么」。
    access_log = None

    def _alog(self, line):
        if not self.access_log:
            return
        try:
            with open(self.access_log, "a") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def _read_request(self):
        """读请求行 + 头 + body。返回 (method, path, headers, body) 或 None。"""
        line = self.rfile.readline()
        if not line:
            return None
        line = line.decode("latin1", "replace").strip()
        if not line:
            return None
        parts = line.split(" ", 2)
        if len(parts) < 2:
            return None
        method, target = parts[0], parts[1]
        version = parts[2] if len(parts) > 2 else "HTTP/1.1"

        headers = {}
        while True:
            h = self.rfile.readline()
            if not h or h in (b"\r\n", b"\n"):
                break
            s = h.decode("latin1", "replace")
            if ":" in s:
                k, v = s.split(":", 1)
                headers[k.strip().lower()] = v.strip()

        body = b""
        if headers.get("content-length"):
            try:
                n = int(headers["content-length"])
            except ValueError:
                n = 0
            if n > 0:
                body = self.rfile.read(n)
        elif headers.get("transfer-encoding", "").lower() == "chunked":
            while True:
                sz = self.rfile.readline().strip()
                try:
                    size = int(sz, 16)
                except ValueError:
                    break
                if size == 0:
                    self.rfile.readline()
                    break
                body += self.rfile.read(size)
                self.rfile.readline()
        return method, target, version, headers, body

    def _strip_prefix(self, path):
        """剥掉网关前缀，容器只认根路径。"""
        if self.prefix and path.startswith(self.prefix):
            rest = path[len(self.prefix):]
            return rest if rest.startswith("/") else "/" + rest
        return path

    # 🔴 需要加前缀的**绝对路径根**。
    #    容器产物里的路径以这些根开头时，一律加上网关前缀 → 代理剥前缀后
    #    容器收到的就是它原本认识的路径。
    _ASSET_ROOTS = (
        "/assets/", "/_next/", "/static/", "/_app/", "/favicon.ico",
        "/manifest.json", "/manifest.webmanifest", "/robots.txt",
        "/icons/", "/images/", "/img/", "/_nuxt/", "/sw.js",
        "/service-worker.js", "/workbox-", "/apple-touch-icon",
        # API 类：PanSou 的 /api/health、OpenList 的 /api/fs/list
        "/api/", "/upload", "/uploads/", "/pub/", "/dav/", "/d/", "/s/",
        # 🔴 应用内路由（LunaTV 的 /register、/login、/admin 等）
        #    这些是 SPA 的前端路由，必须带前缀 → 剥前缀后容器收到 /register ✅
        "/login", "/register", "/admin", "/dashboard", "/settings",
        "/user", "/users", "/profile", "/logout", "/search", "/video",
        "/favicon",
    )

    # 🔴🔴🔴 Vite/Rolldown 产物的「相对资源路径」（**无前导斜杠**）。
    #
    #    OpenList 的 bundle 里字面量是 "assets/xxx.js"（不带 /），
    #    preload-helper 运行时用：
    #        `${window.__dynamic_base__}/` + e
    #    拼出绝对 URL。__dynamic_base__ 来自 OPENLIST_CONFIG.cdn（默认空）
    #    → 拼成 "/assets/xxx.js" → 少网关前缀 → 404。
    #
    #    🔴 正确做法（实测最优）：**改 __dynamic_base__**，而不是改字面量。
    #       改字面量会双重前缀（__dynamic_base__ 已经带前缀了）。
    #       见 _patch_dynamic_base()。
    _REL_ASSET_ROOTS = (
        "assets/", "_next/", "static/", "icons/", "images/", "img/",
        "_nuxt/", "favicon.ico", "manifest.json",
    )

    def _needs_prefix(self, u):
        """判断这个绝对路径是否需要加网关前缀。"""
        if not u or not u.startswith("/") or u.startswith("//"):
            return False
        if u.startswith(self.prefix + "/") or u == self.prefix:
            return False
        return any(u.startswith(r) for r in self._all_prefix_roots())

    def _rewrite_text_paths(self, txt):
        """🔴 通用路径重写：把文本里所有**字符串字面量形式的绝对路径**加前缀。

        为什么必须做（三种载体都要覆盖）：
        ① HTML 属性：src="/assets/x.js" → src="/app/pansou/assets/x.js"
        ② JSON 字面量（OpenList 的 preloads 数组）：
           {"attrs":{"src":"/assets/index-xxx.js"}} → 同样替换
        ③ 内联 JS 字符串（LunaTV 的 __next_f.push）：
           "[\"/_next/static/chunks/a.js\"]" → 同样替换

        ⚠️ 只改**以 / 开头且命中已知路径根**的字符串，
           避免误伤普通文本（如 "abc/def"、正则、URL 片段）。

        🔴🔴🔴 **绝不能改「无前导斜杠」的相对路径**（如 "assets/xxx.js"）：
           Vite 的 preload-helper 会用
               `${window.__dynamic_base__}/` + "assets/xxx.js"
           拼 URL。__dynamic_base__ 由 _patch_dynamic_base() 设成带前缀的值，
           若这里再改字面量 → 双重前缀 → /app/openlist/app/openlist/assets/...
           → 又 404。
           → 正确解法见 _patch_dynamic_base()。
        """
        import re
        pfx = self.prefix

        def _fix_str(m):
            # group(1)=引号, group(2)=可能存在的反斜杠, group(3)=路径
            q, esc, val = m.group(1), m.group(2) or "", m.group(3)
            if self._needs_prefix(val):
                return "%s%s%s%s" % (q, esc, self._prefix_url(val), q)
            return m.group(0)

        # 字符串字面量："/xxx" 或 '/xxx' 或 `xxx`
        # 兼容 JSON 内联 JS 里的转义形式：\"/xxx\"
        # 🔴🔴🔴 **必须包含反引号**（模板字面量）：
        #    实测 LunaTV 的 chunk: fetch(`/api/cache?key=${encodeURIComponent(e)}`)
        #    漏了反引号 → /api/cache 不加前缀 → 请求打到 fnOS → 405
        #    ⚠️ 路径里可能含模板表达式 ${...}，要**整体跳过**，
        #       否则 $ 会被当成路径终止符 → 匹配失败。
        return re.sub(r'(["\'`])(\\?)(/(?!/)(?:[^"\'`\s<>]|\$\{[^}]*\})*)\1',
                      _fix_str, txt)

    def _patch_dynamic_base(self, txt):
        """🔴🔴🔴 设置 Vite 的 __dynamic_base__ / OPENLIST_CONFIG.cdn → 带网关前缀。

        这是 OpenList 41 个资源 404 的**单点修复**。

        实测证据：
          · OpenList 的 preload-helper-DYcUnP3D.js：
                var e = e => `${window.__dynamic_base__}/` + e
          · index.html 内联脚本：
                window.OPENLIST_CONFIG = { cdn: '', base_path: '/', ... }
                window.__dynamic_base__ = window.OPENLIST_CONFIG.cdn || ""
          · __vite__mapDeps 数组里全是 "assets/xxx.js"（无前导斜杠）
          · 浏览器实际请求：https://host:5443/assets/entry-D0lyh5Zr.js（无前缀）→ 404

        → 把 cdn 设成 '/app/openlist' 后，
          preload-helper 拼出 '/app/openlist/assets/xxx.js' ✅

        🔴 为什么要改 **cdn** 而不是直接改 __dynamic_base__：
           HTML 里是**间接赋值** `__dynamic_base__ = OPENLIST_CONFIG.cdn || ""`，
           改字面量不会生效（每次读取都从 cdn 取）→ 必须改 cdn。
           同时也改**直接赋值**的情况（兜底）。
        """
        import re
        pfx = self.prefix
        n = 0

        # ① cdn: ''  →  cdn: '/app/openlist'
        #    （__dynamic_base__ 间接赋值时的真源头）
        def _fix_cdn(m):
            nonlocal n
            key, q, val = m.group(1), m.group(2), m.group(3)
            if val.startswith(pfx):
                return m.group(0)
            # 非空且不是纯根路径 → 可能是 CDN 域名，别动
            if val and not val.startswith("/"):
                return m.group(0)
            n += 1
            return "%s%s%s%s" % (key, q, pfx, q)

        pat_cdn = re.compile(r'(["\']?cdn["\']?\s*:\s*)(["\'])([^"\']*)\2', re.I)
        txt = pat_cdn.sub(_fix_cdn, txt)

        # ② window.__dynamic_base__ = "..."  （直接赋值时的兜底）
        pat_db = re.compile(
            r'(window\.__dynamic_base__\s*=\s*)(["\'])([^"\']*)\2', re.I)

        def _fix_db(m):
            nonlocal n
            val = m.group(3)
            if val.startswith(pfx):
                return m.group(0)
            if val and not val.startswith("/"):
                return m.group(0)
            n += 1
            return '%s%s%s%s' % (m.group(1), m.group(2), pfx, m.group(2))

        txt = pat_db.sub(_fix_db, txt)

        if n:
            self._log("dynamic_base patched (%d) -> %s" % (n, pfx))
        return txt

    def _prefix_asset_paths(self, txt):
        """把 HTML 里指向本站绝对路径的引用加上网关前缀（属性形式）。

        为什么必须做：<base> 只影响**相对路径**，对 "/assets/x.js" 这种
        绝对路径无效 —— 浏览器照样请求 https://host:5443/assets/x.js，
        少了 /app/<name> 前缀 → 网关无此路由 → 404 → 页面白屏。

        对照：niudao 用相对路径（styles.css / app.js）+ 服务端替换 <base>，
        所以它天生没问题；Docker 里的 SPA 是 Vite/Next 打包产物，资源全是绝对路径。
        """
        import re

        pfx = self.prefix

        def _needs_prefix(u):
            if not u.startswith("/") or u.startswith("//"):
                return False
            if u.startswith(pfx + "/") or u == pfx:
                return False
            return any(u.startswith(r) for r in self._all_prefix_roots())

        # 🔴🔴🔴 加前缀的同时追加版本号（缓存作废）
        #    → HTML 里变成 src="/app/<name>/assets/x.js?v=<ver>"
        #    → URL 变化 ⇒ 浏览器必然回源 ⇒ 拿到网关改写后的新内容
        #    ⚠️ 只有**静态资产**才加版本号（_prefix_url 内部判定），
        #       /api/... 这类接口路径绝不能带 ?v=（会污染后端 query）
        def _prefixed(u):
            return self._prefix_url(u)

        # src="/xxx" / href="/xxx" / src='/xxx' —— 属性名独立匹配，值里的引号单独捕获
        def _fix_attr(m):
            attr, quote, val = m.group(1), m.group(2), m.group(3)
            if _needs_prefix(val):
                val = _prefixed(val)
            return "%s=%s%s%s" % (attr, quote, val, quote)

        txt = re.sub(r'\b(src|href)\s*=\s*(["\'])(/[^"\'\s>]*)\2', _fix_attr, txt)

        # srcset="a.png 1x, b.png 2x"
        def _fix_srcset(m):
            parts = []
            for chunk in m.group(2).split(","):
                chunk = chunk.strip()
                if not chunk:
                    continue
                bits = chunk.split(None, 1)
                u = bits[0]
                if _needs_prefix(u):
                    u = _prefixed(u)
                parts.append((u + " " + bits[1]).strip() if len(bits) > 1 else u)
            return 'srcset="%s"' % ", ".join(parts)

        txt = re.sub(r'\bsrcset\s*=\s*(["\'])([^"\']*)\1', _fix_srcset, txt)

        # CSS 里的 url(/assets/...)
        def _fix_css_url(m):
            q, u = m.group(1), m.group(2)
            if _needs_prefix(u):
                u = _prefixed(u)
            return "url(%s%s%s)" % (q, u, q)

        txt = re.sub(r'url\(\s*(["\']?)(/[^)"\'\s]+)\1\s*\)', _fix_css_url, txt)
        return txt

    def _rewrite_html(self, body, content_type):
        """重写 HTML：给绝对路径静态资源加前缀；按需注入 <base>。

        🔴 为什么**默认不注入 <base>**：
        <base> 会改变**所有相对 URL 的解析基准**，包括 CSS 文件内部的
        url(../media/x.woff2)。LunaTV 的字体就是这么丢的：
            CSS 在 /app/lunatv/_next/static/chunks/x.css
            无 base → ../media/x.woff2 = /app/lunatv/_next/static/media/x.woff2 ✅
            有 base=/app/lunatv/ → ../media/x.woff2 = /media/x.woff2 ❌ 404
        → 保持「HTML 里的绝对路径加前缀 + 相对路径原样保留」即可全覆盖。

        为什么必须改写绝对路径：容器里的 SPA 用绝对路径（/assets/index-xxx.js、
        /favicon.ico）。iframe 的 src 是 https://host:5443/app/pansou/，
        浏览器会把 "/assets/x.js" 解析成 https://host:5443/assets/x.js
        —— 少了前缀 → 404 → 页面白屏。

        对照：niudao 用相对路径（styles.css / app.js），所以它天然没问题。
        """
        if not self.rewrite_html:
            return body
        ct = (content_type or "").lower()
        if "html" not in ct:
            return body
        try:
            txt = body.decode("utf-8")
        except UnicodeDecodeError:
            return body
        if not txt.lstrip()[:200].lower().startswith(("<!doctype", "<html")):
            return body

        # ⓿🔴🔴🔴 保护「会被 __dynamic_base__ 二次拼接」的片段
        #    （OpenList 的 preloads 数组 + data-src）
        #    → 这些路径**不能**加前缀，否则会双重前缀。
        txt, slots = self._protect_regions(txt)

        # ⓿🔴🔴🔴 v1.2.0：**运行时探测路径根**（必须在改写**之前**做）
        #    要用**原始** HTML 探测（改写后的路径都带前缀了，探测没意义）。
        #    探测到的根会并入运行时白名单 ⇒ 客户机上任意版本的 Docker 应用
        #    都能被正确改写，不必依赖我们硬编码的已知框架列表。
        try:
            added = self._apply_probed_roots(txt)
            if added:
                self._log("probed %d new path root(s); asset=%s route=%s" % (
                    added, list(self._runtime_asset_roots),
                    list(self._runtime_route_roots)))
        except Exception as e:
            self._log("probe roots failed (ignored): %r" % (e,))

        # ① 绝对路径资源加前缀（HTML 属性形式：src= / href= / srcset= / url()）
        txt = self._prefix_asset_paths(txt)

        # ② 修 JS 里的根路径常量（OpenList: base_path:'/' → '/app/openlist'）
        txt = self._prefix_js_root_paths(txt)

        # ③ 🔴 通用路径重写：覆盖 JSON 字面量、内联 JS 字符串等**非属性**形态
        #    （OpenList 的 {"attrs":{"src":"/assets/x.js"}}、
        #      LunaTV 的 self.__next_f.push([1,"[\"/_next/static/...\"]"])）
        txt = self._rewrite_text_paths(txt)

        # ④ 🔴🔴🔴 Vite 的 __dynamic_base__ → 带前缀（OpenList 41 个 404 的单点修复）
        #    preload-helper: `${window.__dynamic_base__}/` + "assets/x.js"
        txt = self._patch_dynamic_base(txt)

        # ⑤ 🔴 恢复保护区（preloads 数组 / data-src 保持原样）
        txt = self._restore_regions(txt, slots)

        # ⑥ 可选注入 <base>（默认关闭，见上方说明）
        if self.inject_base:
            base_tag = '<base href="%s/">' % self.prefix
            if "<base" in txt.lower():
                import re
                txt = re.sub(r'<base[^>]*>', base_tag, txt, count=1, flags=re.I)
            else:
                import re
                m = re.search(r"<head[^>]*>", txt, flags=re.I)
                if m:
                    txt = txt[:m.end()] + base_tag + txt[m.end():]
                else:
                    m = re.search(r"<html[^>]*>", txt, flags=re.I)
                    if m:
                        txt = txt[:m.end()] + "<head>" + base_tag + "</head>" + txt[m.end():]
                    else:
                        txt = base_tag + txt

        self._log("html rewritten: asset prefix%s" % (" + base" if self.inject_base else ""))
        return txt.encode("utf-8")

    def _prefix_js_root_paths(self, txt):
        """🔴🔴🔴 把内联 JS 里的 **API base** 改成带前缀（**不改 base_path**）。

        场景：OpenList / LunaTV 的 HTML 里有
            window.OPENLIST_CONFIG = { cdn: '', base_path: '/', api: undefined }

        ⚠️⚠️⚠️ **历史错误做法：把 base_path 改成 '/app/<name>'**（v1.1.x 之前的实现）。
           ⇒ **实测导致 OpenList 白屏**（2026-12-01 实机 + 无头浏览器 A/B 定案）。

        为什么 base_path 不能带前缀：
          OpenList 前端用 base_path 做**两件事**：
            ① E_ = base_path（归一化）⇒ 参与 **API base** 计算
            ② API base = OPENLIST_CONFIG.api || (location.origin + E_)
          同时 **base_path 还是前端的路由基准**（SPA 路由用它判断当前路径）。
          base_path = '/app/<name>' 时：
            · 浏览器 pathname = '/app/<name>/@init'，但 OpenList 期望 '/@init'
              ⇒ 路由匹配不上 ⇒ **组件不渲染 ⇒ 白屏**（root 有 1 个子节点但内容为空）
            · 同时 pushState 写出 '/@init'（**前缀丢失**）
              ⇒ 这正是老板截图里的地址栏 `mynas.dpdns.org:5443/@init`
          ⇒ **base_path 必须保持 '/'**（或原样不动），前端才能正常渲染。

        🔴 正确做法：**用 `api` 字段承担 API 前缀职责**：
            OPENLIST_CONFIG.api = '/app/<name>'
          ⇒ 前端 API base = '/app/<name>'（D_ !== '/' ⇒ 不再拼 location.origin）
          ⇒ 请求打成 /app/<name>/api/... ⇒ 网关剥前缀 ⇒ 容器收到 /api/... ✅
          ⇒ 实测（无头浏览器）：渲染正常 **且** API 全部带前缀 ✅

        ⚠️ 只在 **存在 base_path/api 结构**的应用里改（OpenList / LunaTV 系）。
           其它应用（TrackFerry / pansouweb 等）没有这两个字段 ⇒ 不受影响。
        """
        import re
        pfx = self.prefix

        # ─────────────────────────────────────────────────────────────
        # ① base_path：**保持原样**（绝不加前缀）
        #    只做「保险性还原」：万一上游 HTML 自带前缀化 base_path，拨回 '/'
        #    ⚠️ 正则把**前导斜杠**单独吃掉（group2=引号, group3=其余部分）
        #       ⇒ 判定前缀时必须**补回斜杠**再比，否则永远匹配不上。
        # ─────────────────────────────────────────────────────────────
        pat_bp = re.compile(r'(base_path\s*:\s*)(["\'])/(?!/)([^"\']*)(["\'])', re.I)

        def _reset_bp(m):
            head, q, val, tail = m.group(1), m.group(2), m.group(3), m.group(4)
            full = "/" + val                      # ← 补回被正则吃掉的斜杠
            if full == pfx or full.startswith(pfx + "/"):
                self._log("base_path reset to '/' (was %s)" % full)
                return "%s%s/%s" % (head, q, tail)
            return m.group(0)

        txt, n_bp = pat_bp.subn(_reset_bp, txt)

        # ─────────────────────────────────────────────────────────────
        # ② api：undefined / '' / '/' → 改成带前缀
        #    （只有 base_path 存在时才改 —— 说明是 OpenList 系应用）
        # ─────────────────────────────────────────────────────────────
        if n_bp or re.search(r'base_path\s*:', txt, re.I):
            pat_api = re.compile(r'(\bapi\s*:\s*)(undefined|["\'][^"\']*["\'])', re.I)

            def _set_api(m):
                head, val = m.group(1), m.group(2)
                cur = "" if val == "undefined" else val.strip("\"'")
                if cur.startswith(pfx):
                    return m.group(0)
                return "%s'%s'" % (head, pfx)

            txt, n_api = pat_api.subn(_set_api, txt)
            if n_api:
                self._log("api base patched -> %s (base_path kept '/')" % pfx)

        return txt

    # 🔴🔴🔴「会被 __dynamic_base__ 二次拼接」的路径片段 → 必须保护，不改。
    #
    #    OpenList 的 HTML 内联脚本：
    #        var preloads = [{"tagName":"script","attrs":{"src":"/assets/x.js"}}, ...]
    #        for (...) {
    #          setAttribute(childNode, item.attrs)
    #          if( window.__dynamic_base__) {
    #            setAttribute(childNode, { src: window.__dynamic_base__ + item.attrs.src })
    #          }
    #        }
    #    → attrs.src 会被 **__dynamic_base__ 再拼一次**。
    #    → 若这里再加前缀 → /app/openlist + /app/openlist/assets/x.js → 双重前缀 ❌
    #    → 正确：__dynamic_base__ 带前缀，而 attrs.src **保持 /assets/x.js 原样** ✅
    #
    #    同理 data-src="..."：
    #        n.src = window.__dynamic_base__ + e.getAttribute('data-src')
    _PROTECT_PATTERNS = (
        # preloads = [...];
        re.compile(r'(preloads\s*=\s*)(\[[^\]]*\])', re.I),
        # data-src="..."
        re.compile(r'(data-src\s*=\s*)(["\'])(/[^"\']*)\2', re.I),
    )

    def _protect_regions(self, txt):
        """把「会被 __dynamic_base__ 二次拼接」的片段换成占位符，返回 (txt, slots)。"""
        slots = []

        def _stash(m):
            slots.append(m.group(0))
            return "\x00GWPSLOT%d\x00" % (len(slots) - 1)

        for pat in self._PROTECT_PATTERNS:
            txt = pat.sub(_stash, txt)
        return txt, slots

    def _restore_regions(self, txt, slots):
        """把占位符换回原片段。

        🔴🔴🔴 2026-12-01 实机定案：**恢复时必须给静态资产 URL 追加版本号**。
           背景：保护片段（`preloads = [...]` / `data-src="..."`）里的路径
           **不能加前缀**（会被 `__dynamic_base__` 二次拼接 ⇒ 双重前缀），
           但**可以加版本号** —— `__dynamic_base__` 拼接时 query string 会保留
           （`/app/x` + `/assets/y.js?v=abc` ⇒ `/app/x/assets/y.js?v=abc` ✅）。

           实机证据（OpenList NAS 实机，v1.1.113 首装）：
             HTML 里 `preloads` 数组的 40+ 个 `/assets/*.js|css` **既没前缀也没 ?v=**
             ⇒ 这些 URL 不变 ⇒ 浏览器仍命中磁盘缓存里的旧文件
             ⇒ 旧 hash chunk 在新容器里不存在 ⇒ MIME 错误 ⇒ 白屏
           ⇒ 保护 ≠ 完全不动，必须「不加前缀、但加版本号」。
        """
        for i, orig in enumerate(slots):
            txt = txt.replace("\x00GWPSLOT%d\x00" % i,
                              self._version_in_protected(orig))
        return txt

    def _version_in_protected(self, frag):
        """给保护片段里的静态资产 URL 追加 `?v=<版本号>`（**不加前缀**）。"""
        if not self.asset_version:
            return frag
        import re

        def _fix(m):
            q, u = m.group(1), m.group(2)
            if not u.startswith("/") or u.startswith("//"):
                return m.group(0)
            if not self._is_versionable(u):
                return m.group(0)
            return "%s%s%s" % (q, self._with_version(u), q)

        # JSON 字面量形式："src":"/assets/x.js"  /  "href":"/assets/x.css"
        # ⚠️ 必须**贪婪**（[^"\']*）—— 非贪婪会匹配到空串 ⇒ 一个都匹配不到
        frag = re.sub(r'(["\'])(/[^"\']*)\1',
                      lambda m: (_fix(m) if m.group(2).startswith("/")
                                 and self._is_versionable(m.group(2))
                                 else m.group(0)), frag)
        # HTML 属性形式：data-src="/assets/x.js"（同样在保护片段里）
        frag = re.sub(r'(data-src\s*=\s*)(["\'])(/[^"\']*)\2',
                      lambda m: (m.group(1) + m.group(2)
                                 + self._with_version(m.group(3))
                                 + m.group(2)
                                 if self._is_versionable(m.group(3))
                                 else m.group(0)), frag)
        return frag

    def _patch_slash_join(self, txt):
        """🔴🔴🔴 改写「根路径拼接函数」—— 懒加载 chunk 样式丢失的**真凶**。

        场景（2026-12-01 实机定位，TrackFerry 设置页无样式）：
          Rolldown 打包的 SPA 主 bundle 里，preload helper 长这样：

              const hb = "modulepreload",
                    mb = function(a){ return "/" + a },        ← ★ 就是它
                    dy = {},
                    nl = function(s, r, o){
                      ...
                      r.map(b => {
                        if (b = mb(b), ...)                  ← b = "/" + "assets/x.css"
                        const x = b.endsWith(".css");
                        const T = document.createElement("link");
                        T.rel = x ? "stylesheet" : "modulepreload";
                        T.href = b;                         ← ★ href = "/assets/x.css"
                        document.head.appendChild(T);
                      })
                    };

          而 __vite__mapDeps 里存的是**相对路径**：
              ["assets/Account-Dab6gXTV.js", "assets/Account-I9ies4W-.css"]

          ⇒ mb 把它们拼成 **站点根绝对路径** "/assets/xxx.css"
          ⇒ 浏览器请求 https://host:5443/assets/Account-I9ies4W-.css
          ⇒ 该请求**到不了本应用的网关 socket**（fnOS 站点根没有这个路由）
          ⇒ 实机实测：站点根 /assets/xxx.css 返回 **404**（fnOS 自己的 SPA 页）
          ⇒ CSS 拿不到 ⇒ **设置页（懒加载路由）完全没样式**

        为什么 JS chunk 没事、CSS chunk 挂？
          · JS chunk 走 `import("./Account-Dab6gXTV.js")`
            —— 浏览器按**当前模块 URL** 解析相对路径
            ⇒ /app/<name>/assets/Account-Dab6gXTV.js ✅ 天然带前缀
          · CSS chunk 走 mb() 的字符串拼接 ⇒ 站点根 ❌ 丢前缀
          ⇒ 症状 = **功能在、样式没了**（与老板截图完全一致）

        🔴 修法：把「根路径拼接函数」里的 "/" 换成 "<prefix>/"
             return "/" + a   →   return "/app/<name>/" + a
           ⇒ mb("assets/x.css") = "/app/<name>/assets/x.css" ✅ 单斜杠正确

        ⚠️ 为什么只匹配 `return"/"+` 这一种形态（误伤面最小）：
          · `let p = "/" + c` / `foo("/" + bar)` **不改**
            （它们不是「返回根路径」的语义，改了反而可能双前缀）
          · `return "/" + a` 才是「返回站点根路径拼接结果」的语义
          · 只在 **JS 响应**上调用（HTML 里不会有这种函数定义）

        ⚠️ 双斜杠防护：若入参本身以 "/" 开头（"/assets/x.css"），
           拼出 "/app/<name>//assets/x.css" —— 双斜杠在 HTTP 路径里
           **等价于单斜杠**（nginx/网关按 path 归一化），但为稳妥，
           这里只保证前缀本身正确，入参形态交由调用方决定。
        """
        import re
        pfx = self.prefix

        # return"/"+x  /  return '/'+x  /  return "/"+x
        pat = re.compile(r'(return\s*)(["\'])/(["\'])\s*\+')

        def _fix(m):
            return "%s%s%s/%s+" % (m.group(1), m.group(2), pfx, m.group(3))

        new_txt, n = pat.subn(_fix, txt)
        if n:
            self._log("slash-join patched: %d occurrence(s) -> %s/" % (n, pfx))
        return new_txt

    def _patch_base_url(self, txt):
        """🔴 改写 HTTP 客户端的 baseURL（axios / fetch 的根路径常量）。

        场景：PanSou 的 JS bundle 里
            const tn = Ve.create({ baseURL: "/api", timeout: 1e4 })
        所有 API 请求都基于它拼成 https://host:5443/api/search
        —— 少了 /app/pansou 前缀 → 网关无此路由 → 404 → 功能不可用。

        → 改成 baseURL: "/app/pansou/api" ✅

        ⚠️ 只改**以 / 开头**的 baseURL（绝对根路径），
           相对路径（"./api"）和完整 URL（"http://..."）不动。
        """
        import re
        pfx = self.prefix

        def _fix(m):
            key, q, val = m.group(1), m.group(2), m.group(3)
            if not val.startswith("/") or val.startswith("//"):
                return m.group(0)
            if val.startswith(pfx + "/") or val == pfx:
                return m.group(0)
            return "%s%s%s%s%s" % (key, q, pfx, val, q)

        # baseURL: "/api"  /  baseURL:"/api"  /  "baseURL": "/api"
        pat = re.compile(r'(["\']?baseURL["\']?\s*:\s*)(["\'])(/[^"\']*)\2', re.I)
        new_txt, n = pat.subn(_fix, txt)
        if n:
            self._log("baseURL patched: %d occurrence(s) -> %s" % (n, pfx))
        return new_txt

    def _rewrite_css(self, body):
        """重写 CSS 内容里指向**绝对路径**的 url()。

        场景：某些 CSS 里写 url(/assets/font.woff2)（绝对），
        浏览器会请求 https://host:5443/assets/font.woff2 → 少前缀 → 404。
        → 改成 url(/app/<name>/assets/font.woff2)。

        🔴 相对路径（url(../media/x.woff2)）**不动** ——
           它相对 CSS 文件自身的 URL 解析，天然正确。
        """
        import re

        def _fix(m):
            q, u = m.group(1), m.group(2)
            if not u.startswith("/") or u.startswith("//"):
                return m.group(0)
            if u.startswith(self.prefix + "/") or u == self.prefix:
                return m.group(0)
            if any(u.startswith(r) for r in self._all_prefix_roots()):
                # 🔴 用 _prefix_url ⇒ 静态资产顺带追加 ?v=<版本号>
                #    （CSS 里的字体/图片同样会被浏览器缓存，不带版本号就拿不到新内容）
                return "url(%s%s%s)" % (q, self._prefix_url(u), q)
            return m.group(0)

        return re.sub(r'url\(\s*(["\']?)(/[^)"\'\s]+)\1\s*\)', _fix, body)

    # 🔴🔴🔴🔴🔴 缓存策略常量（2026-12-01 实机定案）
    #
    # 为什么必须处理缓存头 —— 这是「老板重新发布到桌面，样式还是不对」的真凶：
    #
    #   网关做的事是**改写** JS/CSS 的**内容**（把站点根路径换成带网关前缀的路径）。
    #   但**文件名不变**（index-C5f_sJaI.js 还是那个名字），只有内容变了。
    #   而后端给这些资源的响应头是：
    #       Cache-Control: public, max-age=31536000, immutable
    #   （TrackFerry 1 年；OpenList 是 max-age=15552000 = 180 天）
    #
    #   `immutable` 的语义 = 「在有效期内**连条件请求都不许发**」
    #   ⇒ 浏览器在有效期内**直接用本地磁盘缓存**，根本不向服务端发请求
    #   ⇒ 服务端的改写（patch）**永远送不到浏览器**
    #   ⇒ 老板「重新发布到桌面」＝ 只是重启了服务端，浏览器那份旧 JS 照用不误
    #
    # 实测证据（真实 Chrome + CDP，同 origin 同 profile，2026-12-01）：
    #   第 1 轮（服务端无 patch）→ 浏览器拿到 return"/"+a
    #   第 2 轮（服务端已 patch，**新开 tab**，不清缓存）
    #        → 磁盘缓存命中 13 个（含 index-C5f_sJaI.js）
    #        → 浏览器执行的**仍是** return"/"+a ❌
    #   ⇒ 结论：100% 是浏览器缓存，不是服务端。
    #
    # 修法：**凡是内容被网关改写过的响应，一律让缓存失效**。
    #   - 改过的（HTML/JS/CSS）⇒ Cache-Control: no-cache, must-revalidate
    #     （每次都问服务端；服务端回 304 或 200 都正确）
    #   - 没改过的（图片/字体等）⇒ 原样透传（它们内容与路径都没变，缓存无害）
    #
    # ⚠️ 为什么不用 `no-store`：
    #   no-store 会让浏览器**完全不落盘缓存**，每次全量下载
    #   ⇒ 桌面图标点开要重新下 40+ 个 chunk，体验差、也把 NAS 带宽打满。
    #   `no-cache` = 「可以存，但每次必须先问服务端」⇒ 缓存照常生效，
    #   只是内容永远是最新的 ⇒ 这才是我们要的。
    CACHE_FORCE_NOCACHE = "no-cache, must-revalidate"

    # 🔴🔴🔴 会被网关改写内容 ⇒ 必须无条件回源（不吃 304）⇒ 资源扩展名白名单
    _REWRITABLE_EXT = (
        ".html", ".htm", ".js", ".mjs", ".cjs", ".css",
        ".json", ".map", ".webmanifest", ".txt",
    )

    def _is_rewritable_asset(self, path):
        """判断这个请求路径对应的资源**内容会不会被网关改写**。

        判据：扩展名在白名单里（html/js/css/json…）⇒ 会改写 ⇒ 不能吃 304。
        ⚠️ 图片/字体/视频**不改写** ⇒ 保留条件请求（省流量、加载快）。
        ⚠️ 路径**带 query**（?v=xxx）不影响判据 —— 扩展名仍能识别。
        """
        try:
            p = urllib.parse.urlparse(path).path
        except Exception:
            p = path
        low = p.lower()
        # 无扩展名（API 路由等）⇒ 不是静态资源，不改写
        for ext in self._REWRITABLE_EXT:
            if low.endswith(ext):
                return True
        return False

    def _should_disable_cache(self, ctype, data_changed, orig_len=None):
        """判断这个响应的缓存头是否必须作废。

        判据（满足其一即作废）：
          ① 内容类型是 html / javascript / css（**网关会改写它们**）
          ② 本次响应体确实被改写过（data_changed：长度或内容变了）

        ⚠️ 刻意**不看** Content-Length 与实际长度的差：
           响应头里的 content-length 已被 SKIP_RESP_HEADERS 剥掉（我们自己重算），
           没有可信的「后端声明长度」可比 ⇒ 靠 ① ② 已经足够。
        """
        ct = (ctype or "").lower()
        if "html" in ct or "javascript" in ct or "ecmascript" in ct or "css" in ct:
            return True
        if data_changed:
            return True
        return False

    @staticmethod
    def _sanitize_cache_control(val):
        """把后端的 Cache-Control 改成「必须回源校验」。

        去掉 immutable（它是「有效期内不许回源」的元凶），
        去掉长 max-age（1 年/180 天 ⇒ 老板半年内都拿不到修复后的 JS），
        去掉 public（它表示「允许共享缓存」，与强制回源语义冲突），
        保留其余 directive（no-store / private / stale-while-revalidate …）。
        """
        if not val:
            return ProxyHandler.CACHE_FORCE_NOCACHE
        parts = []
        for seg in val.split(","):
            seg = seg.strip()
            if not seg:
                continue
            low = seg.lower()
            if low in ("immutable", "public"):
                continue
            if low.startswith("max-age"):
                continue
            if low.startswith("s-maxage"):
                continue
            parts.append(seg)
        if not any(p.lower() in ("no-cache", "no-store") for p in parts):
            parts.insert(0, "no-cache")
        if not any(p.lower() == "must-revalidate" for p in parts):
            parts.append("must-revalidate")
        return ", ".join(parts)

    def _rewrite_link_header(self, val):
        """🔴🔴🔴 改写响应头 `Link:` 里的裸路径。

        🔴🔴🔴 这是 LunaTV 字体/CSS 404 的**真凶**（2026-11-26 实测定位）。

        Next.js 在 HTML 响应里带一个 Link 头做资源预加载：
            Link: </_next/static/media/xxx.woff2>; rel=preload; as="font"; crossorigin=""; type="font/woff2",
                  </_next/static/chunks/0ckv5j_fni3xm.css>; rel=preload; as="style"

        浏览器收到后**立即按 rel=preload 发请求**，
        而它用的是**响应头里的原始 URL**（不是 HTML 里改写过的版本）→
            https://host:5443/_next/static/media/xxx.woff2  ← 少前缀 → 404

        证据：CDP initiator 显示这些请求 type=Font / initiator=other，
              正是 preload 的特征（不是 script 发起）。

        → 把 Link 头里的每个 <path> 加上网关前缀。
        """
        import re
        pfx = self.prefix

        def _fix(m):
            u = m.group(1)
            if self._needs_prefix(u):
                return "<%s>" % (self._prefix_url(u))
            return m.group(0)

        # <path>; rel=...   —— path 在尖括号里
        new_val = re.sub(r'<([^>]+)>', _fix, val)
        if new_val != val:
            self._log("Link header patched")
        return new_val

    def _rewrite_location(self, loc):
        """把后端返回的绝对 Location（指向容器端口）改写成同源相对路径。

        例：Location: http://127.0.0.1:8888/login?x=1
            →    Location: /app/pansou/login?x=1
        这样浏览器留在同源 HTTPS 下，不会跳出 iframe。
        """
        if not loc:
            return loc
        try:
            u = urllib.parse.urlparse(loc)
        except Exception:
            return loc
        if not u.scheme and not u.netloc:
            # 已经是相对路径 → 补前缀
            if self.prefix and not loc.startswith(self.prefix):
                return self.prefix + loc
            return loc
        # 绝对 URL 且指向本机后端 → 改成同源相对
        if u.hostname in ("127.0.0.1", "localhost", "0.0.0.0"):
            p = u.path or "/"
            if u.query:
                p += "?" + u.query
            return self.prefix + p
        return loc

    def handle(self):
        try:
            self._handle()
        except (BrokenPipeError, ConnectionResetError) as e:
            # 🔴🔴🔴 客户端提前断开（浏览器导航/刷新/关标签）⇒ 写响应时
            #    socket 已被关闭 ⇒ sendall 抛 BrokenPipeError。
            #    这属于**正常现象**，不该刷一整屏 traceback（实机 gw.log 被刷爆，
            #    反而把真正的错误淹掉 —— 2026-12-01 实机取证发现）。
            self._alog("BROKEN %s %s" % (getattr(self, "_m", "?"),
                                         getattr(self, "_p", "?")))
            self._log("client gone:", e)
        except Exception as e:
            self._log("handle error:", e)
            self._alog("ERROR %s" % e)

    def _handle(self):
        try:
            req = self._read_request()
        except Exception as e:
            self._log("read error:", e)
            return
        if not req:
            return
        method, target, version, headers, body = req
        self._m = method
        self._p = target

        path = target
        if path.startswith("http://") or path.startswith("https://"):
            path = urllib.parse.urlparse(path).path or "/"
        path, _, query = path.partition("?")
        if query:
            path = path + "?" + query
        upstream_path = self._strip_prefix(path.split("?")[0])
        if "?" in path:
            upstream_path += "?" + path.split("?", 1)[1]

        self._log("%s %s -> %s" % (method, path, upstream_path))
        # 请求行先记一条「REQ」，响应行再记一条「RES」⇒ 时序可对齐
        self._alog("REQ %s %s" % (method, path))

        try:
            conn = http.client.HTTPConnection(
                self.target_host, self.target_port, timeout=self.timeout)
            hdrs = {}
            for k, v in headers.items():
                if k in PASS_HEADERS:
                    hdrs[k] = v
            # 🔴🔴🔴🔴 条件请求头必须对「会被改写的资源」剥掉。
            #    原因：网关会**改写** JS/CSS/HTML 的内容，改写后字节与后端原始字节
            #    **不同** ⇒ 后端给的 ETag 已不适用于改写后的内容。
            #    若把浏览器的 If-None-Match / If-Modified-Since 原样转给后端，
            #    后端会回 **304 Not Modified**（无响应体）⇒ 网关没内容可改写
            #    ⇒ 浏览器继续用**旧缓存** ⇒ 修复永远送不到浏览器。
            #    ⇒ 对静态资源一律**无条件回源**（后端回 200 全量）。
            if self._is_rewritable_asset(upstream_path):
                hdrs.pop("if-none-match", None)
                hdrs.pop("if-modified-since", None)
            # 后端收到的是容器根路径，Host 改成后端
            hdrs["host"] = "%s:%d" % (self.target_host, self.target_port)
            # 告诉后端这是来自网关的转发
            hdrs["x-forwarded-prefix"] = self.prefix
            hdrs["x-forwarded-proto"] = "https"
            # 🔴🔴🔴🔴 Origin / Referer 必须改写成**后端的 origin**。
            #    现象：后端做 CSRF 校验时比对 Origin/Referer 是否同源。
            #      浏览器发的是 `https://<NAS域名>:5443`（网关同源）
            #      后端期望的是 `http://127.0.0.1:<容器端口>`
            #      ⇒ 判定为跨站攻击 ⇒ **写操作被拒**（403 / 「CSRF 校验失败」）。
            #    改写后端就能正确判定同源 ⇒ 写操作正常。
            #
            #    ⚠️ Referer 要**保留路径**，只换 scheme+host：
            #      某些后端用 Referer 的路径做二次校验（路由级 CSRF）
            #      ⇒ 整个换成裸 origin 会反而让校验失败。
            #
            #    ⚠️ 原值不能丢：有些后端要靠它做审计/多域名判断
            #      ⇒ 原值放进 X-Original-Origin / X-Original-Referer 备查。
            #
            #    参考：QLink2Desktop internal/proxy/rewrite.go 的 newDirector 第 2 项。
            backend_origin = "%s://%s:%d" % ("http", self.target_host,
                                            self.target_port)
            hv = hdrs.get("origin")
            if hv:
                hdrs["x-original-origin"] = hv
                hdrs["origin"] = backend_origin
            hv = hdrs.get("referer")
            if hv:
                try:
                    _ru = urllib.parse.urlparse(hv)
                    # 只换 scheme + host，path/query 原样保留
                    _new_ref = "%s://%s:%d%s" % (
                        "http", self.target_host, self.target_port,
                        _ru.path or "/")
                    if _ru.query:
                        _new_ref += "?" + _ru.query
                    hdrs["x-original-referer"] = hv
                    hdrs["referer"] = _new_ref
                except Exception:
                    # 解析失败就保留原值（宁可不动，也别写坏）
                    pass
            conn.request(method, upstream_path, body=body or None, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            status = resp.status
            reason = resp.reason
            rheaders = list(resp.getheaders())
            conn.close()
        except Exception as e:
            self._log("upstream error:", e)
            msg = ("proxy error: %s" % e).encode("utf-8", "replace")
            out = [
                b"HTTP/1.1 502 Bad Gateway",
                b"Content-Type: text/plain; charset=utf-8",
                ("Content-Length: %d" % len(msg)).encode(),
                b"Connection: close",
                b"", b"",
            ]
            self.wfile.write(b"\r\n".join(out) + msg)
            return

        # ─────────────────────────────────────────────────────────────
        # ① 先记录原始响应头（后面要按「内容是否被改写」重算 Cache-Control）
        # ─────────────────────────────────────────────────────────────
        orig_cache_control = None
        ctype = ""
        for k, v in rheaders:
            lk = k.lower()
            if lk == "content-type":
                ctype = v
            elif lk == "cache-control":
                orig_cache_control = v

        orig_len = len(data)
        # ─────────────────────────────────────────────────────────────
        # ② 改写内容
        # ─────────────────────────────────────────────────────────────
        # HTML 改写（属性 / 内联 JS / JSON 字面量里的绝对路径加前缀）
        data = self._rewrite_html(data, ctype)
        # CSS 内容里的绝对路径 url() 也要加前缀
        if ctype and "css" in ctype.lower():
            try:
                data = self._rewrite_css(data.decode("utf-8")).encode("utf-8")
            except UnicodeDecodeError:
                pass
        # 🔴 JS bundle 里的绝对路径（PanSou 的 "/api/health"、LunaTV chunk 路径）
        #    → 加前缀，否则 fetch 打不到 /app/<name>/api/... → 404
        if ctype and ("javascript" in ctype.lower() or "ecmascript" in ctype.lower()):
            try:
                txt = data.decode("utf-8")
                new_txt = self._rewrite_text_paths(txt)
                # 🔴 axios 的 baseURL（PanSou: baseURL:"/api"）
                #    → 不改的话所有 API 请求打向 https://host:5443/api/... → 404
                new_txt = self._patch_base_url(new_txt)
                # 🔴🔴🔴 根路径拼接函数（Rolldown: return"/"+a）
                #    → 不改的话懒加载 chunk 的 CSS 请求打向站点根 → 404
                #    → 设置页（懒加载路由）完全没样式（2026-12-01 实机定位）
                new_txt = self._patch_slash_join(new_txt)
                if new_txt != txt:
                    self._log("js paths prefixed")
                data = new_txt.encode("utf-8")
            except UnicodeDecodeError:
                pass

        data_changed = (len(data) != orig_len)

        # ─────────────────────────────────────────────────────────────
        # ③ 组装响应头
        # ─────────────────────────────────────────────────────────────
        out = [("HTTP/1.1 %d %s" % (status, reason)).encode("latin1", "replace")]
        # 🔴🔴🔴🔴 缓存头作废判定：内容被网关改写过 ⇒ 必须让浏览器回源校验，
        #    否则浏览器在 immutable 有效期内**根本不发请求**，改写送不到浏览器
        #    ⇒ 老板「重新发布到桌面，样式还是不对」的真凶（2026-12-01 实机定案）
        disable_cache = self._should_disable_cache(ctype, data_changed, orig_len)
        for k, v in rheaders:
            lk = k.lower()
            if lk in SKIP_RESP_HEADERS:
                continue
            if lk == "content-type":
                ctype = v
            if lk == "cache-control":
                if disable_cache:
                    v = self._sanitize_cache_control(v)
                    self._log("cache-control forced: %s" % v)
            # 🔴🔴🔴🔴 ETag / Last-Modified：内容被网关改写后，原 ETag 已经**失效**
            #    （它标识的是「改写前」的字节）⇒ 必须丢弃。
            #    否则浏览器拿旧 ETag 发 If-None-Match ⇒ 服务端回 304
            #    ⇒ 浏览器继续用**改写前**的旧内容 ⇒ 修复永远不生效。
            if disable_cache and lk in ("etag", "last-modified", "expires"):
                continue
            if lk == "location":
                v = self._rewrite_location(v)
            # 🔴🔴🔴 CSP 改写：摘掉 frame-ancestors（否则 iframe 被拒），
            #    其余 directives（default-src / img-src / script-src…）原样保留。
            if lk == "content-security-policy":
                v = _strip_frame_ancestors(v)
                if not v:
                    # 整条 CSP 只含 frame-ancestors → 摘干净后为空 → 整条丢掉
                    continue
            # 🔴🔴🔴 Link 头里的裸路径（Next.js 的 rel=preload）
            #    → 浏览器会直接用它发请求 → 少前缀 → 404
            if lk == "link":
                v = self._rewrite_link_header(v)
            # 🔴🔴🔴 Set-Cookie 的 Domain 属性必须剥掉。
            #    后端常回 `Domain=192.168.1.10` ⇒ 浏览器拒绝存到 NAS 真实域名下
            #    ⇒ 「登录成功，一刷新就掉登录」。
            #    只剥 Domain，其余属性（Path/HttpOnly/Secure/SameSite）原样保留。
            if lk == "set-cookie":
                v = _strip_cookie_domain(v)
            out.append(("%s: %s" % (k, v)).encode("latin1", "replace"))
        # 🔴🔴🔴 CORS 头补齐（兜底）：上游自己声明跨源时，页面内 AJAX 会被浏览器拦。
        #    仅当上游**没有**给 Access-Control-Allow-Origin 时才补（不覆盖上游的）。
        if not any(l.split(b":")[0].strip().lower()
                   == b"access-control-allow-origin" for l in out[1:]):
            req_origin = ""
            for k, v in (headers or {}).items():
                if k.lower() == "origin":
                    req_origin = v
                    break
            for ck, cv in _cors_headers(req_origin):
                out.append(("%s: %s" % (ck, cv)).encode("latin1", "replace"))
        # 后端压根没给 Cache-Control 时，也要补一条（否则浏览器按启发式缓存）
        if not any(l.split(b":")[0].strip().lower() == b"cache-control"
                   for l in out[1:]):
            if disable_cache:
                out.append(("Cache-Control: %s"
                            % self.CACHE_FORCE_NOCACHE).encode("latin1", "replace"))
        out.append(("Content-Length: %d" % len(data)).encode())
        out.append(b"Connection: close")
        out.append(b"")
        out.append(b"")
        # 🔴🔴🔴 访问日志要记**状态码 + 长度 + 缓存决策**。
        #    只记「METHOD path」看不出问题：
        #      · 200 但 Content-Type 是 text/html ⇒ SPA fallback（MIME 错误 → 白屏）
        #      · 长度 0 / 与原长不同 ⇒ 内容被改写过
        #      · nocache=1 ⇒ 缓存头已作废（修复生效）
        #    这些是定位「白屏 / 丢样式」的唯一直接证据。
        self._alog("%s %s -> %d len=%d orig=%d rew=%d cc=%s" % (
            method, path, status, len(data), orig_len,
            1 if data_changed else 0,
            "nocache" if disable_cache else "keep"))
        self.wfile.write(b"\r\n".join(out) + data)

    def log_message(self, fmt, *args):
        pass


class UnixHTTPServer(socketserver.ThreadingUnixStreamServer):
    allow_reuse_address = True
    daemon_threads = True

    # 🔴🔴🔴 listen backlog 必须放大（2026-11-26 实测踩坑）：
    #    socketserver 默认 request_queue_size = 5 → listen(5)。
    #    浏览器打开 SPA 会**一次性并发几十个资源请求**（OpenList 46 个）
    #    → backlog 溢出 → 内核拒绝/丢弃连接 → trim_http_cgi 连不上 socket
    #    → 对浏览器返回 **502 Bad Gateway**。
    #    实测：直连容器 200、经 unix socket 串行 200、20 并发直连容器 200，
    #          但浏览器 46 并发 → 502。根因就是 backlog=5。
    #    → 提到 256，足以覆盖单页最大并发资源数。
    request_queue_size = 256

    def get_request(self):
        req, _ = self.socket.accept()
        return req, ("unix", 0)

    def server_bind(self):
        # 残留 socket 文件会导致 bind 失败 → 先删
        try:
            os.unlink(self.server_address)
        except OSError:
            pass
        socketserver.ThreadingUnixStreamServer.server_bind(self)
        os.chmod(self.server_address, 0o666)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sock", required=True)
    ap.add_argument("--target", required=True, help="http://127.0.0.1:8888")
    ap.add_argument("--prefix", required=True, help="/app/pansou")
    ap.add_argument("--asset-version", default="",
                    help="资产版本号：给静态资源 URL 追加 ?v=<ver>，"
                         "让浏览器强制回源（绕过磁盘缓存里的旧改写版本）")
    ap.add_argument("--timeout", type=int, default=60)
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--access-log", default=None,
                    help="入站请求路径日志文件（排查用）")
    args = ap.parse_args()

    # 🔴🔴🔴 访问日志**默认开启**。
    #    原因：没有访问日志 ⇒ 实机只能看到「网关启动了/上游就绪」，
    #    看不到「老板点桌面图标时浏览器到底请求了哪些 URL」，
    #    定位「白屏 / 丢样式」只能靠猜（2026-12-01 实机取证踩到）。
    #    路径缺省落在 **socket 同目录**的 gw.access.log（与 gw.log 同级）。
    access_log = args.access_log
    if not access_log:
        # 🔴 缺省落点：**不要**放 target/（= @appcenter 目录），
        #    那是 appcenter 管的区域（可能被校验/清理）；
        #    要放 var/（= @appdata 目录，与 gw.log 同级）。
        sock_abs = os.path.abspath(args.sock)
        parts = sock_abs.split(os.sep)
        data_dir = None
        # 形如 /var/apps/<app>/target/<app>.sock ⇒ 找 /var/apps/<app>/var
        try:
            i = parts.index("var")
            if len(parts) > i + 3 and parts[i + 1] == "apps":
                data_dir = os.sep.join(parts[:i + 3]) + os.sep + "var"
        except ValueError:
            data_dir = None
        if not data_dir:
            data_dir = os.path.dirname(sock_abs)
        access_log = os.path.join(data_dir, "gw.access.log")

    u = urllib.parse.urlparse(args.target)
    host = u.hostname or "127.0.0.1"
    port = u.port or 80
    scheme = u.scheme or "http"

    ProxyHandler.target_host = host
    ProxyHandler.target_port = port
    ProxyHandler.target_scheme = scheme
    ProxyHandler.prefix = args.prefix.rstrip("/")
    ProxyHandler.asset_version = (args.asset_version or "").strip()
    ProxyHandler.timeout = args.timeout
    ProxyHandler.debug = args.debug
    ProxyHandler.access_log = access_log

    d = os.path.dirname(args.sock)
    if d:
        os.makedirs(d, exist_ok=True)

    srv = UnixHTTPServer(args.sock, ProxyHandler)

    def _bye(signum, frame):
        print("[gw] exit on signal %d" % signum, flush=True)
        try:
            os.unlink(args.sock)
        except OSError:
            pass
        sys.exit(0)

    signal.signal(signal.SIGTERM, _bye)
    signal.signal(signal.SIGINT, _bye)

    print("[gw] listening %s -> %s (%s)" % (args.sock, args.target, args.prefix), flush=True)
    try:
        srv.serve_forever(poll_interval=0.5)
    finally:
        try:
            os.unlink(args.sock)
        except OSError:
            pass


if __name__ == "__main__":
    main()
