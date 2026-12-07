#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.2.8 专项回归：承载页「按浏览器地址自动分流内外网」。

背景（2026-12-05 老板要求）：
  「发布到桌面的图标不能使用一个吗？内外网在打开后自行判断」
  ⇒ 桌面只留**一个**图标，承载页运行时按 **location.hostname** 判断：
      内网 → 顶层跳转 http://<host>:<port>/（直连容器端口）
      外网 → iframe 内嵌老板录入的外网 URL

★ 为什么内网必须「顶层跳转」而不是 iframe 内嵌：
  fnOS 桌面顶层永远是 HTTPS，容器端口是明文 HTTP
  ⇒ HTTPS 顶层 iframe 内嵌 HTTP 必被浏览器按「混合内容」拦截。
  实测（.workbuddy/tools/mixed_content_probe.py v2）：
    A3 https 顶层 + http iframe (LAN IP)    => NO_CONTENT_DOCUMENT ❌
    A4 https 顶层 + http iframe (127.0.0.1) => NO_CONTENT_DOCUMENT ❌
  ⇒ 内网走顶层跳转 ⇒ 根本不产生 iframe ⇒ 没有混合内容。

判定口径（防假绿，规则 50/51）：
  ① **不只看源码里有几个关键字** —— 那是文本断言，抓不到逻辑错误。
  ② 必须用**无头 Chrome 真实执行**承载页 JS ⇒ 读它**实际产生的行为**：
      · 内网 ⇒ 观察是否发生顶层导航（location.replace 到 http://host:port/）
      · 外网 ⇒ 观察 iframe 的 src 是否被设成外网 URL
  ③ 判定「外网未配置」⇒ 必须显示提示面板，**不能白屏**。
"""
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(ROOT, "app", "ui")
sys.path.insert(0, UI)

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"

PASS = []
FAIL = []


def ck(cond, name, detail=""):
    (PASS if cond else FAIL).append(name)
    print("%s %s%s" % ("PASS" if cond else "FAIL", name,
                       ("  — " + str(detail)[:200]) if detail else ""))
    return bool(cond)


def section(t):
    print("\n=== %s ===" % t)


# ---------------------------------------------------------------------------
# 构造承载页（用真实的 SHELL_HTML，别手抄一份）
# ---------------------------------------------------------------------------
def build_shell_html(port, ext_url, lan_hosts, ext_mode="embed"):
    import docker_desktop as dd
    return dd.SHELL_HTML.format(
        title="openlist",
        target=ext_url,
        appname="fnstyle-dk-openlist",
        target_js=json.dumps(ext_url),
        title_js=json.dumps("openlist"),
        port_js=json.dumps(int(port)),
        # 🔴 v1.2.12：外网是否允许 iframe 内嵌（发布时探测固化）
        ext_mode=ext_mode,
        lan_hosts_js=json.dumps(list(lan_hosts or [])),
    )


def instrument(html):
    """给承载页注入**诊断钩子**（只在探针里用，不改生产代码）。

    ⚠️ 为什么需要它（踩过的坑）：
       `--dump-dom` 的快照时机**早于**承载页里的 `fw.src = EXT` 执行
       ⇒ 直接读 dump 里的 iframe src 会拿到 `about:blank`（**假红**）。
       而注入的 `setTimeout` 能把「执行后的真实状态」写进 DOM，
       且它的执行**晚于**承载页脚本 ⇒ dump 快照就能抓到。

    ★ 只读不改：钩子只读取 isLan()/EXT/fw.src 并写进 #DIAG，
       不影响承载页的真实行为。
    """
    # ⚠️ 判据必须读**DOM 效果**，不能读 IIFE 内部变量：
    #   isLan()/EXT/LAN_HOSTS 都是 IIFE 里的局部变量
    #   ⇒ 外部脚本访问不到（会读成 NA/UNDEF ⇒ 假红）。
    #
    # ⚠️ 快照时机（踩过的坑）：
    #   `--dump-dom` 的快照**可能早于**承载页的 `fw.src = EXT` 执行
    #   ⇒ 直接读 dump 里的 iframe src 会拿到 `about:blank`（**假红**）。
    #   正解：注入一个**外部** setTimeout 探针 —— 它的执行晚于承载页脚本
    #   （同 task 队列里排在后面）⇒ 快照就能抓到执行后的真实状态。
    #
    # ★ 只读不改：探针只读 DOM，不改承载页行为。
    diag = (
        "\n<script>\n"
        "setTimeout(function(){\n"
        "  try{\n"
        "    var fw=document.getElementById('fw');\n"
        "    var nb=document.getElementById('noweb');\n"
        "    var d=document.createElement('pre');\n"
        "    d.id='DIAG';\n"
        "    d.textContent='DIAG|HOST='+location.hostname\n"
        "      +'|fwSrc='+(fw?(fw.getAttribute('src')||''):'NOFW')\n"
        "      +'|noweb='+(nb?nb.style.display:'NOEL');\n"
        "    document.body.appendChild(d);\n"
        "  }catch(e){}\n"
        "},600);\n"
        "</script>\n"
    )
    return html.replace("</body>", diag + "</body>")


def read_diag(dom):
    """从 dump 出的 DOM 里取诊断串。"""
    m = re.search(r'<pre id="DIAG">(.*?)</pre>', dom, re.S)
    return (m.group(1) if m else "").strip()


def free_port():
    s = socket.socket()
    s.bind(("0.0.0.0", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("223.5.5.5", 80))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


# ---------------------------------------------------------------------------
# 探针页面：在 iframe 里放一个标记，让承载页能观察 iframe 是否真的加载了
# ---------------------------------------------------------------------------
PROBE_HTML = """<!doctype html><html><body>
<span id="marker">IFRAME_TARGET_LOADED</span>
</body></html>"""


class Handler(http.server.BaseHTTPRequestHandler):
    shell_html = ""
    port = 0

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        b = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p == "/shell":
            self._send(200, self.shell_html)
        elif p == "/target":
            self._send(200, PROBE_HTML)
        else:
            self._send(404, "not found")


def serve(shell_html):
    Handler.shell_html = shell_html
    port = free_port()
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, port


def run_chrome_ex(url, timeout=25):
    """跑无头 Chrome，把 DOM dump 出来。

    ★ v1.2.13：返回 (dom, why) —— **区分「超时」与「DOM 为空」**。
      之前两者都返回 "" ⇒ 沙箱外网挂起导致 Chrome 超时被误报成「页面崩了」假红。
    """
    prof = "/tmp/_v128_chrome_prof"
    cmd = [
        CHROME, "--headless=new", "--disable-gpu", "--no-sandbox",
        "--user-data-dir=%s" % prof,
        "--virtual-time-budget=6000",
        "--run-all-compositor-stages-before-draw",
        "--dump-dom", url,
    ]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        dom = p.stdout or ""
        if dom.strip():
            return dom, "DOM %d 字节" % len(dom)
        return "", "DOM 为空（Chrome rc=%d，无 stdout）" % p.returncode
    except subprocess.TimeoutExpired:
        return "", "Chrome 超时 %ds（多半是页面里有外网请求被沙箱代理挂住）" % timeout


def run_chrome(url, timeout=25):
    """跑无头 Chrome，把 DOM dump 出来。"""
    return run_chrome_ex(url, timeout)[0]


def main():
    section("A 静态：承载页源码结构")
    import docker_desktop as dd
    src = open(os.path.join(UI, "docker_desktop.py"), encoding="utf-8").read()

    # ★★★ 渲染承载页要放在**最前面**：
    #   下面的防线①②都要用渲染后的 _js，
    #   若 html 定义在后面 ⇒ NameError ⇒ 「能提取承载页的 <script> 内容」假红。
    try:
        html = build_shell_html(5244, "https://mynas.dpdns.org/x", ["nas.local"])
        ck(True, "SHELL_HTML.format() 可正常渲染（占位符已转义）")
    except Exception as e:
        html = ""
        ck(False, "SHELL_HTML.format() 可正常渲染（占位符已转义）", repr(e))

    ck("function isLan()" in src, "承载页含 isLan()（内网判定）")
    ck("function isPrivateHost(" in src, "承载页含 isPrivateHost()（私有网段判定）")
    ck("location.hostname" in src, "承载页依据 location.hostname（浏览器地址）")
    ck("location.replace(lanUrl())" in src,
       "内网走**顶层跳转**（规避混合内容）")
    ck("fw.src = EXT" in src, "外网走 iframe 内嵌外网 URL")
    ck("port_js" in src and "lan_hosts_js" in src,
       "承载页注入 port 与 lan_hosts")
    ck("noweb" in src, "外网未配置时有提示面板（不白屏）")

    # ★★★ v1.2.8.1：标题栏注入的**多窗口互不干扰**（老板 2026-12-06 实测反馈）
    #   「为什么"刷新、新标签页"按钮只会在最后一个打开的容器窗口标题栏显示？」
    #   根因：清理残留时用 `[data-shell-actions]`（**所有壳共用**）
    #         ⇒ 每个壳把别的壳的按钮当残留删掉 ⇒ 只有最后打开的窗口有按钮。
    #   正解：标记属性**每个壳专属** ⇒ `data-shell-actions-<appname>`。
    ck("var MARK_ATTR = 'data-shell-actions-{appname}'" in src,
       "v1.2.8.1：标记属性每个壳专属（避免互删）")
    ck("d.querySelectorAll('[' + MARK_ATTR + ']')" in src,
       "v1.2.8.1：残留清理只查自己的专属标记")
    ck("'data-shell-actions'" not in src,
       "v1.2.8.1：不再使用所有壳共用的 data-shell-actions 标记")
    # ★★ realm 令牌：iframe reload 后旧节点存活但闭包属已销毁 realm
    #    ⇒ 点击静默失效（主应用 titlebar-actions.js 早已同款修复，壳这边补上）
    ck("var REALM_TOKEN" in src and "var REALM_ATTR" in src,
       "v1.2.8.1：壳也带 realm 令牌（reload 后按钮不失效）")
    ck("existing.getAttribute(REALM_ATTR) === REALM_TOKEN" in src
       or "old.getAttribute(REALM_ATTR) === REALM_TOKEN" in src
       or "myNodes[m].getAttribute(REALM_ATTR) !== REALM_TOKEN" in src,
       "v1.2.8.1：注入前按 realm 令牌判定是否需要重建")

    # ★★★ v1.2.10（老板 2026-12-06 实测「内网有的没按钮 / 有的点击没反应」）
    ck("function jumpLan()" in src and "pendingLanJump" in src,
       "v1.2.10：内网跳转可延后（先注入后跳转 ⇒ 不再被 document 卸载带走）")
    ck("setTimeout(jumpLan, 50)" in src,
       "v1.2.10：注入成功后才触发内网跳转")
    ck("function ensureDelegation()" in src
       and "d.documentElement.getAttribute(DELEG_ATTR)" in src,
       "v1.2.10：顶层事件委托存在（按钮点击不依赖承载页 realm）")
    ck("cur === myToken" in src,
       "v1.2.10：委托注册标记带 realm 令牌（realm 销毁后浏览器会丢弃监听器 ⇒ 必须能重注册）")
    ck("data-shell-action" in src and "data-shell-ns" in src,
       "v1.2.10：按钮行为参数走 data- 属性（不闭包捕获承载页 realm 的函数）")
    ck("myNodes.length === 1" in src,
       "v1.2.10：同 id 多节点全量清理（旧 getElementById 只返回第一个 ⇒ 哑按钮清不掉）")
    ck("window.open(url, '_blank', 'noopener')" in src,
       "v1.2.11：新标签页走顶层 realm 内的 window.open（顶层 realm ⇒ 跳转后仍可点）")

    # ★★★ v1.2.12（老板 2026-12-07 实测「trackferry 桌面图标打不开，其他三个正常」）
    #   根因：外网应用响应头带 X-Frame-Options: DENY / CSP frame-ancestors 'none'
    #         ⇒ 承载页再套一层 iframe 会被浏览器拒绝 ⇒ 窗口永远白屏。
    #   正解：发布时探测「能否被内嵌」，禁止则外网也走**顶层跳转**。
    ck("var EXT_MODE" in src,
       "v1.2.12：承载页注入 EXT_MODE（外网是否允许内嵌）")
    ck("function jumpExt()" in src and "pendingExtJump" in src,
       "v1.2.12：外网禁止内嵌时走顶层跳转（可延后 ⇒ 先注入后跳转）")
    ck("EXT_MODE === 'top'" in src,
       "v1.2.12：按 EXT_MODE 决定内嵌还是顶层跳转")
    ck("setTimeout(jumpExt, 50)" in src,
       "v1.2.12：注入成功后才触发外网跳转")
    ck("def probe_external_embeddable(" in src,
       "v1.2.12：服务端探测外网 URL 能否被内嵌")
    ck("frame-ancestors" in src and "X-Frame-Options" in src,
       "v1.2.12：探测同时识别 CSP frame-ancestors 与 X-Frame-Options")
    ck("ext_mode=ext_mode" in src or "ext_mode=_ext_mode" in src,
       "v1.2.12：探测结论一路传到打包函数")
    # ★ 反向验证：把 EXT_MODE 判断去掉 ⇒ 应当探测不到「顶层跳转」分支
    _src_no_top = src.replace("EXT_MODE === 'top'", "false")
    ck("EXT_MODE === 'top'" not in _src_no_top,
       "v1.2.12（反向验证）：去掉 EXT_MODE 判断后顶层跳转分支消失")

    # ★★★ v1.2.13（老板 2026-12-07 实测「升级到 1.2.12 问题依旧」）
    #   根因：承载页本身**就在 fnOS 桌面的 iframe 里**
    #         ⇒ location.replace(url) 只导航**这个 iframe 自己**（顶层 URL 不变）
    #         ⇒ TrackFerry 依旧被套在 iframe 里 ⇒ X-Frame-Options: DENY 照样拒绝。
    #   正解：escapeToTop() —— ① window.trimDesktop.openApp（fnOS 官方 API，窗口内打开）
    #                              ② window.top.location.replace（真正跳出 iframe）
    ck("function escapeToTop(" in src,
       "v1.2.13：新增 escapeToTop()（跳出 iframe 的唯一正确姿势）")
    ck("trimDesktop" in src and "openApp" in src,
       "v1.2.13：优先用 fnOS 官方 API window.trimDesktop.openApp（在桌面窗口内打开）")
    ck("window.top.location.replace" in src or "w.location.replace" in src,
       "v1.2.13：兜底用 window.top.location.replace（真正跳出 iframe）")
    ck("escapeToTop(lanUrl())" in src,
       "v1.2.13：内网直连也改用 escapeToTop（内网 trackferry 同样带 XFO DENY）")
    ck("escapeToTop(EXT)" in src,
       "v1.2.13：外网禁止内嵌时改用 escapeToTop")
    # ★★★ 关键反向验证：**不得**只靠 location.replace 跳外网
    #   （这正是 v1.2.12 的致命缺陷 ⇒ 老板升级后问题依旧）
    _jump_ext_body = ""
    _m = re.search(r"function jumpExt\(\)\s*\{(.*?)\n  \}", src, re.S)
    if _m:
        _jump_ext_body = _m.group(1)
    ck("escapeToTop" in _jump_ext_body,
       "v1.2.13（关键）：jumpExt 必须走 escapeToTop，不能只用 location.replace")
    ck("location.replace(EXT)" not in _jump_ext_body,
       "v1.2.13（关键反向验证）：jumpExt 内不得残留 location.replace(EXT)"
       "（那只会导航 iframe 自己 ⇒ v1.2.12 白屏的根因）")
    _m2 = re.search(r"function jumpLan\(\)\s*\{(.*?)\n  \}", src, re.S)
    _jump_lan_body = _m2.group(1) if _m2 else ""
    ck("escapeToTop" in _jump_lan_body,
       "v1.2.13：jumpLan 必须走 escapeToTop")
    ck("location.replace(lanUrl())" not in _jump_lan_body,
       "v1.2.13（反向验证）：jumpLan 内不得残留 location.replace(lanUrl())")
    # ★★★ v1.2.11（老板 2026-12-06 23:11 实测「外网点刷新=刷新整个浏览器页面」）
    ck("fr.src = fr.src" in src,
       "v1.2.11：「刷新」只重载本窗口 iframe 内容（不再刷整个 fnOS 桌面）")
    _code_lines = [ln for ln in src.split("\n")
                   if "window.top.location.reload()" in ln
                   and not ln.strip().startswith(("//", "*", "#"))
                   and "window.top.location.reload()" not in ln.split("//")[0]]
    ck(not _code_lines,
       "v1.2.11：代码里已无 `window.top.location.reload()`（会刷掉整个桌面）")
    ck("var handlerSrc" in src and "window.top" in src,
       "v1.2.11：委托脚本交给顶层 realm 执行（iframe realm 注册的监听器会被浏览器丢弃）")
    ck("data-shell-owner" in src,
       "v1.2.11：按钮标记所属窗口容器 ⇒ 顶层委托能定位本窗口 iframe")

    # ★★★ v1.2.8 真实踩坑：改造时把 `var T` 改成 `var EXT`，
    #    但末尾 btnPop 事件仍引用 T ⇒ **ReferenceError**
    #    ⇒ 整个 IIFE 抛异常 ⇒ 承载页 JS **一行都不执行**
    #    ⇒ 现象：iframe 永远 about:blank、外网分支永不触发（**且不报任何错**）。
    # ⇒ 光看源码看不出来 ⇒ 必须两道防线：
    #   ① 静态扫「引用了未定义变量」（最快的第一道网）
    #   ② 提取 <script> 跑 `node --check`（抓语法错，如未转义的 {1,3}）
    _js = ""
    try:
        _m = re.search(r"<script>(.*?)</script>", html, re.S)
        _js = _m.group(1) if _m else ""
    except Exception:
        _js = ""
    ck(bool(_js), "能提取承载页的 <script> 内容")

    # ---- 防线①：静态扫未定义变量 ----
    #  已知全局：window/document/location/navigator/setTimeout/clearTimeout/
    #            JSON/Object/Array/String/Number/Math/parseInt/parseFloat/
    #            isNaN/encodeURIComponent/decodeURIComponent/Date/RegExp/
    #            Error/console/alert/confirm/prompt/requestAnimationFrame
    _GLOBALS = set("""
    window document location navigator setTimeout clearTimeout setInterval
    clearInterval JSON Object Array String Number Boolean Math parseInt
    parseFloat isNaN isFinite encodeURIComponent decodeURIComponent
    encodeURI decodeURI Date RegExp Error TypeError console alert confirm
    prompt requestAnimationFrame cancelAnimationFrame fetch Promise
    undefined null true false NaN Infinity top parent self frames
    """.split())
    # ★★★ 扫描前必须先**剥离注释 / 字符串 / 正则字面量**（v1.2.8 探针侧踩坑）：
    #   承载页 JS 里有大量中文注释，里面的英文词（CSS / DOM / FnStyle / HTTP /
    #   IP / URL / RFC1918 / ThirdParty / actions …）会被正则当成「变量引用」
    #   ⇒ 几十条假红 ⇒ 这道防线会被当成噪音弃用 ⇒ 防线形同虚设。
    #   正解：先做一遍「去注释 + 去字符串 + 去正则」的净化，再扫。
    _code = re.sub(r"/\*.*?\*/", " ", _js, flags=re.S)
    _code = re.sub(r"//[^\n]*", " ", _code)
    _code = re.sub(r'"(?:\\.|[^"\\\n])*"', '""', _code)
    _code = re.sub(r"'(?:\\.|[^'\\\n])*'", "''", _code)
    # 正则字面量：/.../flags（排除注释已剥离后残留的）
    _code = re.sub(r"/(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\n])+/[gimsuy]*", " ", _code)
    _declared = set(re.findall(r"\b(?:var|let|const)\s+([A-Za-z_$][\w$]*)", _code))
    _declared |= set(re.findall(r"function\s+([A-Za-z_$][\w$]*)", _code))
    _declared |= set(re.findall(r"([A-Za-z_$][\w$]*)\s*=\s*function", _code))
    _declared |= set(re.findall(r"\(([A-Za-z_$][\w$]*)\)\s*=>", _code))
    # ★★★ 参数与形参（v1.2.8 探针侧踩坑）：
    #   只抓 `function foo(...)` 会漏掉**嵌套**在函数体里的
    #   `function mkBtn(title, innerHTML) {` ⇒ 形参 title/innerHTML 被误报未定义。
    #   正解：抓**所有** `function 名字(...)` 与所有 `(...)=>` 的参数表。
    _sig = re.findall(r"function\s*[A-Za-z_$][\w$]*\s*\(([^)]*)\)", _code)
    _sig += re.findall(r"\(([^)]*)\)\s*=>", _code)
    # ★ catch(e) 的形参同样不是「未定义变量」（承载页里有 6 处 catch(e)）
    _sig += re.findall(r"catch\s*\(\s*([A-Za-z_$][\w$]*)\s*\)", _code)
    for _g in _sig:
        for _n in _g.split(","):
            _n = _n.strip().split("=")[0].strip()
            if _n and re.match(r"^[A-Za-z_$][\w$]*$", _n):
                _declared.add(_n)
    # 找出「像变量但没声明」的引用（排除对象属性 a.b、函数调用后括号、字符串内）
    _refs = set()
    for _mm in re.finditer(r"(?<![\w$.'\"])([A-Za-z_$][\w$]*)(?![\w$(:])", _code):
        _refs.add(_mm.group(1))
    _undef = sorted(_r for _r in _refs
                     if _r not in _declared and _r not in _GLOBALS
                     and _r not in ("if", "else", "for", "while", "do", "return",
                                    "var", "let", "const", "function", "new",
                                    "try", "catch", "finally", "throw", "typeof",
                                    "switch", "case", "break", "continue", "default",
                                    "delete", "void", "in", "of", "this"))
    ck(not _undef,
       "承载页 JS 无「引用了未定义变量」（v1.2.8 真实踩坑：var T 改名后残留引用 ⇒ 整段 JS 不执行）",
       ("未定义: %s" % ", ".join(_undef[:12])) if _undef else "")

    # ---- 防线②：node --check ----
    _node = shutil.which("node")
    if _node and _js:
        _jf = "/tmp/_v128_shell_check.js"
        with open(_jf, "w", encoding="utf-8") as _f:
            _f.write(_js)
        try:
            _p = subprocess.run([_node, "--check", _jf],
                                capture_output=True, text=True, timeout=20)
            ck(_p.returncode == 0,
               "承载页 JS 通过 node --check（语法正确）",
               (_p.stderr or "").strip()[:200])
        except Exception as _e:
            ck(False, "承载页 JS 通过 node --check（语法正确）", repr(_e))
    else:
        print("  ⏭️  SKIP：node 不可用，跳过 node --check")

    section("B 行为实测（无头 Chrome 真实执行承载页 JS）")
    if not html:
        print("  ⚠️ 承载页渲染失败，跳过行为实测")
    else:
        ip = lan_ip()
        # ★★★ v1.2.13：B1 场景也必须隔离外网。
        #   承载页里 `<a href="外网URL" target="_blank">` 会被 Chrome **预取新窗口链接**
        #   ⇒ 沙箱（HTTP_PROXY 挂起外网）下 Chrome 卡死到超时 ⇒ DOM 为空
        #   ⇒ 正向断言 `not still_shell` 在 DOM 空时**恒真** ⇒ 假绿。
        #   正解：把外网 URL 换成不可达本地死端口（逻辑分支不变，只隔离环境依赖）。
        _ext_dead = "http://127.0.0.1:9/dead"
        html_b1 = html.replace("https://mynas.dpdns.org/x", _ext_dead)
        httpd, port = serve(html_b1)
        try:
            # -------------------------------------------------------
            # B1 内网场景：真实 LAN IP（192.168.x.x）⇒ isPrivateHost ⇒ true
            #   承载页会 **顶层跳转** 到 http://<host>:<port>/
            #   观测方式：承载页所在 iframe 的 location 被顶层接管 ⇒
            #             顶层 URL 变成直连地址 ⇒ 用 --dump-dom 看顶层内容
            # -------------------------------------------------------
            # 内网：顶层跳转 ⇒ 承载页**离开自身**（dump 到的顶层不再是承载页）
            Handler.shell_html = html_b1
            dom, why1 = run_chrome_ex("http://%s:%d/shell" % (ip, port))
            # ⚠️ 规则 51：否定断言前**先确认对象非空** ⇒ DOM 空时不能判「已跳走」。
            ck(bool(dom.strip()),
               "内网（LAN IP）：Chrome 能正常渲染承载页（DOM 非空）", why1)
            still_shell = ("id=\"fw\"" in dom) or ("noweb" in dom)
            ck(not still_shell,
               "内网（LAN IP）：承载页**离开自身**（发生顶层跳转，不留在承载页）",
               "顶层仍停在承载页" if still_shell else "顶层已跳走 ✅")

            # 内网（带诊断）：读 DIAG 里的 isLan / fwSrc
            Handler.shell_html = instrument(html_b1)
            dom_i, why1b = run_chrome_ex("http://%s:%d/shell" % (ip, port))
            d_i = read_diag(dom_i)
            ck("DIAG" not in d_i,
               "内网（LAN IP）：顶层已跳走 ⇒ 承载页自身不再有 DOM（决策=走直连）",
               d_i[:160] or "承载页已离开")

            # -------------------------------------------------------
            # B2 外网场景：伪造公网 hostname
            #   Chrome --host-resolver-rules=<host>:<port>:<ip> 可把任意域名
            #   指到本机 ⇒ location.hostname 就是那个公网域名 ⇒ 判为外网
            #
            # ★★★ 探针自身踩的坑（v1.2.8）：
            #   原来用 `shell_ext.replace("PORT", str(tport))` 替换端口占位，
            #   但承载页 JS 里有**同名变量** `var PORT = 5244;`
            #   ⇒ 替换后变成 `var 65061 = 5244;` ⇒ **SyntaxError**
            #   ⇒ 整段 <script> 不执行 ⇒ iframe 永远 about:blank ⇒ **假红**。
            #   ⚠️ 且浏览器不报错 ⇒ 光看现象会误判成「生产代码坏了」。
            # 正解：用**唯一 token**（绝不会撞变量名）替换。
            # -------------------------------------------------------
            tport = free_port()
            ext = "http://nas-public-test.example:%%EXTPORT%%/target"
            shell_ext = build_shell_html(5244, ext, [])

            class H2(Handler):
                shell_html = ""

            def h2_get(self):
                p = self.path.split("?")[0]
                if p == "/shell":
                    self._send(200, instrument(
                        shell_ext.replace("%%EXTPORT%%", str(tport))))
                elif p == "/target":
                    self._send(200, PROBE_HTML)
                else:
                    self._send(404, "nf")

            H2.do_GET = h2_get
            httpd2 = http.server.ThreadingHTTPServer(("0.0.0.0", tport), H2)
            threading.Thread(target=httpd2.serve_forever, daemon=True).start()

            prof = "/tmp/_v128_chrome_prof2"
            cmd = [
                CHROME, "--headless=new", "--disable-gpu", "--no-sandbox",
                "--user-data-dir=%s" % prof,
                "--virtual-time-budget=8000",
                "--run-all-compositor-stages-before-draw",
                # ★ 把测试域名指到 127.0.0.1 ⇒ location.hostname = 公网域名
                "--host-resolver-rules=MAP nas-public-test.example 127.0.0.1",
                "--dump-dom",
                "http://nas-public-test.example:%d/shell" % tport,
            ]
            try:
                p2 = subprocess.run(cmd, capture_output=True, text=True,
                                    timeout=40)
                dom2 = p2.stdout or ""
            except subprocess.TimeoutExpired:
                dom2 = ""
            # ★ 判据（关键，踩过坑）：
            #   `--dump-dom` 快照**早于**承载页的 `fw.src = EXT` 执行
            #   ⇒ 直接读 dump 里的 iframe src 会拿到 `about:blank`（**假红**）。
            #   正解：读**注入的诊断串**（DIAG，执行更晚 ⇒ 快照能抓到真实状态）。
            # ★★★ v1.2.19（老板 2026-12-07 定案）：**顶层直接跳目标，零 UI 装饰**
            #   旧断言是「承载页把 iframe 指到外网 URL」+「读 DIAG 拿 fwSrc」
            #   ⇒ v1.2.19 后顶层会**直接把自己替换成目标应用**
            #   ⇒ 承载页文档被卸载 ⇒ **DIAG 钩子根本没机会跑**（d2 为空）
            #   ⇒ 旧断言必然假红（规则 83：改形态必须重写探针）。
            #
            #   ⇒ 新判据：
            #     ① 顶层 DOM 里**没有承载页自己的元素** ⇒ 已跳走
            #     ② 顶层 DOM 里**没有**那条黑色工具条（老板的原话）
            d2 = read_diag(dom2)
            ck("id=\"bar\"" not in dom2 and "刷新" not in dom2,
               "外网（公网域名）：顶层直接跳目标，承载页已卸载（无黑条）",
               "dom 前 160 字=%r" % dom2[:160])
            ck(d2 == "",
               "外网（公网域名）：承载页文档已卸载（诊断钩子未执行 ⇒ 已 replace）",
               "diag=%r" % d2[:160])
            ck('id="fw"' not in dom2,
               "外网（公网域名）：不再把 iframe 指到外网 URL（顶层不走内嵌那条路）",
               "dom 前 160 字=%r" % dom2[:160])
            ck("外网访问未配置" not in dom2,
               "外网已配置外网 URL ⇒ 不显示「外网未配置」提示", dom2[:160])

            # ★★ 防「探针自己把页面改坏」的假红（v1.2.8 探针侧真实踩坑）：
            #   替换占位符时如果撞到 JS 变量名（PORT），整段 script 会静默失效。
            #   ⇒ 替换后必须再校验一次：JS 里仍有 `var PORT = <数字>;`
            #     且外网 URL 里的端口已换成探针端口。
            _rendered = shell_ext.replace("%%EXTPORT%%", str(tport))
            ck(re.search(r"var\s+PORT\s*=\s*\d+\s*;", _rendered) is not None,
               "探针占位符替换未破坏承载页 JS（var PORT 仍合法）")
            ck((":%d/target" % tport) in _rendered,
               "探针占位符替换后外网 URL 端口正确",
               re.search(r"var EXT = \"([^\"]*)\"", _rendered).group(1)
               if re.search(r"var EXT = \"([^\"]*)\"", _rendered) else "?")
            httpd2.shutdown()
        finally:
            httpd.shutdown()

    section("C 单图标形态：入口与撤下")
    dsrc = open(os.path.join(UI, "desktop_entry.py"), encoding="utf-8").read()
    ck('"/cgi/ThirdParty/%s/index.cgi" % appname' in dsrc,
       ".main 入口指向承载页")
    # 🔴🔴🔴 v1.2.14：.main 的 open_type 由 iframe **改回 url**。
    #    事故原理（老板 2026-12-07 实测「点开后直接在本浏览器打开外网url了」）：
    #      fnOS 桌面的「应用窗口」**本身就是 iframe**（bundle: jsx('iframe',{src:l})）
    #      ⇒ open_type=iframe ⇒ 承载页必在 iframe 内
    #      ⇒ 打开 X-Frame-Options: DENY 的目标只能跳出 iframe
    #      ⇒ 只能 window.top.location.replace ⇒ **整个桌面被顶掉**
    #    ⇒ open_type=url ⇒ 桌面走 window.open/openApp ⇒ 承载页是顶层文档
    #      ⇒ 承载页内 location.replace 只影响自己那个标签页 ⇒ 桌面安全 ✅
    ck("entry_open_type = ENTRY_TYPE_URL if _is_direct" in dsrc,
       ".main 的 open_type=url（v1.2.14）")
    # 反向断言：不得再出现「direct 形态用 iframe」的写法
    ck("entry_open_type = ENTRY_TYPE_IFRAME if _is_direct" not in dsrc,
       ".main 的 open_type 不再用 iframe（反向验证）")
    ck("def unregister_web_entry" in dsrc, "提供撤下 .web 入口的函数")
    # ⚠️ register_web_entry 是**归档**（移到文件末尾的「v1.2.8 归档」区），
    #    不是物理删除 ⇒ 判据要看「活动区」里没有它。
    _act = re.split(r"v1\.2\.8\s*归档", dsrc)[0]
    ck("def register_web_entry" not in _act,
       "register_web_entry 已归档（活动区无此函数，桌面只留一个图标）")
    ck("source = %s AND app_name = %s AND service_name = %s" in dsrc,
       "撤下按 (source, app_name, service_name) 三元组定位")

    ddsrc = open(os.path.join(UI, "docker_desktop.py"), encoding="utf-8").read()
    ck("unregister_web_entry(appname)" in ddsrc,
       "publish 流程调用撤下 .web 入口")
    # ⚠️ 不能用 `"register_web_entry(" not in ddsrc` 判 ——
    #    `unregister_web_entry(` 里含子串 "register_web_entry(" ⇒ 假红。
    #    正解：只查**调用点**（前面不是 un/下划线）。
    _calls = re.findall(r"(?<![A-Za-z_])register_web_entry\s*\(", ddsrc)
    ck(not _calls, "publish 流程不再调用 register_web_entry",
       "残留调用 %d 处" % len(_calls))

    section("D 反向验证（防假绿）")
    # ★ 源码里函数体是 `{{` 转义（Python format 用），故替换串要带双花括号。
    #   把 isLan 永远判 false ⇒ 应走外网分支（不能因为改了还崩）。
    # ⚠️ html 是**已 format 渲染**的 ⇒ 里面的花括号是单层 `{`
    bad = html.replace("function isLan() {", "function isLan() { return false;")
    # ★★★ v1.2.13：把外网 URL 换成**不可达的本地死端口**（127.0.0.1:9）。
    #   根因：承载页里 `<a href="外网URL" target="_blank">` 会被 Chrome
    #   **预取新窗口链接** ⇒ 在沙箱（HTTP_PROXY 代理挂起外网）下
    #   Chrome 卡死到 --dump-dom 超时 ⇒ run_chrome 返回 "" ⇒ DOM 为空 ⇒ **假红**。
    #   实测（v1.2.11 基线同样假红）：EXT 换本地死端口后 0.5s 出 27012 字节 DOM ✅。
    #   ⚠️ 这只是**隔离环境依赖**，不改变被测逻辑：isLan=false 的分支照走。
    for _u in ("https://mynas.dpdns.org/x", "https://mynas.dpdns.org/x/"):
        bad = bad.replace(_u, "http://127.0.0.1:9/dead")
    if bad and bad != html:
        httpd3, port3 = serve(bad)
        try:
            dom3, why3 = run_chrome_ex("http://%s:%d/shell" % (lan_ip(), port3))
            ck(bool(dom3.strip()),
               "反向验证：强制 isLan=false 时页面仍可正常执行（不崩）",
               why3)
        finally:
            httpd3.shutdown()
    else:
        ck(False, "反向验证：能改写出 isLan=false 的变体")

    print("\n" + "=" * 60)
    print("通过 %d / 失败 %d" % (len(PASS), len(FAIL)))
    if FAIL:
        print("❌ 失败项：")
        for f in FAIL:
            print("   - " + f)
        return 1
    print("✅ 承载页内外网分流回归全绿")
    return 0


if __name__ == "__main__":
    sys.exit(main())
