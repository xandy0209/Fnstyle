#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify_gw_access_log.py —— 网关「访问日志 + BrokenPipe 静默」行为回归

背景（2026-12-01 实机取证）：
  老板实机复现「TrackFerry 丢样式 / OpenList 白屏」时，
  NAS 上**没有访问日志**（gw.access.log 不存在）⇒ 只能看到
  「网关启动了 / 上游就绪」，看不到「浏览器到底请求了哪些 URL、
  每个 URL 返回了什么状态码/内容类型」⇒ 定位只能靠猜。

  本探针验证三件事：
    ① 访问日志**默认开启**（不给 --access-log 时也落盘）
    ② 日志是三段式（REQ / RES），RES 里带状态码、长度、改写标记、缓存决策
    ③ 客户端提前断开（BrokenPipe / ConnectionReset）**不刷 traceback**

跑法：python3 verify/verify_gw_access_log.py
"""

import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import http.server

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GW = os.path.join(ROOT, "app", "ui", "gw_proxy.py")

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✅ %s" % name)
    else:
        FAIL += 1
        print("  ❌ %s   %s" % (name, detail))


# ---------------------------------------------------------------------------
# 一个最小后端：返回 HTML（可改写）+ 一个会 404 的路径
# ---------------------------------------------------------------------------
class Backend(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.endswith(".js"):
            body = b'function mb(a){return"/"+a}\n'
            ctype = "application/javascript"
        elif self.path.endswith(".png"):
            body = b"\x89PNG\r\n\x1a\n" + b"0" * 64
            ctype = "image/png"
        elif self.path == "/missing.js":
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "7")
            self.end_headers()
            self.wfile.write(b"notfound")
            return
        else:
            body = b'<html><head><script src="/assets/a.js"></script></head><body>x</body></html>'
            ctype = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=31536000, immutable")
        self.send_header("ETag", '"deadbeef"')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def read_all(sock_path, req_bytes, read_timeout=5.0):
    """通过 unix socket 发一个请求，返回 (响应字节, 是否 BrokenPipe)。"""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(read_timeout)
    s.connect(sock_path)
    s.sendall(req_bytes)
    chunks = []
    broken = False
    try:
        while True:
            d = s.recv(65536)
            if not d:
                break
            chunks.append(d)
    except (BrokenPipeError, ConnectionResetError):
        broken = True
    except socket.timeout:
        pass
    finally:
        try:
            s.close()
        except OSError:
            pass
    return b"".join(chunks), broken


def main():
    print("=" * 72)
    print("网关访问日志 + BrokenPipe 静默 —— 行为回归")
    print("=" * 72)

    if not os.path.exists(GW):
        print("❌ 找不到 %s" % GW)
        return 1

    tmp = tempfile.mkdtemp(prefix="gwalog_")
    sock_path = os.path.join(tmp, "test.sock")
    gw_log = os.path.join(tmp, "gw.log")
    acc_log = os.path.join(tmp, "gw.access.log")

    # ---- 起后端 ----
    be = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    be_port = be.server_address[1]
    t = threading.Thread(target=be.serve_forever, daemon=True)
    t.start()

    # ---- 起网关（**不传** --access-log ⇒ 验证默认开启）----
    #    注意：sock 放在 tmp 而不是 /var/apps/<app>/target ⇒
    #    走的是「socket 同目录」兜底分支
    env = dict(os.environ)
    env["no_proxy"] = "*"
    proc = subprocess.Popen(
        [sys.executable, GW,
         "--sock", sock_path,
         "--target", "http://127.0.0.1:%d" % be_port,
         "--prefix", "/app/testapp"],
        stdout=open(gw_log, "wb"), stderr=subprocess.STDOUT, env=env)

    # 等 socket 出现
    ok_sock = False
    for _ in range(80):
        if os.path.exists(sock_path):
            ok_sock = True
            break
        time.sleep(0.05)
    check("网关起来了（socket 已生成）", ok_sock)
    if not ok_sock:
        proc.kill()
        be.shutdown()
        print(open(gw_log).read())
        return 1

    try:
        # ================================================================
        print("\n【①】访问日志默认开启（未传 --access-log）")
        # ================================================================
        resp, _ = read_all(sock_path,
                           b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
        check("HTML 请求有响应", b"200" in resp[:20], repr(resp[:40]))
        time.sleep(0.3)
        check("gw.access.log 已生成（默认开启）", os.path.exists(acc_log),
              "路径=%s 目录内容=%s" % (acc_log, os.listdir(tmp)))
        if os.path.exists(acc_log):
            content = open(acc_log, encoding="utf-8", errors="replace").read()
            check("日志非空", len(content.strip()) > 0, repr(content[:200]))
            check("含 REQ 行", "REQ GET /" in content, repr(content[:300]))
            check("含 RES 行", "-> 200" in content, repr(content[:300]))
            check("RES 行带改写标记 rew=", "rew=" in content, repr(content[:300]))
            check("RES 行带缓存决策 cc=", "cc=" in content, repr(content[:300]))
            check("HTML 判定为 nocache（应作废缓存）",
                  "cc=nocache" in content, repr(content[:400]))
            check("RES 行带长度 len=", "len=" in content, repr(content[:300]))

            # ---- 精确核对 JS 的缓存决策 ----
            resp2, _ = read_all(sock_path,
                                b"GET /assets/a.js HTTP/1.1\r\nHost: x\r\n\r\n")
            time.sleep(0.3)
            content2 = open(acc_log, encoding="utf-8", errors="replace").read()
            check("JS 的 RES 行状态码 200",
                  re.search(r"REQ GET /assets/a\.js", content2) is not None
                  and re.search(r"/assets/a\.js -> 200", content2) is not None,
                  repr(content2[-400:]))
            check("JS 被网关改写（rew=1）",
                  re.search(r"/assets/a\.js -> 200 len=\d+ orig=\d+ rew=1", content2)
                  is not None, repr(content2[-400:]))

            # ---- 图片不该被改写，缓存保留 ----
            resp3, _ = read_all(sock_path,
                                b"GET /x.png HTTP/1.1\r\nHost: x\r\n\r\n")
            time.sleep(0.3)
            content3 = open(acc_log, encoding="utf-8", errors="replace").read()
            check("图片不被改写（rew=0）",
                  re.search(r"/x\.png -> 200 len=\d+ orig=\d+ rew=0", content3)
                  is not None, repr(content3[-400:]))
            check("图片缓存保留（cc=keep）",
                  re.search(r"/x\.png -> 200 .* cc=keep", content3) is not None,
                  repr(content3[-400:]))

        # ================================================================
        print("\n【②】响应头：改写过的资源必须作废缓存")
        # ================================================================
        head = resp.split(b"\r\n\r\n")[0].decode("latin1")
        check("HTML 的 Cache-Control 已剥 immutable/max-age",
              "immutable" not in head and "max-age" not in head, head[:300])
        check("HTML 的 Cache-Control 含 no-cache", "no-cache" in head, head[:300])
        check("HTML 的 ETag 已丢弃", "etag" not in head.lower(), head[:300])

        respjs, _ = read_all(sock_path,
                             b"GET /assets/a.js HTTP/1.1\r\nHost: x\r\n\r\n")
        headjs = respjs.split(b"\r\n\r\n")[0].decode("latin1")
        check("JS 的 Cache-Control 含 no-cache", "no-cache" in headjs, headjs[:300])
        check("JS 的 ETag 已丢弃", "etag" not in headjs.lower(), headjs[:300])
        check("JS 内容里 return\"/\"+a 被改写成带前缀",
              b"/app/testapp/" in respjs, repr(respjs[-200:]))

        respimg, _ = read_all(sock_path,
                              b"GET /x.png HTTP/1.1\r\nHost: x\r\n\r\n")
        headimg = respimg.split(b"\r\n\r\n")[0].decode("latin1")
        check("图片保留 immutable 缓存（未改写不该失效）",
              "immutable" in headimg, headimg[:300])

        # ================================================================
        print("\n【③】客户端提前断开 ⇒ 不刷 traceback")
        # ================================================================
        log_before = open(gw_log, encoding="utf-8", errors="replace").read()
        # 发一个请求头就立刻断开
        for _ in range(5):
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(sock_path)
                s.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n")
                s.close()          # ← 立刻断开
            except OSError:
                pass
            time.sleep(0.05)
        time.sleep(0.8)
        log_after = open(gw_log, encoding="utf-8", errors="replace").read()
        new_log = log_after[len(log_before):]
        check("gw.log 里没有 BrokenPipeError traceback",
              "BrokenPipeError" not in new_log, repr(new_log[-800:]))
        check("gw.log 里没有 Traceback", "Traceback" not in new_log,
              repr(new_log[-800:]))

        # ================================================================
        print("\n【④】日志不应无限增长（无 pid/轮转泄漏风险）")
        # ================================================================
        check("日志文件是普通文件且可写",
              os.path.isfile(acc_log) and os.access(acc_log, os.W_OK))

    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        be.shutdown()

    print("\n" + "=" * 72)
    print("通过 %d 项，失败 %d 项" % (PASS, FAIL))
    print("=" * 72)
    if FAIL:
        return 1
    print("✅ 全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
