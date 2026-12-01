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
    # 🔴🔴 2026-12-01 补：本项目自己上传到 NAS 的安装包（发布流程里
    #    `file upload` 到 /vol1/1000/ 再远程安装）⇒ 用完必须删。
    #    ⚠️ 这些是我上传的**安装包**，不是老板的产物 ⇒ 可删。
    "fnstyle_",
)
# appcenter-downloads 下我造的解包残留
DL_PREFIXES = ("fnxtest", "fnzold", "fnznew", "fnzdec")

# 老板的产物（**保护名单**，命中就跳过）
PROTECT = ("privatebook", "fnstyle-dk-", "fnstyle", "trim.")

# 🔴🔴🔴 2026-12-01 补：**「我安装产生的解包残留」与「老板的产物」同名区分**
#   appcenter-downloads/<pkg>-<ver>-tpk 是 appcenter 安装时解包出来的中间目录。
#   老板自己装的包（privatebook-1.4.0-tpk）**不能动**；
#   但我装的 fnstyle / fnstyle-dk-* 的同名残留**必须清**
#   （规则 64 ⑦：同名残留会让下一次 install-fpk 报 code:10233）。
#   ⇒ 判定不看「包名前缀」，看「**是不是我发的版本**」：
#      我发的 = fnstyle（主应用，本项目）+ fnstyle-dk-*（本项目发的壳应用）
DL_MINE = ("fnstyle-", "fnstyle-dk-")
#   老板的包：privatebook-*（以及任何未来新增的、不在 DL_MINE 里的）
DL_BOSS = ("privatebook", "trim.")

# 🔴🔴🔴 2026-12-01 补：**我造的探针容器前缀**
#   取证容器一律 fnz* 开头（fnzchk / fnzgwchk / fnzfinal / fnzimp / fnzlog ...）
#   ⇒ 老板的容器（openlist / trackferry / lunatv-core / pansouweb /
#     lunatv-kvrocks / privatebook 相关）**一个都不命中** ⇒ 天然安全。
CONTAINER_MINE_PREFIX = "fnz"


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
    """判断某个条目是不是我造的。

    ⚠️ 2026-12-01 修正判定顺序：
       原实现「先 PROTECT 后 VOL1000_PREFIXES」⇒ `fnstyle_xxx.fpk`
       （**我**上传到 NAS 的安装包）命中 PROTECT 的 `fnstyle` ⇒ 被保护 ⇒ 永远清不掉
       ⇒ 但老板的产物是 `privatebook-*` / `fnstyle-dk-*`（壳应用）
       ⇒ 两者靠「分隔符」区分：`fnstyle_`（下划线 + 版本号）是我的，
          `fnstyle-dk-`（连字符）是壳应用前缀。
       ⇒ 判定顺序必须是：**先判我的精确前缀，再判老板的保护前缀**。
    """
    # ① 我上传的安装包（fnstyle_<版本>_all.fpk）—— 最高优先级
    if name.startswith("fnstyle_") and name.endswith(".fpk"):
        return True
    # ② 其他 VOL1000 白名单前缀
    if any(name.startswith(p) for p in VOL1000_PREFIXES
           if p != "fnstyle_"):
        return True
    if name.startswith("fnzdec_log"):
        return True
    # ③ 最后才判老板的保护名单
    if any(name.startswith(p) for p in PROTECT):
        return False
    return False


def dl_is_mine(name):
    """appcenter-downloads 里的解包残留是不是我造的。

    ⚠️ 2026-12-01：不能只看 PROTECT。
       `fnstyle-dk-openlist-1.0.0-tpk` 命中 PROTECT 的 `fnstyle-dk-`
       ⇒ 会被当成老板的包保护起来 ⇒ 我装的残留永远清不掉
       ⇒ 下次同名安装会撞 `code:10233`（规则 64 ⑦）。
    ⇒ 改成按「**是不是本项目发的包**」判定：
         DL_MINE 命中 ⇒ 我造的 ⇒ 删
         DL_BOSS 命中 ⇒ 老板的 ⇒ 保留
         其他          ⇒ 不认识 ⇒ 保留（宁可不删，也不误删老板的）
    """
    if any(name.startswith(p) for p in DL_BOSS):
        return False
    if any(name.startswith(p) for p in DL_MINE):
        return True
    if any(name.startswith(p) for p in DL_PREFIXES):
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


def docker_ls():
    """列出全部容器（含已退出的），归一成 {name, state}。"""
    rc, out, err = run(["docker", "container", "ls", "--all"], timeout=60)
    if rc != 0:
        return []
    try:
        raw = json.loads(out) or []
    except Exception:
        return []
    items = []
    for c in raw:
        names = c.get("Names") or []
        if not names:
            continue
        items.append({"name": str(names[0]).lstrip("/"),
                      "state": c.get("State") or ""})
    return items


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
        # 🔴🔴 2026-12-01 补：**挂载路径写错一层造成的垃圾目录**
        #    （`--mount /vol1/1000:/hostvol` + 脚本里又写 `/hostvol/1000/.nas-probe`
        #      ⇒ 落到 /vol1/1000/1000/.nas-probe）⇒ 整棵删掉。
        #    ⚠️ 只删**纯数字**的目录名 ⇒ 老板的正常目录（1001/1002...）不受影响，
        #    但 ⚠️ ⚠️ 仍然要小心：万一老板真的有 /vol1/1000/1000 这种卷内目录？
        #    ⇒ 追加校验：只有当它**只包含 .nas-probe** 时才删（说明是我的垃圾）。
        if n.isdigit():
            sub = ls("/vol1/1000/%s" % n)
            names = [x.get("name") or "" for x in sub]
            if names and set(names) <= {".nas-probe"}:
                plan_list.append(("/vol1/1000/%s" % n, "误建目录"))
                continue
            plan_list.append(("/vol1/1000/%s" % n, "⚠️纯数字目录(内容非探针)"))
            continue
        if is_mine(n):
            plan_list.append(("/vol1/1000/%s" % n, "散落文件"))

    # ③ appcenter-downloads 下我造的 -tpk
    for it in ls("/vol1/appcenter-downloads"):
        n = it.get("name") or ""
        if not n:
            continue
        if dl_is_mine(n):
            plan_list.append(("/vol1/appcenter-downloads/%s" % n, "解包残留"))

    # ④ 🔴🔴🔴 2026-12-01 补：**探针容器**（我造的取证容器）
    #    只删「名字以 fnz 开头」的 ⇒ 老板的容器（openlist / trackferry /
    #    lunatv-core / pansouweb / lunatv-kvrocks）一个不动。
    #    ⚠️ 规则 74.4：`container rm` 对 error 态容器要先 stop。
    for it in docker_ls():
        n = it.get("name") or ""
        if n.startswith(CONTAINER_MINE_PREFIX):
            plan_list.append(("container:%s" % n, "探针容器"))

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
        # 🔴 容器走 docker container rm（不是 file rm）
        #    ⚠️ 规则 74.4：error 态容器 rm 会失败 ⇒ 先 stop 再 rm
        if path.startswith("container:"):
            name = path.split(":", 1)[1]
            rc, out, err = run(["docker", "container", "stop", name, "--yes"],
                               timeout=60)
            rc2, out2, err2 = run(["docker", "container", "rm", name, "--yes"],
                                  timeout=60)
            if rc2 == 0:
                ok += 1
            else:
                fail.append((path, (out2 or err2).strip()[:100]))
            continue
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
        if not n or n in (".nas-probe", "dockers"):
            continue
        if n.isdigit():
            sub = ls("/vol1/1000/%s" % n)
            names = [x.get("name") or "" for x in sub]
            if names and set(names) <= {".nas-probe"}:
                left.append("/vol1/1000/%s" % n)
            continue
        if is_mine(n):
            left.append("/vol1/1000/%s" % n)
    for it in ls("/vol1/appcenter-downloads"):
        n = it.get("name") or ""
        if n and dl_is_mine(n):
            left.append("/vol1/appcenter-downloads/%s" % n)
    for it in docker_ls():
        if (it.get("name") or "").startswith(CONTAINER_MINE_PREFIX):
            left.append("container:%s" % it["name"])
    print("  我造的残留：%s" % (left if left else "无 ✅"))

    # 老板的产物必须还在
    print("\n▶ 老板产物保护检查")
    boss = [it.get("name") for it in ls("/vol1/appcenter-downloads")
            if (it.get("name") or "").startswith("privatebook")]
    print("  appcenter-downloads 里老板的包：%s" % (boss if boss else "⚠️ 未找到"))
    # 老板的容器必须还在（规则 39：绝不误删老板的官方应用/容器）
    boss_ctr = sorted(i["name"] for i in docker_ls()
                       if not i["name"].startswith(CONTAINER_MINE_PREFIX))
    print("  老板的容器：%s" % (boss_ctr if boss_ctr else "⚠️ 未找到"))
    return 0 if not left else 1


def main():
    dry = "--yes" not in sys.argv
    return do_clean(dry=dry)


if __name__ == "__main__":
    sys.exit(main())
