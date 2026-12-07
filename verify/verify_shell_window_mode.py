#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v1.2.19 专项回归：承载页在【顶层文档】形态下是否真的「以窗口方式打开」。

★ 背景（老板 2026-12-07 反馈 —— 带截图）
--------------------------------------------------------------------------
  「你真是乱搞啊，为什么外网打开会在页面顶部加这样一个标签？
    你这不是以窗口方式打开的啊。」

  ⇒ 截图：浏览器新标签页**顶部多出一条黑色工具条**（我的兜底条：刷新/新标签页）
  ⇒ 老板要的是「点开就是一个**干净的目标应用窗口/标签页**」
  ⇒ 老板拍板定案：「完全去掉，顶层直接跳目标」+「内外网一致」

★ 为什么必须用 CDP，不能只用 --dump-dom
--------------------------------------------------------------------------
  `--dump-dom` 的快照**抢在跳转后的目标页渲染完成之前**
  ⇒ 顶层 DOM 是个 40 字节空壳（实测）
  ⇒ ⇒ **无法证明「目标页真的渲染出来了」**
  ⇒ 而「承载页元素消失」只能证明「承载页卸载了」，
     不能区分「跳到了目标页」与「跳到了错误页/错误页」。

  ★ CDP 能在跳转**之后**取到：
    - 真实的 location.href（最终 URL）
    - 渲染完成的 DOM（能看到目标页的 marker）
    - 页面标题
  ⇒ 这才是「以窗口方式打开」的**决定性证据**。

★ 判据（三条同时成立才算通过）
--------------------------------------------------------------------------
  ① 最终 URL 是**目标应用**的 URL（不是承载页 URL）
  ② 渲染后的 DOM 含目标应用的 marker（EXT_TARGET_LOADED）
  ③ DOM 里**没有**承载页自己的元素（#bar / #fw / #noweb）
     ⇒ 顶部没有那条黑色工具条（老板的原话）

★ 两种宿主形态都要验（验证盲区铁律）
--------------------------------------------------------------------------
  ① 顶层文档（open_type=url）⇒ 桌面 window.open(承载页,'_blank')
     ⇒ v1.2.19：**直接把自己替换成目标** ⇒ 干净的目标窗口 ✅
  ② 桌面 iframe 内（open_type=iframe）⇒ 桌面建 fnOS 应用窗口
     ⇒ 老路：注入 fnOS 原生标题栏按钮；注入失败才用兜底条
     ⇒ ⚠️ 新逻辑绝不能误伤这条路径（否则窗口白屏）

★ 为什么全程用本地 HTTP server，不用真外网 URL
--------------------------------------------------------------------------
  探针若依赖外网 ⇒ Chrome 被沙箱代理挂起 ⇒ DOM 为空
  ⇒ 既「假红」，更「假绿」（否定断言在 DOM 空时恒真）。
  ⇒ 全部用本地 server 提供页面，行为等价但可离线复现。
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
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(ROOT, "app", "ui")
sys.path.insert(0, UI)
sys.path.insert(0, os.path.join(ROOT, "verify"))

import verify_shell_topdoc_behavior as V  # noqa: E402

CHROME = V.CHROME

PASS = []
FAIL = []


def ck(cond, name, detail=""):
    (PASS if cond else FAIL).append(name)
    print("%s %s%s" % ("PASS" if cond else "FAIL", name,
                       ("  — " + str(detail)[:300]) if detail else ""))
    return bool(cond)


def section(t):
    print("\n=== %s ===" % t)


# ---------------------------------------------------------------------------
# 极简 CDP 客户端（websocket 走标准库手搓，避免额外依赖）
# ---------------------------------------------------------------------------
class WS(object):
    """够用的 websocket 客户端：只做文本帧的 send/recv。"""

    def __init__(self, url):
        import base64
        m = re.match(r"ws://([^:/]+):(\d+)(/.*)$", url)
        if not m:
            raise RuntimeError("bad ws url: %r" % url)
        host, port, path = m.group(1), int(m.group(2)), m.group(3)
        self.sock = socket.create_connection((host, port), timeout=30)
        key = base64.b64encode(os.urandom(16)).decode()
        req = ("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n" % (path, host, port, key))
        self.sock.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("ws handshake closed")
            buf += chunk
        if b"101" not in buf.split(b"\r\n")[0]:
            raise RuntimeError("ws handshake failed: %r" % buf[:200])
        self._raw = buf.split(b"\r\n\r\n", 1)[1]

    def _recv_exact(self, n):
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise RuntimeError("ws closed")
            data += chunk
        return data

    def send(self, text):
        payload = text.encode("utf-8")
        header = bytearray([0x81])
        n = len(payload)
        mask = os.urandom(4)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += n.to_bytes(2, "big")
        else:
            header.append(0x80 | 127)
            header += n.to_bytes(8, "big")
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv(self):
        while True:
            b0, b1 = self._recv_exact(2)
            opcode = b0 & 0x0F
            ln = b1 & 0x7F
            if ln == 126:
                ln = int.from_bytes(self._recv_exact(2), "big")
            elif ln == 127:
                ln = int.from_bytes(self._recv_exact(8), "big")
            if b1 & 0x80:
                mask = self._recv_exact(4)
                data = self._recv_exact(ln)
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            else:
                data = self._recv_exact(ln)
            if opcode == 0x1:
                return data.decode("utf-8", "replace")
            # ping/pong/close 忽略

    def close(self):
        try:
            self.sock.close()
        except Exception:
            pass


class CDP(object):
    def __init__(self, ws_url):
        self.ws = WS(ws_url)
        self._id = 0

    def cmd(self, method, params=None, timeout=25):
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method,
                                 "params": params or {}}))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self.ws.recv()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError("%s: %s" % (method, msg["error"]))
                return msg.get("result", {})
        raise RuntimeError("%s timeout" % method)

    def close(self):
        self.ws.close()


def free_port():
    s = socket.socket()
    s.bind(("0.0.0.0", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def serve_with_ported_target(ext_mode="embed", host="ext.example.com",
                              shell_only=False):
    """起 server 并返回 (httpd, port, ext_url)。

    ★★ 关键：ext_url **必须显式带端口** ——
      Chrome resolver 规则写的是 `MAP <host> 127.0.0.1`（**不带端口**）
      ⇒ 域名默认解析到 **80** ⇒ 目标页若不带端口 ⇒ 连接被拒
      ⇒ Chrome 显示 `chrome-error://chromewebdata/` ⇒ 探针假红（环境错，不是代码错）。
      ⇒ 承载页 URL 与目标 URL **都**要带端口。
    """
    port = free_port()
    ext_url = "http://%s:%d/target" % (host, port)
    shell = V.build_shell_html(5244, ext_url, ["nas.local"], ext_mode=ext_mode)
    if not shell_only:
        shell = V.instrument(shell)

    class H(V.Handler):
        shell_html = shell

        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/shell":
                self._send(200, self.shell_html)
            elif p == "/target":
                self._send(200, V.PROBE_TARGET_HTML)
            else:
                self._send(404, "nf")

    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), H)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, port, ext_url


def chrome_with_cdp(url, resolver=None, wait=4.0, port=None):
    """启动带 CDP 的无头 Chrome，返回 (proc, cdp, cleanup)。"""
    port = port or free_port()
    prof = "/tmp/_v1219_cdp_prof"
    shutil.rmtree(prof, ignore_errors=True)
    cmd = [CHROME, "--headless=new", "--disable-gpu", "--no-sandbox",
           "--user-data-dir=%s" % prof,
           "--remote-debugging-port=%d" % port]
    if resolver:
        cmd.append("--host-resolver-rules=%s" % resolver)
    cmd.append(url)
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    cdp = None
    try:
        deadline = time.time() + 20
        tabs = []
        while time.time() < deadline:
            try:
                raw = urllib.request.urlopen(
                    "http://127.0.0.1:%d/json" % port, timeout=3).read()
                tabs = json.loads(raw)
                if tabs:
                    break
            except Exception:
                pass
            time.sleep(0.4)
        pages = [t for t in tabs if t.get("type") == "page"]
        if not pages:
            raise RuntimeError("CDP 没拿到 page target")
        cdp = CDP(pages[0]["webSocketDebuggerUrl"])
        time.sleep(wait)
    except Exception:
        if cdp:
            cdp.close()
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except Exception:
            proc.kill()
        raise
    return proc, cdp


def stop(proc, cdp):
    try:
        if cdp:
            cdp.close()
    except Exception:
        pass
    try:
        proc.terminate()
        proc.wait(timeout=8)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# E 段：顶层 + 外网 ⇒ 最终 URL 是目标应用、DOM 有目标 marker、没有黑条
# ---------------------------------------------------------------------------
def case_top_to_target(ext_mode="embed", host="ext.example.com", tag="E"):
    section("%s 顶层文档 + 外网 %s ⇒ 以窗口方式打开（跳到目标本体）"
            % (tag, ext_mode))
    httpd, port, ext_url = serve_with_ported_target(ext_mode=ext_mode, host=host)
    proc = cdp = None
    try:
        resolver = "MAP %s 127.0.0.1" % host
        proc, cdp = chrome_with_cdp("http://%s:%d/shell" % (host, port),
                                    resolver=resolver, wait=4.0)
        url = cdp.cmd("Runtime.evaluate",
                      {"expression": "location.href", "returnByValue": True})
        href = (url.get("result") or {}).get("value") or ""
        dom = cdp.cmd("Runtime.evaluate",
                      {"expression": "document.documentElement.outerHTML",
                       "returnByValue": True})
        html_now = (dom.get("result") or {}).get("value") or ""
        title = cdp.cmd("Runtime.evaluate",
                        {"expression": "document.title", "returnByValue": True})
        tval = (title.get("result") or {}).get("value") or ""

        ck("/target" in href and ":%d" % port in href,
           "%s1 最终 URL 是目标应用（不是承载页）" % tag,
           "href=%r" % href)
        ck("EXT_TARGET_LOADED" in html_now,
           "%s2 目标应用真的渲染出来了（DOM 含目标 marker）" % tag,
           "dom 长度=%d title=%r" % (len(html_now), tval))
        ck('id="bar"' not in html_now and "刷新" not in html_now
           and "新标签页" not in html_now,
           "%s3 顶部没有自制黑色工具条（老板截图里那条黑边已消失）" % tag,
           "dom 前 160 字=%r" % html_now[:160])
    except Exception as e:
        ck(False, "%s 顶层跳目标实测（异常）" % tag, repr(e))
    finally:
        stop(proc, cdp)
        httpd.shutdown()


# ---------------------------------------------------------------------------
# F 段：iframe 内形态 ⇒ 顶层新逻辑**不能**误伤（否则窗口白屏）
# ---------------------------------------------------------------------------
def case_iframe_not_broken():
    section("F 桌面 iframe 嵌套形态（老路没被顶层逻辑误伤）")
    host = "ext2.example.com"
    port = free_port()
    ext_url = "http://%s:%d/target" % (host, port)
    shell = V.build_shell_html(5244, ext_url, ["nas.local"], ext_mode="embed")
    shell = V.instrument(shell)

    class DHandler(V.Handler):
        def do_GET(self):
            p = self.path.split("?")[0]
            if p == "/shell":
                self._send(200, shell)
            elif p == "/target":
                self._send(200, V.PROBE_TARGET_HTML)
            elif p == "/desktop":
                self._send(200, V.DESKTOP_HTML)
            else:
                self._send(404, "nf")

    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), DHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    proc = cdp = None
    try:
        resolver = "MAP %s 127.0.0.1" % host
        proc, cdp = chrome_with_cdp("http://%s:%d/desktop" % (host, port),
                                    resolver=resolver, wait=4.0)
        url = cdp.cmd("Runtime.evaluate",
                      {"expression": "location.href", "returnByValue": True})
        href = (url.get("result") or {}).get("value") or ""
        dom = cdp.cmd("Runtime.evaluate",
                      {"expression": "document.documentElement.outerHTML",
                       "returnByValue": True})
        html_now = (dom.get("result") or {}).get("value") or ""
        ck(href.endswith("/desktop"),
           "F1 假桌面顶层 URL 没被换掉（iframe 内形态未被顶层跳转误伤）",
           "href=%r" % href)
        ck("DESKTOP_ALIVE" in html_now,
           "F2 假桌面仍在（桌面安全）")
        ck('id="appframe"' in html_now,
           "F3 承载页 iframe 仍在（窗口没白屏）")
    except Exception as e:
        ck(False, "F iframe 内形态实测（异常）", repr(e))
    finally:
        stop(proc, cdp)
        httpd.shutdown()


# ---------------------------------------------------------------------------
# G 段：反向验证（防假绿）
# ---------------------------------------------------------------------------
def case_reverse():
    section("G 反向验证（防假绿）")
    # G1：目标页**本身**可访问 ⇒ 排除「跳过去也是坏的」
    host = "ext3.example.com"
    port = free_port()

    class GH(V.Handler):
        def do_GET(self):
            if self.path.split("?")[0] == "/target":
                self._send(200, V.PROBE_TARGET_HTML)
            else:
                self._send(404, "nf")

    httpd = http.server.ThreadingHTTPServer(("0.0.0.0", port), GH)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    proc = cdp = None
    try:
        resolver = "MAP %s 127.0.0.1" % host
        proc, cdp = chrome_with_cdp("http://%s:%d/target" % (host, port),
                                    resolver=resolver, wait=2.0)
        dom = cdp.cmd("Runtime.evaluate",
                      {"expression": "document.body.innerText",
                       "returnByValue": True})
        txt = (dom.get("result") or {}).get("value") or ""
        ck("EXT_TARGET_LOADED" in txt,
           "G1 目标页本身可访问（排除目标页坏的混淆）", txt[:80])
    except Exception as e:
        ck(False, "G1 目标页可访问（异常）", repr(e))
    finally:
        stop(proc, cdp)
        httpd.shutdown()

    # G2：承载页**不带**跳 target 的配置时（外网未配置 URL）
    #   ⇒ 应显示「未配置」提示（必要信息，不是装饰）
    host2 = "ext4.example.com"
    html = V.build_shell_html(5244, "", ["nas.local"], ext_mode="embed")
    httpd2, port2 = V.serve(html)
    proc = cdp = None
    try:
        resolver = "MAP %s 127.0.0.1" % host2
        proc, cdp = chrome_with_cdp("http://%s:%d/shell" % (host2, port2),
                                    resolver=resolver, wait=2.5)
        dom = cdp.cmd("Runtime.evaluate",
                      {"expression": "document.body.innerText",
                       "returnByValue": True})
        txt = (dom.get("result") or {}).get("value") or ""
        ck("外网访问未配置" in txt,
           "G2 外网未配置 URL 时显示必要提示（没跳、没空白）", txt[:100])
    except Exception as e:
        ck(False, "G2 未配置提示（异常）", repr(e))
    finally:
        stop(proc, cdp)
        httpd2.shutdown()


def main():
    print("v1.2.19 承载页【顶层 ⇒ 以窗口方式打开】实测（CDP 口径）")
    case_top_to_target(ext_mode="embed", host="ext.example.com", tag="E")
    case_top_to_target(ext_mode="top", host="deny.example.com", tag="E")
    case_iframe_not_broken()
    case_reverse()
    print("\n" + "=" * 60)
    print("通过 %d / 失败 %d" % (len(PASS), len(FAIL)))
    if FAIL:
        print("❌ 失败项：")
        for f in FAIL:
            print("   - " + f)
        return 1
    print("✅ 顶层已以「干净的目标窗口」方式打开，顶层新逻辑未误伤 iframe 内形态")
    return 0


if __name__ == "__main__":
    sys.exit(main())
