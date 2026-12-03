#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""verify_docker_desktop_version_gate.py —— 桌面入口版本闸门 + 升级自动收尾回归

背景（v1.2.0 产品化）
--------------------
壳应用 fpk 内部**打进了一份** gw_proxy.py。主应用升级会修好 gw_proxy.py，
但**已安装的壳还是旧的那份** ⇒ 客户机上「OpenList 点开白屏 / 样式丢失」
会复现，且客户完全不知情。

⇒ v1.2.0 的三道防线：
   ① **版本闸门**：publish_to_desktop 发布前比对哈希，落后则拒绝发布
   ② **自动重发**：refresh_published_shells() 扫描落后壳并重发
   ③ **升级后自动收尾**：cmd/post_upgrade.sh 在 upgrade_callback 里派发
      ①② + **重新下发个性化设置**（因为 fnOS 升级=先卸载+再安装，
      卸载会把系统样式还原掉，不重新下发的话用户升级完样式是「没应用」的）

本脚本锁住的行为：
   ① 哈希一致 ⇒ 放行；不一致 ⇒ 拦住；读不到 ⇒ 拦住
   ①' ★ v1.2.1 修正：**壳【不存在】⇒ 放行**（首次发布的正确行为）
        真机事故（2026-12-04 老板 NAS）：要发布**从未发布过**的 openlist
        ⇒ 旧代码把「壳不存在」误判成「壳落后」⇒ 拦截首次发布
        ⇒ 报错文案「桌面入口版本过旧」完全是误导（根本没有旧入口）。
   ② 闸门拦住时**不产生任何临时文件**
   ③ refresh_published_shells 是**幂等**的（已是最新 ⇒ skipped）
   ④ post_upgrade.sh 存在且被 upgrade_callback 调用
   ⑤ post_upgrade.sh 遵守「绝不同步写 www/」铁律（只派发不执行）
   ⑥ 自动下发的开关文件被正确读取
"""
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
UI = os.path.join(ROOT, "app", "ui")
CMD = os.path.join(ROOT, "cmd")
sys.path.insert(0, UI)

FAIL = []
PASSED = 0


def ck(cond, label):
    global PASSED
    if cond:
        PASSED += 1
        print("  ✅ %s" % label)
    else:
        FAIL.append(label)
        print("  ❌ %s" % label)


def section(t):
    print("\n【%s】" % t)


try:
    import docker_desktop as dd
except Exception as e:
    print("无法导入 docker_desktop: %r" % (e,))
    sys.exit(1)


# --------------------------------------------------------------------
section("① 版本闸门：哈希一致 ⇒ 放行")

cur = dd.compute_asset_version()
ck(bool(cur), "能算出当前主应用的 gw_proxy 哈希（%s）" % cur)

need, why, inst, cv = dd.shell_needs_refresh("fnstyle-dk-nonexistent-test",
                                             current_version=cur)
# 🔴🔴🔴 v1.2.1 修正：壳**不存在** ⇒ 首次发布 ⇒ **放行**（不是「需要刷新」）
ck(need is False, "未安装的壳（首次发布）判为放行")
ck("首次发布" in why, "原因说明是首次发布：%s" % why[:60])
ck(inst == "", "未安装的壳 installed 版本为空")

# --------------------------------------------------------------------
section("② 版本闸门：哈希不一致 ⇒ 拦住")

_orig = dd.installed_shell_asset_version
_orig_mode = dd.installed_shell_mode
dd.installed_shell_asset_version = lambda appname, bases=None: "000000000000"
# 🔴 v1.2.1：闸门现在**先识别形态**再选判据 ⇒ 必须同时 patch 形态，
#    否则「形态读不出来」⇒ 走「首次发布放行」分支 ⇒ 测不到哈希判据。
dd.installed_shell_mode = lambda appname, bases=None: dd.MODE_GATEWAY
try:
    need2, why2, inst2, cv2 = dd.shell_needs_refresh(
        "fnstyle-dk-openlist", current_version=cur)
    ck(need2 is True, "哈希不一致 ⇒ 判为需要刷新")
    ck("落后" in why2, "原因说明含「落后」：%s" % why2[:60])
finally:
    dd.installed_shell_asset_version = _orig
    dd.installed_shell_mode = _orig_mode

# --------------------------------------------------------------------
section("③ 版本闸门：哈希一致 ⇒ 不需要刷新")

dd.installed_shell_asset_version = lambda appname, bases=None: cur
dd.installed_shell_mode = lambda appname, bases=None: dd.MODE_GATEWAY
try:
    need3, why3, inst3, cv3 = dd.shell_needs_refresh(
        "fnstyle-dk-openlist", current_version=cur)
    ck(need3 is False, "哈希一致 ⇒ 不需要刷新")
    ck("最新" in why3, "原因说明含「最新」：%s" % why3[:60])
finally:
    dd.installed_shell_asset_version = _orig
    dd.installed_shell_mode = _orig_mode

# --------------------------------------------------------------------
section("④ 闸门拦住时 publish_to_desktop 必须拒绝且不产生文件")

# 造一个「已安装且版本落后」的假象
dd.installed_shell_asset_version = lambda appname, bases=None: "000000000000"
dd.installed_shell_mode = lambda appname, bases=None: dd.MODE_GATEWAY
_orig_resolve = dd._resolve_work_dir
_workdir_calls = []


def _fake_resolve(wd=None):
    _workdir_calls.append(wd)
    return None  # 假装找不到工作目录（若闸门失效，会走到这里并返回不同错误）


dd._resolve_work_dir = _fake_resolve
try:
    res = dd.publish_to_desktop("definitely-not-a-real-container-xyz")
    ck(res.get("success") is False, "发布被拒绝（success=False）")
    ck("版本过旧" in (res.get("error") or ""),
       "错误信息说明是版本闸门：%s" % (res.get("error") or "")[:80])
    ck("installedShellVersion" in res, "返回里带 installedShellVersion")
    ck("currentShellVersion" in res, "返回里带 currentShellVersion")
    ck(len(_workdir_calls) == 0,
       "闸门拦住时**未进入**生成 fpk 阶段（不产生临时文件）")
finally:
    dd._resolve_work_dir = _orig_resolve
    dd.installed_shell_asset_version = _orig
    dd.installed_shell_mode = _orig_mode

# --------------------------------------------------------------------
section("⑤ refresh_published_shells 幂等（已是最新 ⇒ skipped）")

_orig_ls = dd.list_published_shells
dd.list_published_shells = lambda: [
    {"pkgName": "fnstyle-dk-openlist", "container": "openlist",
     "title": "OpenList"},
]
dd.installed_shell_asset_version = lambda appname, bases=None: cur
dd.installed_shell_mode = lambda appname, bases=None: dd.MODE_GATEWAY
try:
    rep = dd.refresh_published_shells()
    ck(rep.get("total") == 1, "扫描到 1 个已发布壳")
    ck(rep.get("skipped") == ["fnstyle-dk-openlist"],
       "已是最新 ⇒ skipped（不重复重发）")
    ck(rep.get("updated") == [], "无重发动作")
    ck(rep.get("failed") == [], "无失败")
    # 幂等：再跑一次结果相同
    rep2 = dd.refresh_published_shells()
    ck(rep2.get("skipped") == rep.get("skipped"), "重复执行结果一致（幂等）")
finally:
    dd.list_published_shells = _orig_ls
    dd.installed_shell_asset_version = _orig
    dd.installed_shell_mode = _orig_mode

# --------------------------------------------------------------------
section("⑥ refresh_published_shells 能识别落后的壳（dry-run 不改动）")

dd.list_published_shells = lambda: [
    {"pkgName": "fnstyle-dk-openlist", "container": "openlist",
     "title": "OpenList"},
    {"pkgName": "fnstyle-dk-trackferry", "container": "trackferry",
     "title": "TrackFerry"},
]
dd.installed_shell_asset_version = lambda appname, bases=None: "000000000000"
dd.installed_shell_mode = lambda appname, bases=None: dd.MODE_GATEWAY
try:
    rep = dd.refresh_published_shells(dry_run=True)
    ck(rep.get("total") == 2, "扫描到 2 个壳")
    ck(len(rep.get("items")) == 2, "每个壳都有处理记录")
    actions = sorted(i.get("action") for i in rep.get("items"))
    ck(actions == ["would-update", "would-update"],
       "两个壳都判为待更新（dry-run）：%s" % actions)
    ck(rep.get("updated") == [], "dry-run 不产生实际更新")
finally:
    dd.list_published_shells = _orig_ls
    dd.installed_shell_asset_version = _orig
    dd.installed_shell_mode = _orig_mode

# --------------------------------------------------------------------
section("⑦ 升级后自动收尾脚本存在且语法正确")

pu = os.path.join(CMD, "post_upgrade.sh")
ck(os.path.exists(pu), "cmd/post_upgrade.sh 存在")
if os.path.exists(pu):
    r = subprocess.run(["bash", "-n", pu], capture_output=True, text=True)
    ck(r.returncode == 0, "bash 语法检查通过：%s" % (r.stderr or "")[:100])

    body = open(pu, encoding="utf-8").read()
    ck("refresh_published_shells" in body, "脚本里调用了 refresh_published_shells")
    ck("FNSTYLE_INTERNAL" in body, "脚本里用 FNSTYLE_INTERNAL 内部模式下发样式")
    ck("setsid" in body, "脚本用 setsid 派发后台任务")
    ck("nohup" in body, "脚本用 nohup 脱离 CGI 进程")

# --------------------------------------------------------------------
section("⑧ upgrade_callback 已挂上 post_upgrade.sh")

uc = os.path.join(CMD, "upgrade_callback")
ck(os.path.exists(uc), "cmd/upgrade_callback 存在")
if os.path.exists(uc):
    b = open(uc, encoding="utf-8").read()
    ck("post_upgrade.sh" in b, "upgrade_callback 调用了 post_upgrade.sh")
    ck(re.search(r"post_upgrade\.sh.*\|\|\s*true", b) is not None,
       "post_upgrade.sh 失败不阻断升级（|| true）")

# --------------------------------------------------------------------
section("⑨ ★ 铁律：post_upgrade.sh 绝不同步写 /usr/trim/www")

if os.path.exists(pu):
    b = open(pu, encoding="utf-8").read()
    # ⚠️ 必须**剥掉注释**再判定 —— 注释里提到 index.cgi/apply_to_system 是正常的，
    #    真正的判据是「可执行代码里有没有这些调用」。
    main_part = b.split("cat > \"$BODY\" << 'BODY_EOF'")[0]
    code_lines = []
    for ln in main_part.split("\n"):
        st = ln.strip()
        if st.startswith("#"):
            continue
        code_lines.append(ln)
    main_code = "\n".join(code_lines)
    ck("apply_to_system" not in main_code,
       "主脚本（可执行段）不直接调 apply_to_system")
    ck("index.cgi" not in main_code,
       "主脚本（可执行段）不直接调 index.cgi（避免同步写 www/）")
    ck("bash \"$CGI\"" not in main_code and "bash $CGI" not in main_code,
       "主脚本（可执行段）不执行 index.cgi")
    # 反向：后台执行体里**必须**有
    body_part = b.split("cat > \"$BODY\" << 'BODY_EOF'")[-1]
    ck("FNSTYLE_INTERNAL" in body_part,
       "写 www/ 的动作在后台执行体里（FNSTYLE_INTERNAL 内部模式）")
    ck("bash \"$CGI\"" in body_part,
       "后台执行体里执行 index.cgi")

# --------------------------------------------------------------------
section("⑩ 自动下发开关被正确读取（默认开启 / 可关闭）")

if os.path.exists(pu):
    b = open(pu, encoding="utf-8").read()
    ck("auto_apply_after_upgrade" in b, "读 auto_apply_after_upgrade 开关")
    # fail-safe：读不到按开启
    ck(re.search(r'AUTO_APPLY="1"', b) is not None,
       "fail-safe：开关读不到 ⇒ 默认开启（不阻断升级后样式恢复）")

# --------------------------------------------------------------------
print("\n" + "=" * 66)
if FAIL:
    print("❌ 失败 %d 项：" % len(FAIL))
    for f in FAIL:
        print("   - %s" % f)
    print("通过 %d / 失败 %d" % (PASSED, len(FAIL)))
    sys.exit(1)
print("✅ 全部通过（%d 项）" % PASSED)
