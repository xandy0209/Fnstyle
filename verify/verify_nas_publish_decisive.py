#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NAS 实机决定性实验：区分「appcenter 固有延迟」vs「cmd/main 阻塞」。

═══════════════════════════════════════════════════════════════════════
背景
═══════════════════════════════════════════════════════════════════════
第一轮 8 包实验（fnxtest01~08）观察到服务行滞后 ~36 秒，最初判为
「appcenter 固有延迟」。复盘发现那批包 TARGET_PORT 全指向**不存在的端口**
⇒ cmd/main 的 wait_upstream() 同步阻塞 31 秒 ⇒ 36 = 31 + 5~6 可完全解释。

两个假设都能解释现象，但**修复方式不同** ⇒ 必须做能区分它们的实验。

═══════════════════════════════════════════════════════════════════════
实验设计（唯一变量 = TARGET_PORT 指向的端口是否真实存在）
═══════════════════════════════════════════════════════════════════════
  A 组（死端口）：TARGET_PORT = 1999x（保证没人监听）
  B 组（活端口）：TARGET_PORT = 5244（openlist 真实在跑）

  判定：
    A 组间隔 ≫ B 组间隔 ⇒ **假设 B 成立**（36 秒来自 cmd/main 阻塞）
    A、B 组间隔相同     ⇒ **假设 A 成立**（appcenter 固有延迟）

  ★ 关键：**用生产的 build_shell_fpk 造包**，只改 TARGET_PORT，
    保证除端口外完全一致。

用法：python3 verify/verify_nas_publish_decisive.py --live
"""

import json
import os
import subprocess
import sys
import time

def _safe_unlink(path):
    """删文件；**吞掉一切异常（含 SystemExit）**。

    ⚠️ v1.2.22：WorkBuddy broker 的批量删除闸门在同一回合删除数达阈值时
    抛 SystemExit（BaseException）⇒ `except Exception` 抓不到
    ⇒ 探针会被强行中断、连汇总都不打印 ⇒ 被跑批器误判成回归。
    ⇒ 清理失败绝不能改变探针结论（宁可留临时文件）。
    """
    try:
        if os.path.exists(path) or os.path.islink(path):
            os.unlink(path)
    except BaseException:
        pass


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(ROOT, "app", "ui")
sys.path.insert(0, UI)

FNOS = os.path.expanduser("~/.workbuddy/skills/fnos-cli/scripts/fnos-cli")
ENV = dict(os.environ)
ENV["no_proxy"] = "*"
ENV["NO_PROXY"] = "*"
HOST_ARGS = ["--profile", "home", "--host", "mynas.dpdns.org", "--port", "5443"]

LIVE_PORT = 5244          # openlist 真实端口
DEAD_PORTS = (19991, 19992)
PKGS = [
    ("fnzdeca1", DEAD_PORTS[0]),
    ("fnzdeca2", DEAD_PORTS[1]),
    ("fnzdecb1", LIVE_PORT),
    ("fnzdecb2", LIVE_PORT),
]


def _bare(cmd, timeout):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=ENV)
    return p.returncode, p.stdout or "", p.stderr or ""


def refresh():
    """显式刷新 token。

    ⚠️ fnos-cli 的 access token 有效期约 2 分钟；过期时自动刷新会**轮换**
       refresh token ⇒ 密集调用会撞车（`invalid refresh token`）。
    ⇒ 策略：**每次 CLI 调用前都先 refresh 一次**，串行执行，绝不并发。
    """
    return _bare([FNOS] + HOST_ARGS + ["login", "--refresh"], 60)


def run(cmd, timeout=120):
    """执行一个 fnos-cli 命令（自动补上 --profile/--host/--port）。

    ★ 每次调用前都 refresh —— 宁可多一次往返，也不能撞 token 轮换。
    """
    full = [FNOS] + HOST_ARGS + cmd
    rc, out, err = _bare(full, timeout)
    if "invalid refresh token" in (out + err) or "oauthapi/refresh failed" in (out + err):
        refresh()
        rc, out, err = _bare(full, timeout)
    return rc, out, err


def make_pkgs():
    """用生产 build_shell_fpk 造 4 个包（只有 TARGET_PORT 不同）。"""
    import docker_desktop as dd
    outdir = "/tmp/fnzdec"
    os.makedirs(outdir, exist_ok=True)
    made = []
    for name, port in PKGS:
        fpk = os.path.join(outdir, "%s.fpk" % name)
        if os.path.exists(fpk):
            _safe_unlink(fpk)
        ok, msg = dd.build_shell_fpk(name, name, port, fpk, desc="decisive",
                                     version="1.0.0")
        if not ok:
            print("  ❌ %s 造包失败：%s" % (name, msg))
            return []
        made.append((name, fpk, port))
        print("  ✅ %-10s TARGET_PORT=%d" % (name, port))
    return made


def install(pkgs):
    """⚠️ 三个 CLI 语法规避（实测踩坑）：
       ① `install-fpk` 的 localFile 与 --remote-path **互斥**
          ⇒ 必须先 file upload，再用 --remote-path 指向它
       ② `file upload` 参数顺序是 **<remoteDir> <localFile>**（容易搞反）
       ③ 写操作要 **--yes**
    """
    for name, fpk, port in pkgs:
        remote_dir = "/vol1/1000"
        rc, out, err = run(["file", "upload", remote_dir, fpk,
                            "--overwrite", "replace", "--yes"], timeout=120)
        if rc != 0:
            print("  %-10s 上传失败 rc=%s %s" % (name, rc, (out or err).strip()[:90]))
            continue
        rc, out, err = run(["app", "install-fpk",
                            "--remote-path", "/vol1/1000/%s.fpk" % name,
                            "--volume-id", "1", "--yes"], timeout=180)
        print("  %-10s rc=%s %s" % (name, rc, (out or err).strip().split("\n")[0][:90]))
        time.sleep(1)


def read_service_rows(names):
    """用 `app service list` 查服务行（比 Docker 挂载简单得多）。

    ⚠️ 这是**服务行是否已注册**的最直接判据 ——
       与生产代码 `_check_service_registered()` 查的是同一张表。"""
    rc, out, err = run(["app", "service", "list"], timeout=60)
    if rc != 0:
        print("  ❌ app service list 失败 rc=%s %s" % (rc, (out or err).strip()[:150]))
        return None
    try:
        data = json.loads(out)
    except Exception as e:
        print("  ❌ 解析失败 %r" % (e,))
        return None
    got = {}
    for it in data.get("list") or []:
        sn = it.get("serviceName") or ""
        for n in names:
            if sn == "%s.main" % n:
                got.setdefault(n, []).append(it.get("appID"))
    return got


def poll_service_rows(names, total_sec=120, interval=5):
    """每 interval 秒查一次服务行，记录每个包**首次出现**的时刻。"""
    t0 = time.time()
    first_seen = {}
    while time.time() - t0 < total_sec:
        elapsed = time.time() - t0
        got = read_service_rows(names)
        if got:
            for n, _ in got.items():
                if n not in first_seen:
                    first_seen[n] = elapsed
                    print("    %-10s 服务行出现（+%.0f 秒）" % (n, elapsed))
            if len(first_seen) == len(names):
                break
        time.sleep(interval)
    return first_seen


def analyze(first_seen):
    print("\n" + "=" * 68)
    print("判定")
    print("=" * 68)
    if not first_seen:
        print("  无数据（服务行始终没出现）")
        return
    print("\n  安装完成 → 服务行出现 的等待时长：")
    for name, _ in PKGS:
        if name in first_seen:
            grp = "A组(死端口)" if name.startswith("fnzdeca") else "B组(活端口)"
            print("    %-10s %-12s %5.0f 秒" % (name, grp, first_seen[name]))
        else:
            print("    %-10s %-12s   未出现" % (name, ""))
    a = [first_seen[n] for n, _ in PKGS
         if n.startswith("fnzdeca") and n in first_seen]
    b = [first_seen[n] for n, _ in PKGS
         if n.startswith("fnzdecb") and n in first_seen]
    if a and b:
        ma, mb = sum(a) / len(a), sum(b) / len(b)
        print("\n  A组(死端口) 平均 %.0f 秒 / B组(活端口) 平均 %.0f 秒" % (ma, mb))
        if ma - mb >= 15:
            print("  ⇒ ★★ 假设 B 成立：延迟主要来自 cmd/main 的 wait_upstream 同步阻塞")
        elif abs(ma - mb) < 8:
            print("  ⇒ ★★ 假设 A 成立：appcenter 有固有延迟，与端口无关")
        else:
            print("  ⇒ 两组有差异但不足以定论（需要更多样本）")
    print("\n  ★ 无论哪个成立，v1.1.110 已把两者都修了（双保险）：")
    print("     A：cmd/main 上游探测改后台 ⇒ start 立即返回")
    print("     B：发布流程服务行校验改轮询等待 ⇒ 迟到也能等到")


def cleanup():
    """清掉本实验产生的所有东西（老板铁律：NAS 上我产生的东西必须全删）。"""
    print("\n▶ 清理实验残留")
    for name, _ in PKGS:
        run(["app", "stop", name, "--yes"], timeout=60)
    for name, _ in PKGS:
        rc, out, err = run(["app", "uninstall", name, "--yes"], timeout=120)
        print("  卸载 %-10s rc=%s %s" % (name, rc, (out or err).strip().split("\n")[0][:70]))
    # 上传的 fpk 也要删
    for name, _ in PKGS:
        run(["file", "rm", "/vol1/1000/%s.fpk" % name, "--yes"], timeout=60)
    # appcenter 解包出来的 -tpk 残留也要删
    for name, _ in PKGS:
        run(["file", "rm", "/vol1/appcenter-downloads/%s-1.0.0-tpk" % name,
             "--yes"], timeout=60)


def main():
    live = "--live" in sys.argv
    if not live:
        print(__doc__)
        return 0
    print("▶ 造包")
    pkgs = make_pkgs()
    if not pkgs:
        return 2
    print("\n▶ 安装")
    install(pkgs)
    print("\n▶ 轮询服务行（最长 150 秒）")
    first_seen = poll_service_rows([n for n, _ in PKGS], total_sec=150, interval=5)
    analyze(first_seen)
    print("\n▶ 清理")
    cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
