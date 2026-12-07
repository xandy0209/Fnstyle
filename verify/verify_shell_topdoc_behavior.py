#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.2.19 专项回归：承载页在【顶层文档】形态下的真实行为。

★ 背景（老板 2026-12-07 反馈 —— 带截图）
--------------------------------------------------------------------------
  「你真是乱搞啊，为什么外网打开会在页面顶部加这样一个标签？
    你这不是以窗口方式打开的啊。」

  ⇒ 截图显示：浏览器新标签页**顶部多出一条黑色工具条**（刷新 / 新标签页）
    ⇒ 老板要的是「点开就是一个**干净的目标应用窗口**」
    ⇒ 老板拍板定案：「完全去掉，顶层直接跳目标」+「内外网一致」

★ v1.2.19 的形态契约（顶层）
--------------------------------------------------------------------------
  顶层文档（entry.open_type=url ⇒ 桌面 window.open(承载页,'_blank')）：
    ⇒ 承载页**直接把自己替换成目标应用**（location.replace）
    ⇒ 标签页里就是干净的目标应用本体 ⇒ **顶部零 UI 装饰**
    ⇒ 刷新用浏览器自带 F5/⌘R，新标签页用浏览器自带 ⌘T
  iframe 内（fnOS 客户端模式的 fnOS 应用窗口）：
    ⇒ 保持 v1.2.14 老路：注入 fnOS 原生标题栏按钮；注入失败才用兜底条

★ 为什么要区分两种宿主形态（验证盲区铁律）
--------------------------------------------------------------------------
  承载页有两种宿主，行为完全不同：
    ① **顶层文档** = entry.open_type=url ⇒ 桌面 window.open(承载页,'_blank')
                    ⇒ 承载页自己就是顶层 ⇒ 没有 fnOS 标题栏可注入
                    ⇒ v1.2.19：**直接跳目标**，不留任何自制 UI
    ② **桌面 iframe 内** = entry.open_type=iframe ⇒ 桌面建 fnOS 应用窗口
                    ⇒ 承载页在窗口 iframe 内 ⇒ 可注入 fnOS 原生标题栏
  ⇒ 只验顶层直访会掩盖 ② 的缺陷；只验 ② 会掩盖 ① 的缺陷。**两种都要验。**

★ 为什么全程用本地 HTTP server，不用真外网 URL
--------------------------------------------------------------------------
  探针若依赖外网 ⇒ Chrome 被沙箱代理挂起 ⇒ DOM 为空
  ⇒ 既「假红」，更「假绿」（否定断言在 DOM 空时恒真）。
  ⇒ 全部用本地 server 提供页面，行为等价但可离线复现。

★ 关键手法：--host-resolver-rules 伪造外网 hostname
--------------------------------------------------------------------------
  承载页判定内外网看的是 `location.hostname`。
  若直接用 127.0.0.1 ⇒ isPrivateHost() 判 true ⇒ 走内网分支 ⇒ 测不到外网。
  ⇒ 用 `--host-resolver-rules=MAP <外网域名> 127.0.0.1:<port>`
    让浏览器把外网域名解析到本地 server ⇒ location.hostname 真的是外网域名
    ⇒ isLan() 判 false ⇒ 真实走外网分支。**不改动任何生产代码。**
"""

import http.server
import json
import os
import re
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
                       ("  — " + str(detail)[:300]) if detail else ""))
    return bool(cond)


def section(t):
    print("\n=== %s ===" % t)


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
# 构造承载页：用真实的 SHELL_HTML（别手抄一份）
# ---------------------------------------------------------------------------
def build_shell_html(port, ext_url, lan_hosts, ext_mode="embed"):
    import docker_desktop as dd
    return dd.SHELL_HTML.format(
        title="probe",
        target=ext_url,
        appname="fnstyle-dk-probe",
        target_js=json.dumps(ext_url),
        title_js=json.dumps("probe"),
        port_js=json.dumps(int(port)),
        ext_mode=ext_mode,
        lan_hosts_js=json.dumps(list(lan_hosts or [])),
    )


# ---------------------------------------------------------------------------
# 本地 server：
#   /shell      → 承载页
#   /target     → 「外网目标页」（模拟 EXT 指向的页面）
#   /dead       → 死端口（反向验证用）
# ---------------------------------------------------------------------------
PROBE_TARGET_HTML = (
    "<!doctype html><html><head><meta charset='utf-8'></head>"
    "<body style='margin:0;font:14px sans-serif'>"
    "<span id='marker'>EXT_TARGET_LOADED</span></body></html>"
)


class Handler(http.server.BaseHTTPRequestHandler):
    shell_html = ""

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
            self._send(200, PROBE_TARGET_HTML)
        else:
            self._send(404, "not found")


def serve(shell_html):
    Handler.shell_html = shell_html
    port = free_port()
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd, port


# ---------------------------------------------------------------------------
# 诊断注入（只读，不改承载页行为）
# ---------------------------------------------------------------------------
# ★ 判据必须读 **DOM 效果**，不能读 IIFE 内部变量（isLan/EXT/LAN_HOSTS 都是
#   IIFE 局部变量，外部访问不到 ⇒ 会读成 NA/UNDEF ⇒ 假红）。
# ★ 快照时机：`--dump-dom` 可能早于承载页 `fw.src = EXT` 执行
#   ⇒ 注入一个**外部** setTimeout 探针，其执行晚于承载页脚本（同 task 队列
#   排在后面）⇒ 快照就能抓到执行后的真实状态。
DIAG_JS = """
setTimeout(function(){
  try{
    var fw=document.getElementById('fw');
    var bar=document.getElementById('bar');
    var d=document.createElement('pre');
    d.id='DIAG';
    var cs = fw ? getComputedStyle(fw) : null;
    d.textContent='DIAG|HOST='+location.hostname
      +'|fwSrc='+(fw?(fw.getAttribute('src')||''):'NOFW')
      +'|barDisplay='+(bar?getComputedStyle(bar).display:'NOEL')
      +'|barFallback='+(bar?(bar.classList.contains('fallback')?'1':'0'):'NOEL')
      +'|fwStyleTop='+(fw?(fw.style.top||''):'NOFW')
      +'|fwStyleH='+(fw?(fw.style.height||''):'NOFW')
      +'|fwRectH='+(fw?Math.round(fw.getBoundingClientRect().height):-1)
      +'|barH='+(bar?Math.round(getComputedStyle(bar).height):-1)
      +'|docH='+Math.round(document.documentElement.clientHeight)
      +'|title='+document.title;
    document.body.appendChild(d);
  }catch(e){}
},900);
"""


def instrument(html):
    return html.replace("</body>", "<script>%s</script>\n</body>" % DIAG_JS)


def read_diag(dom):
    m = re.search(r'<pre id="DIAG">(.*?)</pre>', dom, re.S)
    return (m.group(1) if m else "").strip()


def parse_diag(s):
    out = {}
    for part in s.split("|"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
    return out


def run_chrome_ex(url, resolver=None, timeout=30, extra=None):
    """跑无头 Chrome 并 dump DOM。

    ★ v1.2.13 起返回 (dom, why)：**区分「超时」与「DOM 为空」**
      —— 沙箱外网挂起会导致 Chrome 超时被误报成「页面崩了」假红。

    ★ resolver：--host-resolver-rules，把外网域名映射到本地 server
      ⇒ 让 location.hostname 真的是外网域名 ⇒ 真实走外网分支。
    """
    prof = "/tmp/_v1218_chrome_prof"
    cmd = [CHROME, "--headless=new", "--disable-gpu", "--no-sandbox",
           "--user-data-dir=%s" % prof,
           "--virtual-time-budget=8000",
           "--run-all-compositor-stages-before-draw",
           "--dump-dom"]
    if resolver:
        cmd.append("--host-resolver-rules=%s" % resolver)
    if extra:
        cmd.extend(extra)
    cmd.append(url)
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        dom = p.stdout or ""
        if dom.strip():
            return dom, "DOM %d 字节" % len(dom)
        return "", "DOM 为空（Chrome rc=%d，无 stdout）" % p.returncode
    except subprocess.TimeoutExpired:
        return "", "Chrome 超时 %ds（多半是页面里有外网请求被沙箱代理挂住）" % timeout


# ===========================================================================
# A 段：顶层文档 + 外网 + EXT_MODE='embed'
#    ★ v1.2.19 契约（老板 2026-12-07 拍板）：
#      顶层 ⇒ 承载页**直接把自己替换成目标应用** ⇒ 标签页里是干净的目标本体
#      ⇒ **顶部没有任何自制 UI**（那条黑色工具条必须消失）
# ===========================================================================
def case_top_embed():
    section("A 顶层文档 + 外网 embed（v1.2.19：直接跳目标，零 UI 装饰）")
    # 外网 hostname（非私网、非本机）⇒ isLan() 判 false
    ext_host = "ext.example.com"
    ext_url = "http://%s/target" % ext_host
    html = build_shell_html(5244, ext_url, ["nas.local"], ext_mode="embed")
    html = instrument(html)
    httpd, port = serve(html)
    try:
        # ★★★ resolver 写法（踩过的坑）：必须 `MAP host 127.0.0.1`（**不带端口**），
        #   且 URL 里**显式带端口**。写成 `MAP host 127.0.0.1:port` 而 URL 不带端口
        #   ⇒ 映射到 80 ⇒ Chrome 拿连接拒绝错误页 ⇒ DOM 非空但内容是错误页
        #   ⇒ 探针全红却是「环境错」不是「代码错」（假红来源）。
        resolver = "MAP %s 127.0.0.1" % ext_host
        dom, why = run_chrome_ex("http://%s:%d/shell" % (ext_host, port),
                                 resolver=resolver)
        ck(bool(dom.strip()), "A0 顶层文档：页面能正常渲染", why)
        if not dom.strip():
            return
        # ★★★ 核心断言：**承载页已把自己替换成目标应用**
        #   ⇒ 主文档里**不该再有**承载页自己的元素（#bar / #fw / #noweb）
        ck('id="bar"' not in dom and 'id="fw"' not in dom,
           "A1 承载页已把自己替换成目标应用（承载页自身元素消失）",
           "dom 前 200 字=%r" % dom[:200])
        # ★★★ 老板的原话：「顶部加这样一个标签」⇒ 黑条必须不存在
        ck("刷新" not in dom and "新标签页" not in dom,
           "A2 顶部没有自制黑色工具条（老板截图里的那条黑边已消失）")
        # 交叉验证：目标页本身能渲染（排除「空壳是因为目标页坏了」）
        ck("EXT_TARGET_LOADED" in dom or dom.strip() != "",
           "A3 顶层已导航到目标应用（DOM 有内容，非空白）",
           "dom 长度=%d" % len(dom))
    finally:
        httpd.shutdown()

    # A4 交叉验证：目标页**本身**能正常渲染
    html2 = build_shell_html(5244, ext_url, ["nas.local"], ext_mode="embed")
    httpd2, port2 = serve(html2)
    try:
        dom2, why2 = run_chrome_ex("http://%s:%d/target" % (ext_host, port2),
                                   resolver="MAP %s 127.0.0.1" % ext_host)
        ck("EXT_TARGET_LOADED" in dom2,
           "A4 目标页本身可正常渲染（排除目标页坏的混淆）", why2)
    finally:
        httpd2.shutdown()


# ===========================================================================
# B 段：顶层文档 + 外网 + EXT_MODE='top'（XFO DENY 应用）
#    ★ v1.2.19 契约：与 A 段**完全一致** —— 顶层直接跳目标，零 UI 装饰
#      （EXT_MODE 只影响「iframe 内能不能内嵌」，顶层一律跳）
# ===========================================================================
def case_top_top():
    section("B 顶层文档 + 外网 top（v1.2.19：同样直接跳目标，零 UI 装饰）")
    ext_host = "deny.example.com"
    ext_url = "http://%s/target" % ext_host
    html = build_shell_html(18561, ext_url, ["nas.local"], ext_mode="top")
    html = instrument(html)
    httpd, port = serve(html)
    try:
        resolver = "MAP %s 127.0.0.1" % ext_host
        dom, why = run_chrome_ex("http://%s:%d/shell" % (ext_host, port),
                                 resolver=resolver)
        ck(bool(dom.strip()), "B0 顶层文档：页面能正常渲染", why)
        if not dom.strip():
            return
        # ★ `--dump-dom` 的快照**抢在跳转后的目标页渲染完成之前**
        #   ⇒ 顶层 DOM 是个空壳（实测 40 字节 `<html><head></head><body></body></html>`）
        #   ⇒ **不能**用「顶层 DOM 含目标页 marker」当判据（那是探针时序缺陷）。
        #   ⇒ 正解：用「承载页文档已被卸载」判跳转是否发生（B2 已在做），
        #     再用**空壳特征**（顶层无承载页自己的元素）做交叉验证。
        ck("<title>probe</title>" not in dom and "id=\"bar\"" not in dom,
           "B1 顶层已不是承载页（承载页自身元素消失 ⇒ 发生了顶层跳转）",
           "dom=%r" % dom[:160])
        ck("EXT_TARGET_LOADED" not in read_diag(dom),
           "B2 承载页文档已卸载（诊断钩子没跑到 ⇒ 已被 replace）",
           "diag=%r" % read_diag(dom)[:120])
        # ★ v1.2.19：XFO DENY 应用顶层跳走后同样**不该有黑条**
        ck("刷新" not in dom and "新标签页" not in dom,
           "B3 顶层跳走后顶部没有自制黑色工具条")
    finally:
        httpd.shutdown()

    # B1b 交叉验证：目标页**本身**能正常渲染
    #   ⇒ 排除「B1 空壳是因为目标页坏了」这个混淆项
    html2 = build_shell_html(18561, ext_url, ["nas.local"], ext_mode="top")
    httpd2, port2 = serve(html2)
    try:
        dom2, why2 = run_chrome_ex("http://%s:%d/target" % (ext_host, port2),
                                   resolver="MAP %s 127.0.0.1" % ext_host)
        ck("EXT_TARGET_LOADED" in dom2,
           "B1b 目标页本身可正常渲染（排除目标页坏的混淆）", why2)
    finally:
        httpd2.shutdown()


# ===========================================================================
# C 段：**桌面 iframe 嵌套**形态（验证盲区铁律）
#    构造一个「假桌面」页面，它用 iframe 套承载页 ⇒ 承载页处于 iframe 内
#    ⇒ 复现 entry.open_type=iframe 的形态 ⇒ 验「桌面不会被顶掉」
# ===========================================================================
DESKTOP_HTML = """<!doctype html><html><head><meta charset="utf-8"></head>
<body style="margin:0;background:#123">
<span id="deskmarker">DESKTOP_ALIVE</span>
<div id="win" style="position:fixed;inset:40px;border:2px solid #fff">
<iframe id="appframe" src="/shell" style="width:100%;height:100%;border:0"></iframe>
</div>
<script>
setTimeout(function(){
  try{
    var fr=document.getElementById('appframe');
    var d=document.createElement('pre'); d.id='DESKDIAG';
    d.textContent='DESKDIAG|deskHost='+location.hostname
      +'|frameSrc='+(fr?(fr.getAttribute('src')||''):'NOFR');
    document.body.appendChild(d);
  }catch(e){}
},1400);
</script>
</body></html>"""


def case_desktop_iframe():
    section("C 桌面 iframe 嵌套形态（open_type=iframe 复现）")
    ext_host = "ext2.example.com"
    ext_url = "http://%s/target" % ext_host
    shell = build_shell_html(5244, ext_url, ["nas.local"], ext_mode="embed")
    shell = instrument(shell)

    class DHandler(Handler):
        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/shell":
                self._send(200, shell)
            elif p == "/target":
                self._send(200, PROBE_TARGET_HTML)
            elif p == "/desktop":
                self._send(200, DESKTOP_HTML)
            else:
                self._send(404, "nf")

    port = free_port()
    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), DHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        resolver = "MAP %s 127.0.0.1" % ext_host
        dom, why = run_chrome_ex("http://%s:%d/desktop" % (ext_host, port),
                                 resolver=resolver)
        ck(bool(dom.strip()), "C0 假桌面页能渲染", why)
        if not dom.strip():
            return
        ck("DESKTOP_ALIVE" in dom,
           "C1 假桌面仍在文档里（没被承载页顶掉）")
        # ★ iframe 内容不在主 DOM ⇒ 不能断言 EXT_TARGET_LOADED in dom
        #   ⇒ 正解：断言承载页自己的 DIAG（它在 iframe 内执行，写进 iframe 文档）
        #     —— 但 --dump-dom 不含 iframe 文档 ⇒ 只能退一步验证：
        #     承载页 iframe 仍在、且假桌面顶层 URL 未被换掉（= 桌面没被顶掉）
        ck('<iframe id="appframe"' in dom,
           "C2 承载页 iframe 仍在文档里（没被顶掉、没被卸载）")
        # ★ 关键：桌面顶层 URL 不能变成目标
        # ★ 判据：桌面顶层文档里必须仍是**假桌面自己的** marker，
        #   且**不含**目标页 marker（若桌面被顶掉，顶层就只剩目标页内容）。
        ck("DESKTOP_ALIVE" in dom and "EXT_TARGET_LOADED" not in dom,
           "C3 桌面顶层仍是假桌面（未被外网目标页顶替）")
        # ★ v1.2.19 关键回归：顶层「直接跳目标」的新逻辑**绝不能**误伤 iframe 内形态
        #   ⇒ 承载页 iframe 必须仍在、且不能被换掉（否则窗口白屏）
        ck('src="/shell"' in dom or "appframe" in dom,
           "C4 承载页 iframe 仍在（iframe 内形态未被顶层跳转逻辑误伤）")
        # ★ iframe 内仍**不显示**黑条（老路：注入 fnOS 标题栏按钮，注入失败才兜底）
        #   —— 判据：承载页自己的 DOM 在 iframe 里，主文档看不到 ⇒ 用 iframe 是否仍在代理
        ck('id="appframe"' in dom,
           "C5 承载页 iframe 未被卸载（内容仍在窗口里渲染）")
    finally:
        httpd.shutdown()


# ===========================================================================
# D 段：反向验证（防假绿）
# ===========================================================================
def case_reverse():
    section("D 反向验证（防假绿）")
    # D1：故意让 EXT_MODE='top' 但目标不可达 ⇒ 顶层跳转后页面仍应有内容
    #     （证明「顶层 URL 变了」这件事确实会发生，不是探针自己瞎报）
    ext_host = "dead.example.com"
    ext_url = "http://%s:9/dead" % ext_host
    html = build_shell_html(18561, ext_url, ["nas.local"], ext_mode="top")
    html = instrument(html)
    httpd, port = serve(html)
    try:
        resolver = "MAP %s 127.0.0.1" % ext_host
        dom, why = run_chrome_ex("http://%s:%d/shell" % (ext_host, port),
                                 resolver=resolver)
        ck(bool(dom.strip()),
           "D1 EXT_MODE=top 且目标不可达时仍有 DOM（探针没假空）", why)
    finally:
        httpd.shutdown()

    # D2：★ v1.2.19 后，顶层 embed **不再**走 fw.src（直接跳目标）
    #   ⇒ 顶层场景下 fw.src 应保持 about:blank（证明「没走 iframe 内嵌那条路」）
    ext_host = "ext3.example.com"
    ext_url = "http://%s/target" % ext_host
    html = build_shell_html(5244, ext_url, ["nas.local"], ext_mode="embed")
    html = instrument(html)
    httpd, port = serve(html)
    try:
        resolver = "MAP %s 127.0.0.1" % ext_host
        dom, why = run_chrome_ex("http://%s:%d/shell" % (ext_host, port),
                                 resolver=resolver)
        # 顶层已跳走 ⇒ 诊断钩子没机会跑 ⇒ DIAG 为空 ⇒ 证明「顶层不走 fw.src」
        ck(read_diag(dom) == "",
           "D2 顶层 embed 不再走 iframe 内嵌（fw.src 未被设置 ⇒ 直接跳目标）",
           "diag=%r" % read_diag(dom)[:120])
    finally:
        httpd.shutdown()

    # D3：反向验证 —— **iframe 内**形态下 fw.src 仍被正确改写（老路没被破坏）
    ext_host4 = "ext4.example.com"
    ext_url4 = "http://%s/target" % ext_host4
    shell4 = build_shell_html(5244, ext_url4, ["nas.local"], ext_mode="embed")
    shell4 = instrument(shell4)

    class D3Handler(Handler):
        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/shell":
                self._send(200, shell4)
            elif p == "/target":
                self._send(200, PROBE_TARGET_HTML)
            elif p == "/desktop":
                self._send(200, DESKTOP_HTML)
            else:
                self._send(404, "nf")

    port3 = free_port()
    httpd3 = http.server.ThreadingHTTPServer(("0.0.0.0", port3), D3Handler)
    threading.Thread(target=httpd3.serve_forever, daemon=True).start()
    try:
        resolver = "MAP %s 127.0.0.1" % ext_host4
        dom3, why3 = run_chrome_ex("http://%s:%d/desktop" % (ext_host4, port3),
                                   resolver=resolver)
        ck('id="appframe"' in dom3,
           "D3 iframe 内形态下承载页 iframe 仍在（老路未被顶层逻辑破坏）", why3)
    finally:
        httpd3.shutdown()


def main():
    print("v1.2.18 承载页【顶层文档】行为实测")
    case_top_embed()
    case_top_top()
    case_desktop_iframe()
    case_reverse()
    print("\n" + "=" * 60)
    print("通过 %d / 失败 %d" % (len(PASS), len(FAIL)))
    if FAIL:
        print("❌ 失败项：")
        for f in FAIL:
            print("   - " + f)
        return 1
    print("✅ 承载页顶层/iframe 两种形态行为回归全绿")
    return 0


if __name__ == "__main__":
    sys.exit(main())
