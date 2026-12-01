#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""NAS 残留清理：**只删我（阿策）在 NAS 上造的东西**，老板自己的一个不动。

═══════════════════════════════════════════════════════════════════════
安全边界（老板铁律：NAS 上我产生的一切，收尾必须全清）
═══════════════════════════════════════════════════════════════════════
本脚本**不做全盘扫描**，只在两个**固定白名单目录**里按**名字前缀**删：

  ① /vol1/1000/.nas-probe/           ← 整个目录都是我造的探针目录
  ② /vol1/1000/ 下名字匹配下列前缀的散落文件：
       fnzdec_log.py / fnxtest* / fnzold* / fnznew* / fnzab*
  ③ /vol1/appcenter-downloads/ 下名字匹配：
       fnxtest*-tpk / fnzold*-tpk / fnznew*-tpk / fnzdec*-tpk

⚠️ **绝不碰**老板的产物：
   privatebook-* / fnstyle-dk-* / trim.*  / 老板自己的业务容器与壳应用
⚠️ 绝不遍历全盘、绝不用通配符 rm、绝不动非白名单目录。

用法：python3 verify/cleanup_nas_probe_residue.py --dry-run
      python3 verify/cleanup_nas_probe_residue.py --yes
"""

import json
import os
import subprocess
import sys

FNOS = os.path.expanduser("~/.workbuddy/skills/fnos-cli/scripts/fnos-cli")
ENV = dict(os.environ)
ENV["no_proxy"] = "*"
ENV["NO_PROXY"] = "*"
HOST_ARGS = ["--profile", "home", "--host", "mynas.dpdns.org", "--port", "5443"]

# /vol1/1000 下我造的散落文件（**精确名单/前缀**，不匹配老板的任何东西）
VOL1000_PREFIXES = (
    "fnzdec_", "fnzdec", "fnxtest", "fnzold", "fnznew", "fnzab",
    "fnprobe", "fnwin", "fnall", "fnstr", "fnglibc", "fnburst", "xtres",
)
# appcenter-downloads 下我造的解包残留
DL_PREFIXES = ("fnxtest", "fnzold", "fnznew", "fnzdec")

# 老板的产物（**保护名单**，命中就跳过）
PROTECT = ("privatebook", "fnstyle-dk-", "fnstyle", "trim.")


def _bare(cmd, timeout):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=ENV)
    return p.returncode, p.stdout or "", p.stderr or ""


def run(cmd, timeout=120):
    full = [FNOS] + HOST_ARGS + cmd
    rc, out, err = _bare(full, timeout)
    if "invalid refresh token" in (out + err) or "oauthapi/refresh failed" in (out + err):
        _bare([FNOS] + HOST_ARGS + ["login", "--refresh"], 60)
        rc, out, err = _bare(full, timeout)
    return rc, out, err


def is_mine(name):
    """判断某个条目是不是我造的。"""
    if any(name.startswith(p) for p in PROTECT):
        return False
    if name.startswith(VOL1000_PREFIXES):
        return True
    if name.startswith("fnzdec_log"):
        return True
    return False


def ls(path):
    rc, out, err = run(["file", "ls", path], timeout=60)
    if rc != 0:
        return []
    try:
        return json.loads(out) or []
    except Exception:
        return []


def plan():
    """列出待删项（不执行）。"""
    plan_list = []

    # ① .nas-probe 整个目录（我造的探针目录）
    for it in ls("/vol1/1000/.nas-probe"):
        n = it.get("name") or ""
        if n:
            plan_list.append(("/vol1/1000/.nas-probe/%s" % n, "探针文件"))

    # ② /vol1/1000 下我造的散落文件
    for it in ls("/vol1/1000"):
        n = it.get("name") or ""
        if not n or n in (".nas-probe", "dockers"):
            continue
        if is_mine(n):
            plan_list.append(("/vol1/1000/%s" % n, "散落文件"))

    # ③ appcenter-downloads 下我造的 -tpk
    for it in ls("/vol1/appcenter-downloads"):
        n = it.get("name") or ""
        if not n:
            continue
        if any(n.startswith(p) for p in PROTECT):
            continue
        if any(n.startswith(p) for p in DL_PREFIXES):
            plan_list.append(("/vol1/appcenter-downloads/%s" % n, "解包残留"))

    return plan_list


def do_clean(dry=True):
    items = plan()
    print("▶ 待清理 %d 项" % len(items))
    for path, kind in items:
        print("  [%s] %s" % (kind, path))
    if dry:
        print("\n  （dry-run，未执行任何删除）")
        return 0
    ok = 0
    fail = []
    for path, kind in items:
        rc, out, err = run(["file", "rm", path, "--yes"], timeout=60)
        if rc == 0:
            ok += 1
        else:
            fail.append((path, (out or err).strip()[:100]))
    print("\n  删除 %d / %d" % (ok, len(items)))
    for p, e in fail:
        print("  ❌ %s ← %s" % (p, e))

    # 终检
    print("\n▶ 终检")
    left = []
    for it in ls("/vol1/1000/.nas-probe"):
        left.append("/vol1/1000/.nas-probe/%s" % (it.get("name") or ""))
    for it in ls("/vol1/1000"):
        n = it.get("name") or ""
        if n and n != ".nas-probe" and n != "dockers" and is_mine(n):
            left.append("/vol1/1000/%s" % n)
    for it in ls("/vol1/appcenter-downloads"):
        n = it.get("name") or ""
        if n and not any(n.startswith(p) for p in PROTECT) \
                and any(n.startswith(p) for p in DL_PREFIXES):
            left.append("/vol1/appcenter-downloads/%s" % n)
    print("  我造的残留：%s" % (left if left else "无 ✅"))

    # 老板的产物必须还在
    print("\n▶ 老板产物保护检查")
    boss = [it.get("name") for it in ls("/vol1/appcenter-downloads")
            if any((it.get("name") or "").startswith(p) for p in PROTECT)]
    print("  appcenter-downloads 里老板的包：%s" % (boss if boss else "⚠️ 未找到"))
    return 0 if not left else 1


def main():
    dry = "--yes" not in sys.argv
    return do_clean(dry=dry)


if __name__ == "__main__":
    sys.exit(main())
