#!/usr/bin/env python3
# ⚠️⚠️ 已归档（v1.2.3, 2026-12-04）—— 不再进全量回归
#
# 为什么归档：
#   本脚本测的是**同源网关形态**的 cmd/main（wait_upstream 同步阻塞 31 秒
#   ⇒ 阻塞 appcenter 的 start ⇒ 服务行注册延迟 36 秒）。
#
#   v1.2.3 起**同源网关形态整个删除**（老板 2026-12-04 拍板）：
#     ① 网关的病根是「改写上游资源路径」⇒ 污染 SPA 路由基准 ⇒ 白屏（规则 77）
#     ② 直连形态的 cmd/main 是**空转脚本**（start/stop/status 都 exit 0）
#        ⇒ 没有 wait_upstream ⇒ 不存在同步阻塞
#     ③ 直连形态走 fnOS 原生 type=url + protocol/port + fnDomain
#        ⇒ 内外网自动分流，压根不需要「探测上游端口再启动」
#
#   ⇒ 被测对象（GW_MAIN_SCRIPT）已不存在，脚本必然失败 ⇒ 归档而非修。
#
# ★ 结论仍然有效（供后人参考）：
#   「36 秒服务行注册延迟」的**真因**是 cmd/main 同步阻塞，不是 appcenter 固有延迟。
#   直连形态虽无阻塞，但**首次安装仍可能有服务行注册延迟**
#   ⇒ publish_to_desktop 的校验轮询（3→5→7→9→10 退避，≤90s）必须保留。
#
# ★ 若要复活本脚本（验证直连形态的注册延迟）：
#   需改写为「造 N 个直连形态包 → 观察 appcenter.app_service 出现时间」
#   ⇒ 那是 NAS 实机实验脚本，不是离线回归。

# -*- coding: utf-8 -*-
"""NAS 实机 A/B 对照：**旧版 cmd/main** vs **新版 cmd/main** 的服务行注册延迟。

═══════════════════════════════════════════════════════════════════════
为什么做这个
═══════════════════════════════════════════════════════════════════════
第一轮 8 包实验（fnxtest01~08）用的是**旧版 cmd/main**（wait_upstream 同步阻塞
30 次 sleep = 31 秒）⇒ 观察到服务行滞后 ~36 秒。

第二轮（fnzdec*）用的是**新版 cmd/main**（探测改后台）⇒ 服务行 **0 秒**出现。

⇒ 两轮对比已强烈指向「36 秒来自 cmd/main 阻塞」。
本脚本做**严格 A/B**：同一份生产代码、同一批包名规则、同一端口，
唯一差异 = cmd/main 里探测是同步还是后台 ⇒ 把变量锁死。

═══════════════════════════════════════════════════════════════════════
怎么造「旧版 cmd/main」—— **不再用字符串替换还原**
═══════════════════════════════════════════════════════════════════════
🔴 2026-12-01 修正：上一版用「把新版模板字符串替换回旧版」来降级，
   既脆弱（漏一处就静默失配）又危险（重打包会丢 tar 权限位/owner/mtime）。

   **正确做法：从 git 的 v1.1.109 归档 commit 取原文**
   （commit e92f63a「chore(dist): 归档 v1.1.109 发布包」—— **绝对 sha，不写 HEAD**，
   理由见下方 OLD_REF 处的注释），
   git 里存着**真正的旧版 GW_MAIN_SCRIPT 原文** ⇒ 直接取出来用。

   ★ 只改这一处（GW_MAIN_SCRIPT），其余（manifest / ui / gw_proxy.py /
     包结构 / 权限位）完全一致 ⇒ 变量锁死且不碰打包逻辑。

   ⚠️ 上一版实验失败的真因**不是权限位**（实测 cmd/main 一直是 0755），
      而是**上传文件名与 --remote-path 不一致**：
      降级包写成 `<name>.fpk.old.fpk` ⇒ 远端文件名也带 `.old` ⇒
      而 --remote-path 指向 `<name>.fpk` ⇒ appcenter 找不到文件 ⇒
      `failed to inspect remote fpk ... file.prop response`。
      本版统一：上传文件名 == 安装时 --remote-path 的 basename。

用法：
  python3 verify/verify_nas_old_vs_new.py            # 离线自检（不连 NAS）
  python3 verify/verify_nas_old_vs_new.py --live     # NAS 实机对照实验
"""

import json
import os
import re
import subprocess
import sys
import tarfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(ROOT, "app", "ui")
sys.path.insert(0, UI)

FNOS = os.path.expanduser("~/.workbuddy/skills/fnos-cli/scripts/fnos-cli")
ENV = dict(os.environ)
ENV["no_proxy"] = "*"
ENV["NO_PROXY"] = "*"
HOST_ARGS = ["--profile", "home", "--host", "mynas.dpdns.org", "--port", "5443"]

# 两组都用**死端口**（1999x）—— 排除「端口是否存在」这个干扰变量
GROUPS = [
    ("old", "fnzold1", 19981),   # 旧版 cmd/main（同步阻塞）
    ("old", "fnzold2", 19982),
    ("new", "fnznew1", 19983),   # 新版 cmd/main（后台探测）
    ("new", "fnznew2", 19984),
]

# 旧版模板的来源 commit —— v1.1.109（chore(dist): 归档 v1.1.109 发布包）
#
# 🔴🔴🔴 必须是**绝对 commit sha**，不能写 "HEAD"：
#    HEAD 会随每次提交前进 ⇒ 一旦发布了新版本，HEAD 里已经是新模板
#    ⇒ `assert "wait_upstream() {" in old` 必然失败（2026-12-01 发布 v1.1.110 后踩到）
# ⇒ 钉死在 v1.1.109 的归档 commit 上，这个脚本才可长期复跑。
OLD_REF = "e92f63a"


# ---------------------------------------------------------------------------
# git 取旧版 GW_MAIN_SCRIPT
# ---------------------------------------------------------------------------
def _git_show(ref, path):
    p = subprocess.run(["git", "-C", ROOT, "show", "%s:%s" % (ref, path)],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError("git show %s:%s 失败：%s" % (ref, path, p.stderr.strip()))
    return p.stdout


def extract_main_script(src):
    """从 docker_desktop.py 源码里抠出 GW_MAIN_SCRIPT 的字符串内容。

    ★ 用「行首 GW_MAIN_SCRIPT = \"\"\" 到行首 \"\"\"」定位，
      不依赖任何行号（行号会随版本漂移）。
    """
    lines = src.split("\n")
    start = None
    for i, ln in enumerate(lines):
        if ln.startswith("GW_MAIN_SCRIPT = "):
            start = i
            break
    if start is None:
        raise RuntimeError("找不到 GW_MAIN_SCRIPT 定义")
    # 第一行自带 """#!/bin/bash
    body = [lines[start].split('"""', 1)[1]]
    for ln in lines[start + 1:]:
        if ln.startswith('"""'):
            break
        body.append(ln)
    else:
        raise RuntimeError("GW_MAIN_SCRIPT 没有正常结束")
    return "\n".join(body) + "\n"


def load_old_main_script():
    """取 v1.1.109 的旧版 cmd/main 模板。"""
    src = _git_show(OLD_REF, "app/ui/docker_desktop.py")
    old = extract_main_script(src)
    # 自检：必须是**同步阻塞**版本
    assert "wait_upstream() {" in old, "旧版模板里没有 wait_upstream()"
    assert "wait_upstream_async" not in old, "旧版模板里混进了新版函数名"
    assert "while [ $i -lt 30 ]; do" in old, "旧版模板循环上限不是 30"
    # ★ 旧版的同步调用形态是 `if ! wait_upstream; then ... fi`
    #   （v1.1.109 原文，不是 `wait_upstream ||`）
    assert "if ! wait_upstream; then" in old, "旧版模板不是同步调用"
    assert "( wait_upstream" not in old, "旧版模板里混进了后台调用"
    # 旧版 start_app 顺序：先 wait_upstream（阻塞），再起代理
    i_wait = old.index("if ! wait_upstream; then")
    i_proxy = old.index('nohup python3 "$PROXY"')
    assert i_wait < i_proxy, "旧版模板顺序不对（应先 wait_upstream 再起代理）"
    return old


def load_new_main_script():
    """取当前生产模板（新版，探测在后台）。"""
    import docker_desktop as dd
    new = dd.GW_MAIN_SCRIPT
    assert "wait_upstream_async() {" in new, "生产模板里没有 wait_upstream_async()"
    assert "( wait_upstream_async & )" in new, "生产模板没有后台调用"
    assert "while [ $i -lt 120 ]; do" in new, "生产模板循环上限不是 120"
    # 顺序约束：代理 pid 写入必须早于后台探测启动
    i_pid = new.index('echo "$pid" > "$PID_FILE"')
    i_probe = new.index("( wait_upstream_async & )")
    assert i_pid < i_probe, "生产模板顺序不对（探测必须在代理启动之后）"
    return new


# ---------------------------------------------------------------------------
# 造包
# ---------------------------------------------------------------------------
def build_one(dd, tag, name, port, outdir):
    """造一个包。old 组临时把 GW_MAIN_SCRIPT 换成旧版模板。"""
    import docker_desktop as dd

    fpk = os.path.join(outdir, "%s.fpk" % name)
    if os.path.exists(fpk):
        os.remove(fpk)
    original = dd.GW_MAIN_SCRIPT
    try:
        if tag == "old":
            dd.GW_MAIN_SCRIPT = load_old_main_script()
        ok, msg = dd.build_shell_fpk(name, name, port, fpk, desc="ab",
                                     version="1.0.0")
    finally:
        dd.GW_MAIN_SCRIPT = original
    if not ok:
        print("  ❌ %s 造包失败：%s" % (name, msg))
        return None
    return fpk


def inspect_fpk(fpk, expect_mode_exec=True):
    """检查 fpk 内 cmd/main 的权限位与探测形态。"""
    with tarfile.open(fpk) as tf:
        ti = tf.getmember("cmd/main")
        data = tf.extractfile("cmd/main").read().decode("utf-8")
    info = {
        "mode": ti.mode,
        "exec": bool(ti.mode & 0o111),
        "uid": ti.uid,
        "uname": ti.uname,
        "is_old": ("if ! wait_upstream; then" in data
                   and "wait_upstream_async" not in data),
        "is_new": ("( wait_upstream_async & )" in data),
        "size": ti.size,
    }
    return info


def make_pkgs():
    outdir = "/tmp/fnzab"
    os.makedirs(outdir, exist_ok=True)
    made = []
    for tag, name, port in GROUPS:
        fpk = build_one(None, tag, name, port, outdir)
        if not fpk:
            return []
        info = inspect_fpk(fpk)
        label = "旧(同步阻塞)" if tag == "old" else "新(后台)"
        ok_shape = (info["is_old"] if tag == "old" else info["is_new"])
        ok_exec = info["exec"]
        if not (ok_shape and ok_exec):
            print("  ❌ %s 包内形态不对：%s" % (name, info))
            return []
        print("  ✅ %-9s %-9s TARGET_PORT=%d  cmd/main=%s mode=%o uid=%d/%s"
              % (tag, name, port, label, info["mode"], info["uid"],
                 info["uname"]))
        made.append((tag, name, fpk, port))
    return made


# ---------------------------------------------------------------------------
# 离线自检（不连 NAS）
# ---------------------------------------------------------------------------
def offline_check():
    print("▶ 离线自检")
    checks = []

    def ck(desc, cond, extra=""):
        checks.append((desc, bool(cond), extra))

    try:
        old = load_old_main_script()
        ck("从 git %s 成功取出旧版 GW_MAIN_SCRIPT" % OLD_REF, True)
    except Exception as e:
        ck("从 git %s 取出旧版 GW_MAIN_SCRIPT" % OLD_REF, False, repr(e))
        old = ""

    try:
        new = load_new_main_script()
        ck("生产模板校验通过（后台探测 + 顺序正确）", True)
    except Exception as e:
        ck("生产模板校验通过（后台探测 + 顺序正确）", False, repr(e))
        new = ""

    ck("旧版是同步阻塞（if ! wait_upstream; then）",
       "if ! wait_upstream; then" in old and "( wait_upstream" not in old)
    ck("旧版循环上限 30（实测阻塞 ~31 秒）",
       "while [ $i -lt 30 ]; do" in old)
    ck("旧版 start_app 顺序 = 先 wait_upstream 再起代理",
       old.find("if ! wait_upstream; then") < old.find('nohup python3 "$PROXY"')
       if old else False)
    ck("新版是后台探测", "( wait_upstream_async & )" in new)
    ck("新版顺序 = 先写 PID_FILE 再后台探测",
       new.find('echo "$pid" > "$PID_FILE"') < new.find("( wait_upstream_async & )")
       if new else False)
    ck("新旧模板**有实质差异**（否则 A/B 无意义）", old != new)

    # 造包 + 权限自检
    try:
        pkgs = make_pkgs()
        ck("4 个实验包造包成功", len(pkgs) == 4)
        for tag, name, fpk, port in pkgs:
            info = inspect_fpk(fpk)
            ck("%s 的 cmd/main 可执行" % name, info["exec"],
               "mode=%o" % info["mode"])
            ck("%s 的 cmd/main owner=root/root" % name,
               info["uid"] == 0 and info["uname"] in ("root", ""),
               "uid=%d uname=%s" % (info["uid"], info["uname"]))
            ck("%s 的 cmd/main 形态=%s" % (name, tag),
               info["is_old"] if tag == "old" else info["is_new"])
            # ★ 上传文件名必须 == 安装时 --remote-path 的 basename
            ck("%s 上传文件名与 --remote-path 一致" % name,
               os.path.basename(fpk) == "%s.fpk" % name,
               os.path.basename(fpk))
    except Exception as e:
        ck("造包流程", False, repr(e))

    print()
    ok = 0
    for desc, good, extra in checks:
        print("  %s %s%s" % ("✅" if good else "❌", desc,
                              ("  ← " + extra) if (extra and not good) else ""))
        ok += 1 if good else 0
    print("\n  通过 %d / %d" % (ok, len(checks)))
    return 0 if ok == len(checks) else 1


# ---------------------------------------------------------------------------
# NAS 实机实验
# ---------------------------------------------------------------------------
def _bare(cmd, timeout):
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=ENV)
    return p.returncode, p.stdout or "", p.stderr or ""


def refresh():
    return _bare([FNOS] + HOST_ARGS + ["login", "--refresh"], 60)


def run(cmd, timeout=120):
    full = [FNOS] + HOST_ARGS + cmd
    rc, out, err = _bare(full, timeout)
    if "invalid refresh token" in (out + err) or "oauthapi/refresh failed" in (out + err):
        refresh()
        rc, out, err = _bare(full, timeout)
    return rc, out, err


def install(pkgs):
    """上传并安装。

    ⚠️ 上传文件名必须与 --remote-path 的 basename **完全一致**，
       否则 appcenter 找不到文件 ⇒ `failed to inspect remote fpk`。
    """
    for tag, name, fpk, port in pkgs:
        remote = "/vol1/1000/%s.fpk" % name
        # 先清同名残留（规则：同名 -tpk 会让安装报 code:10233）
        run(["file", "rm", "/vol1/appcenter-downloads/%s-1.0.0-tpk" % name,
             "--yes"], timeout=60)
        rc, out, err = run(["file", "upload", "/vol1/1000", fpk,
                            "--overwrite", "replace", "--yes"], timeout=120)
        if rc != 0:
            print("  %-9s 上传失败 rc=%s %s" % (name, rc, (out or err).strip()[:90]))
            continue
        # ★ 复核远端确实存在且大小一致（避免又出现「名字对不上」）
        rc2, out2, _ = run(["file", "ls", "/vol1/1000"], timeout=60)
        listed = ("%s.fpk" % name) in (out2 or "")
        print("  %-9s 上传完成，远端可见=%s" % (name, listed))
        rc, out, err = run(["app", "install-fpk", "--remote-path", remote,
                            "--volume-id", "1", "--yes"], timeout=240)
        print("  %-9s 安装 rc=%s %s" % (name, rc, (out or err).strip().split("\n")[0][:80]))


def poll_one(name, total_sec=300, interval=3):
    """只盯一个包的服务行，返回首次出现时刻（相对安装完成）。

    🔴 2026-12-01 修正：**必须逐个包串行测量**。
       上一版把 4 个包一起装再一起轮询 ⇒ 旧版包各阻塞 30 秒，
       appcenter 后台串行执行安装任务时队列被推后 ⇒ 测量窗口被污染
       （实测旧版组 180 秒内服务行「完全没出现」，反而比第一轮
        的 36 秒迟到更离谱 ⇒ 那是并发污染，不是真实行为）。
    """
    t0 = time.time()
    while time.time() - t0 < total_sec:
        elapsed = time.time() - t0
        rc, out, err = run(["app", "service", "list"], timeout=60)
        if rc == 0:
            try:
                data = json.loads(out)
                for it in data.get("list") or []:
                    if (it.get("serviceName") or "") == "%s.main" % name:
                        return elapsed
            except Exception:
                pass
        time.sleep(interval)
    return None


def analyze(first_seen):
    print("\n" + "=" * 70)
    print("判定（旧版 cmd/main vs 新版 cmd/main）")
    print("=" * 70)
    print("\n  安装完成 → 服务行出现 的等待时长：")
    for tag, name, _ in GROUPS:
        v = first_seen.get(name)
        label = "旧版(同步阻塞30s)" if tag == "old" else "新版(后台探测)"
        print("    %-9s %-20s %s" % (name, label,
                                    ("%5.0f 秒" % v) if v is not None else "未出现"))
    old = [first_seen[n] for t, n, _ in GROUPS
           if t == "old" and first_seen.get(n) is not None]
    new = [first_seen[n] for t, n, _ in GROUPS
           if t == "new" and first_seen.get(n) is not None]
    if old and new:
        mo, mn = sum(old) / len(old), sum(new) / len(new)
        print("\n  旧版平均 %.0f 秒 / 新版平均 %.0f 秒" % (mo, mn))
        if mo - mn >= 15:
            print("  ⇒ ★★★ 假设 B **完全证实**：36 秒延迟来自 cmd/main 的同步阻塞")
            print("     ⇒ v1.1.110 的修复 A（探测改后台）**直接命中根因**")
        elif abs(mo - mn) < 8:
            print("  ⇒ 假设 A 成立：appcenter 有固有延迟，cmd/main 无关")
        else:
            print("  ⇒ 有差异但不足以定论")
    elif new and not old:
        print("\n  ⇒ 旧版组服务行**完全没出现** ⇒ 阻塞把 appcenter 堵死了")
        print("     ⇒ 更强地支持假设 B（cmd/main 同步阻塞是元凶）")
    else:
        print("\n  ⚠️ 数据不全（old=%d / new=%d）" % (len(old), len(new)))


def cleanup():
    print("\n▶ 清理实验残留")
    for tag, name, _ in GROUPS:
        run(["app", "stop", name, "--yes"], timeout=60)
    for tag, name, _ in GROUPS:
        rc, out, err = run(["app", "uninstall", name, "--yes"], timeout=120)
        print("  卸载 %-9s rc=%s %s" % (name, rc, (out or err).strip().split("\n")[0][:60]))
    for tag, name, _ in GROUPS:
        run(["file", "rm", "/vol1/1000/%s.fpk" % name, "--yes"], timeout=60)
        run(["file", "rm", "/vol1/appcenter-downloads/%s-1.0.0-tpk" % name,
             "--yes"], timeout=60)
    # 终检：服务行与应用列表里不应再有 fnzold/fnznew
    rc, out, err = run(["app", "service", "list"], timeout=60)
    try:
        data = json.loads(out)
        left = [it.get("serviceName") for it in (data.get("list") or [])
                if "fnzold" in (it.get("serviceName") or "")
                or "fnznew" in (it.get("serviceName") or "")]
    except Exception:
        left = ["<parse failed>"]
    print("  服务行残留：%s" % (left if left else "无 ✅"))


def main():
    if "--live" not in sys.argv:
        return offline_check()
    print("▶ 造包（唯一变量 = cmd/main 的探测方式）")
    pkgs = make_pkgs()
    if not pkgs:
        return 2
    print("\n▶ ★ 串行安装 + 逐个单独计时（避免并发污染测量）")
    first_seen = {}
    for tag, name, fpk, port in pkgs:
        print("\n  ── %s / %s（TARGET_PORT=%d）──" % (tag, name, port))
        remote = "/vol1/1000/%s.fpk" % name
        run(["file", "rm", "/vol1/appcenter-downloads/%s-1.0.0-tpk" % name,
             "--yes"], timeout=60)
        rc, out, err = run(["file", "upload", "/vol1/1000", fpk,
                            "--overwrite", "replace", "--yes"], timeout=120)
        if rc != 0:
            print("    上传失败 rc=%s %s" % (rc, (out or err).strip()[:90]))
            continue
        rc, out, err = run(["app", "install-fpk", "--remote-path", remote,
                            "--volume-id", "1", "--yes"], timeout=240)
        print("    安装 rc=%s %s" % (rc, (out or err).strip().split("\n")[0][:70]))
        elapsed = poll_one(name, total_sec=300, interval=3)
        first_seen[name] = elapsed
        if elapsed is None:
            print("    ⚠️ 300 秒内服务行未出现")
        else:
            print("    ✅ 服务行出现：+%.0f 秒" % elapsed)
        # 装完立刻卸载，避免残留影响下一个包
        run(["app", "stop", name, "--yes"], timeout=60)
        rc, out, err = run(["app", "uninstall", name, "--yes"], timeout=120)
        print("    已卸载 %s（rc=%s）" % (name, rc))
        run(["file", "rm", "/vol1/1000/%s.fpk" % name, "--yes"], timeout=60)
        run(["file", "rm", "/vol1/appcenter-downloads/%s-1.0.0-tpk" % name,
             "--yes"], timeout=60)
    analyze(first_seen)
    print("\n▶ 清理")
    cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
