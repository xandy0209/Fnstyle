#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""实机承载页验收（v1.2.20 极简模型）。

三层验证法的第二层：**本地喂实机 HTML，跳真实目标**。

★ 验收模型（老板 2026-12-08 纠正后的正确模型）：
  fnOS 桌面在 entry/app_service.type = url 时执行
  `window.open(承载页, '_blank')` ⇒ **承载页自己就在新标签页里**，
  不在 iframe 内 ⇒ 承载页只需 location.replace 把自己这个标签页换成目标。
  → 主场景：桌面顶层 + 新标签页（承载页），桌面顶层必须**不被顶掉**。
  → 反向场景：万一承载页被塞进 iframe，只允许替换 iframe 自己，
    父页面（桌面）URL 必须保持不变 —— 「不顶掉桌面」的兜底断言。

★ 内外网判定用**真 hostname**：
  Chrome 加 `--host-resolver-rules` 把假域名解析到 127.0.0.1 ⇒
  浏览器地址栏里的 hostname 就是「外网/内网域名」的真实值，
  承载页的 isLan() 走的是**未被改动的实机 JS**。
"""
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from verify_shell_window_mode import CDP, WS, free_port  # noqa: E402

def _safe_rmtree(path, ignore_errors=True):
    """删沙箱目录；**吞掉一切异常（含 SystemExit）**。

    ⚠️ v1.2.22：WorkBuddy broker 的批量删除闸门在同一回合删除数达阈值时
    抛 SystemExit（BaseException）⇒ `except Exception` 抓不到
    ⇒ 探针会被强行中断、连汇总都不打印 ⇒ 被跑批器误判成回归。
    ⇒ 清理失败绝不能改变探针结论（宁可留临时目录）。
    """
    try:
        shutil.rmtree(path, ignore_errors=ignore_errors)
    except BaseException:
        pass


REAL_HTML = os.path.join(HERE, "fixtures", "real_openlist.html")
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PROF = "/tmp/_v1220_real_shell_prof"

OK = 0
FAIL = 0
FAILURES = []

# 假域名 → 本地端口（--host-resolver-rules）
FAKE_EXT = "ext.fake.dpdns.org"      # 外网：不在 LAN_HOSTS、也不是私有网段 ⇒ 外网分支
FAKE_LAN = "192.168.5.8"            # 内网：命中实机 LAN_HOSTS ⇒ 内网分支

DESKTOP_HTML = """<!doctype html><html><head><meta charset="utf-8"></head>
<body style="margin:0;background:#123">
<span id="deskmarker">DESKTOP_ALIVE</span>
<div id="icon" style="position:fixed;left:40px;top:40px;width:120px;height:120px;
     background:#4af;cursor:pointer">ICON</div>
<script>
document.getElementById('icon').addEventListener('click', function(){
  window.open('/shell/%(host)s', '_blank', 'noopener');
});
</script>
</body></html>"""

DESKTOP_IFRAME_HTML = """<!doctype html><html><head><meta charset="utf-8"></head>
<body style="margin:0;background:#123">
<span id="deskmarker">DESKTOP_ALIVE</span>
<iframe id="carrier" src="/shell/%(host)s" style="position:fixed;left:20px;top:200px;
        width:900px;height:600px;border:1px solid #fff"></iframe>
</body></html>"""

TARGET_HTML = ("<!doctype html><html><head><meta charset='utf-8'></head>"
               "<body style='margin:0;font:14px sans-serif'>"
               "<span id='marker'>TARGET_LOADED</span></body></html>")


def strip_comments(s):
    """剔除 JS/CSS 注释，避免把「说明已删除」的注释文字当成真实代码。"""
    s = re.sub(r"/\*.*?\*/", "", s, flags=re.S)
    s = re.sub(r"(?m)^\s*//.*$", "", s)
    s = re.sub(r"(?m)\s//[^\n\"']*$", "", s)
    return s


def check(label, cond, extra=""):
    global OK, FAIL
    if cond:
        OK += 1
        print("  ✅ %s" % label)
    else:
        FAIL += 1
        FAILURES.append(label)
        print("  ❌ %s   %s" % (label, extra))


class Handler(http.server.BaseHTTPRequestHandler):
    """⚠️ Python 3.13 的 BaseHTTPRequestHandler.send_response() 会校验
       Host 头必须是 IP 或 localhost ⇒ 假域名（ext.fake.dpdns.org）会被拒：
         "Host header is specified and is not an IP address or localhost."
       ⇒ 覆盖 send_response，跳过该校验（只影响本地测试服务）。

    ★ REQ_LOG：记录每个请求的 Host 头 + 路径。
      Host 头就是浏览器**真实使用**的 hostname（--host-resolver-rules 伪造的
      也是地址栏里的那个值）⇒ **服务端侧取证**，不受同源策略限制。
      ⇒ 反向场景里 iframe 内承载页已 location.replace 到别的端口（跨源），
        父页读 contentWindow.location 会被拦；但服务端拿到的 Host 照样是
        承载页当初那个真实 hostname ⇒ 断言照样成立。"""

    #: [(host_header, path), ...] 按到达顺序
    REQ_LOG = []

    def log_message(self, *a):
        pass

    def send_response(self, code, message=None):
        self.log_request(code)
        self.send_response_only(code, message)
        self.send_header("Server", "probe/1.0")

    def _send(self, body):
        b = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        p = self.path.split("?")[0]
        Handler.REQ_LOG.append((self.headers.get("Host") or "", p))
        if p.startswith("/shell"):
            host = p.split("/shell/", 1)[1] if "/shell/" in p else ""
            return self._send(self.render_shell(host))
        if p == "/target":
            return self._send(TARGET_HTML)
        if p.startswith("/desktop"):
            host = p.split("/desktop/", 1)[1] if "/desktop/" in p else ""
            body = (DESKTOP_IFRAME_HTML if p.startswith("/desktop-iframe")
                    else DESKTOP_HTML)
            return self._send(body % {"host": host})
        return self._send("not found")

    def render_shell(self, host):
        """返回**实机原样**的承载页 HTML（不做任何注入）。

        ★ hostname 用 --host-resolver-rules 伪造（MAP 不带端口）⇒
          浏览器地址栏里的 hostname 就是我们要测的值 ⇒
          isLan() 走的是**实机原版 JS**，一个字节都没改。
        """
        with open(REAL_HTML, "r", encoding="utf-8") as f:
            return f.read()


def list_pages(port):
    out = []
    try:
        raw = urllib.request.urlopen(
            "http://127.0.0.1:%d/json/list" % port, timeout=3).read()
        for t in json.loads(raw):
            if t.get("type") != "page":
                continue
            out.append({"id": t.get("id"), "url": t.get("url") or "",
                        "ws": t.get("webSocketDebuggerUrl")})
    except Exception:
        pass
    return out


def cdp_eval(cdp, expr, timeout=20):
    """⚠️ CDP.cmd() 已剥掉外层 ⇒ 这里只能再剥**一层** result。"""
    r = cdp.cmd("Runtime.evaluate",
                {"expression": expr, "returnByValue": True,
                 "awaitPromise": True}, timeout=timeout)
    inner = (r or {}).get("result") or {}
    if inner.get("subtype") == "error":
        return None
    return inner.get("value")


class Session(object):
    """★ 一个 target 只允许**一个**调试连接 ⇒ 重复连接会顶掉前一个，
       导致后续 Runtime.evaluate 落在错误上下文（假 'NO_ICON'）。
       ⇒ 全程复用同一个 CDP 连接。"""

    def __init__(self, pages, idx):
        self.pages = pages
        self.idx = idx
        self.cdp = CDP(pages[idx]["ws"]) if pages and idx < len(pages) else None

    def eval(self, expr):
        if not self.cdp:
            return None, False
        try:
            return cdp_eval(self.cdp, expr), True
        except Exception:
            return None, False

    def click(self, x, y):
        if not self.cdp:
            return False
        try:
            for ev in ("mousePressed", "mouseReleased"):
                self.cdp.cmd("Input.dispatchMouseEvent",
                            {"type": ev, "x": x, "y": y, "button": "left",
                             "clickCount": 1}, timeout=15)
                time.sleep(0.15)
            return True
        except Exception:
            return False

    def close(self):
        if self.cdp:
            try:
                self.cdp.close()
            except Exception:
                pass


def chrome_cdp(host, port, url):
    """启动带 CDP 的无头 Chrome；--host-resolver-rules 让假域名落到本地端口。

    ⚠️ resolver 必须写成 `MAP <host> 127.0.0.1:<port>`，
       否则浏览器去解析真实域名（外网不可达 ⇒ 页面打不开）。
    """
    _safe_rmtree(PROF, ignore_errors=True)
    # ⚠️⚠️ --host-resolver-rules 的 MAP **不能带端口**
    #    （MAP host 127.0.0.1:port ⇒ Chrome 不解析 ⇒ 页面落 chrome-error://）
    #    正解：MAP host 127.0.0.1（不带端口），URL 里仍写原 hostname:port。
    cmd = [CHROME, "--headless=new", "--disable-gpu", "--no-sandbox",
    # ⚠️⚠️ 必须加 --no-proxy-server（v1.2.22 实测定案）：
    #   本机配了系统代理 ⇒ Chrome 对**非 .local** 的假域名走代理通道 ⇒
    #   --host-resolver-rules 的 MAP 规则被绕过 ⇒ 页面落 chrome-error://
    #   ⇒ 探针**假红**（不是被测代码的错）。
    #   实测：ext.example.com 在加此参数前 100% 打不开，加后立即命中。
    #   （⚠️ 旧注释「MAP 不能带端口」是**错判** —— 实测带端口同样有效。）
    "--no-proxy-server",
           "--user-data-dir=%s" % PROF,
           "--remote-debugging-port=%d" % port,
           "--host-resolver-rules=MAP %s 127.0.0.1" % host, url]
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    deadline = time.time() + 25
    while time.time() < deadline:
        if list_pages(port):
            break
        time.sleep(0.3)
    time.sleep(2.0)
    return proc


def stop(proc):
    try:
        proc.terminate()
        proc.wait(timeout=8)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def url_match(urls, want):
    want = want.rstrip("/")
    return [u for u in urls
            if u.rstrip("/") == want or u.startswith(want + "/")
            or u.startswith(want + "?")]


def run_case(host, expect, mode="toplevel"):
    tag = "主场景" if mode == "toplevel" else "反向场景(iframe)"
    print("\n[%s] hostname=%s ⇒ 期望 %s" % (tag, host, expect))

    srv_port = free_port()
    Handler.REQ_LOG = []          # 类属性 ⇒ 每轮必须显式清空
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", srv_port), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    cdp_port = free_port()
    path = "/desktop" if mode == "toplevel" else "/desktop-iframe"
    url = "http://%s:%d%s" % (host, srv_port, path)
    proc = chrome_cdp(host, cdp_port, url)
    try:
        pages = list_pages(cdp_port)
        if not pages:
            check("页面已加载", False, "no page target")
            return
        # ⚠️ /json/list 的第一个 page 可能是 about:blank ⇒ 必须按 URL 精确定位
        pidx = -1
        for i, p in enumerate(pages):
            if path in (p.get("url") or ""):
                pidx = i
                break
        if pidx < 0:
            check("定位到桌面 target", False,
                  "urls=%s" % [p.get("url") for p in pages])
            return
        check("定位到桌面 target", True)
        print("   [dbg] pages=%s" % [(i, (pg.get('url') or '')[:60]) for i, pg in enumerate(pages)])
        print("   [dbg] pidx=%d ws=%s" % (pidx, (pages[pidx].get('ws') or '')[:60]))
        sess = Session(pages, pidx)
        before, okb = sess.eval("location.href")
        print("   [dbg] location.href => %r ok=%s" % (before, okb))
        dbg_icon, oki = sess.eval("document.getElementById('icon')?'HAS':'NO'")
        print("   [dbg] icon => %r ok=%s" % (dbg_icon, oki))
        print("   桌面顶层 URL（点击前）: %s" % before)
        print("   [dbg] URL=%s" % url)
        check("浏览器地址栏 hostname = 模拟域名",
              (before or "").startswith("http://%s" % host), "got=%s" % before)

        if mode == "toplevel":
            # ⚠️ 页面可能还没渲染完 ⇒ 轮询等图标出现（禁固定 sleep）
            box = None
            for _ in range(40):
                box, _ = sess.eval(
                                 "JSON.stringify((function(){var e="
                                 "document.getElementById('icon');"
                                 "if(!e) return null;"
                                 "var r=e.getBoundingClientRect();"
                                 "return {x:r.left+r.width/2,y:r.top+r.height/2};})())")
                if box and box != "null":
                    break
                time.sleep(0.4)
            check("取到图标坐标", bool(box) and box != "null", "got=%r" % box)
            if box:
                pos = json.loads(box)
                check("真实点击已发出", sess.click(pos["x"], pos["y"]))
                time.sleep(4.0)
            after, _ = sess.eval("location.href")
            print("   桌面顶层 URL（点击后）: %s" % after)
            check("★ 桌面顶层**未被顶掉**（仍是桌面页）",
                  (after or "").startswith("http://%s" % host), "got=%s" % after)
            urls = [p.get("url", "") for p in list_pages(cdp_port)]
            print("   全部标签页 URL:")
            for u in urls:
                print("      - %s" % u)
            hit = url_match(urls, expect)
            check("★ 新标签页已导航到目标 %s" % expect, bool(hit), "urls=%s" % urls)
            check("目标在**独立标签页**（桌面标签页 URL 未变成目标）",
                  bool(hit) and (after or "").rstrip("/") != expect.rstrip("/"))
            n_iframe = sess.eval(
                "document.querySelectorAll('iframe').length")
            check("桌面页里没有承载页 iframe（壳走新标签页，不是 iframe 内嵌）",
                  n_iframe[0] == 0 if n_iframe[1] else False,
                  "got=%r" % (n_iframe[0],))
        else:
            # ⚠️ 不能读 iframe 的 contentWindow.location：
            #    承载页已 location.replace 到 http://<host>:<PORT>/（端口不同 ⇒
            #    与父页不同源）⇒ 父页读它必被跨源策略拦（SecurityError）。
            #    ⇒ 改用**服务端侧取证**：承载页的请求 Host 头就是它当初
            #       用的真实 hostname（--host-resolver-rules 伪造的值）。
            time.sleep(3.0)
            shell_hosts = [h for (h, pth) in Handler.REQ_LOG
                           if pth.startswith("/shell")]
            print("   承载页请求的 Host 头: %s" % shell_hosts)
            check("承载页请求用**模拟域名**（服务端侧取证）",
                  any(h.split(":")[0] == host for h in shell_hosts),
                  "got=%s want=%s" % (shell_hosts, host))
            after, _ = sess.eval("location.href")
            print("   父页 URL（承载页跑完后）: %s" % after)
            check("★ 父页（桌面）URL **完全没变**（没被顶层劫持）",
                  before == after, "before=%s after=%s" % (before, after))
            check("★ 父页里**没有**出现目标（iframe 内自替换不影响父页）",
                  expect.rstrip("/") not in (after or ""))
    finally:
        try:
            sess.close()
        except Exception:
            pass
        stop(proc)
        try:
            httpd.shutdown()
        except Exception:
            pass
        time.sleep(0.8)


def main():
    if not os.path.exists(REAL_HTML):
        print("❌ 缺少实机 HTML: %s" % REAL_HTML)
        return 2
    raw = open(REAL_HTML, encoding="utf-8").read()
    code = strip_comments(raw)
    print("实机 HTML: %s（%d 字节，剔除注释后 %d）" % (REAL_HTML, len(raw), len(code)))

    print("\n[1] 静态极简性（实机 HTML，已剔除注释）")
    check("承载页内**无 <iframe>**", "<iframe" not in code)
    check("无顶部黑条 id=bar", 'id="bar"' not in code)
    check("无自制按钮 btnReload/btnPop",
          "btnReload" not in code and "btnPop" not in code)
    check("使用 location.replace", "location.replace(" in code)
    check("★ 无 window.top.location 顶层劫持",
          "window.top.location" not in code and "top.location" not in code)
    check("★ 无 escapeToTop / trimDesktop",
          "escapeToTop" not in code and "trimDesktop" not in code)
    check("★ 无 EXT_MODE 内嵌模式", "EXT_MODE" not in code)
    check("含内外网判定 isLan", "function isLan" in code)
    check("含老板配置的外网 URL",
          "https://openlist.mynas.dpdns.org:5418" in code)
    check("含内网端口常量 PORT", "var PORT =" in code)

    # 外网：假域名不在 LAN_HOSTS、也不是私有网段 ⇒ 走外网分支
    run_case(FAKE_EXT, "https://openlist.mynas.dpdns.org:5418", "toplevel")
    # 内网：RFC1918 ⇒ isPrivateHost ⇒ 内网分支 ⇒ http://<hostname>:<PORT>/
    run_case(FAKE_LAN, "http://192.168.5.8:5244/", "toplevel")
    # 反向：iframe 嵌套下父页不能被顶掉
    run_case(FAKE_LAN, "http://192.168.5.8:5244/", "iframe")

    print("\n===== 结果：%d 通过 / %d 失败 =====" % (OK, FAIL))
    if FAILURES:
        print("失败项：")
        for f in FAILURES:
            print("  - %s" % f)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
