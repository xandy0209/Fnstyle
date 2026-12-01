#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证「发布到桌面」的服务行等待 + 重试逻辑（离线，不依赖 NAS）。

🔴 背景（2026-12-01 NAS 实机 8 包对照实验实锤）：
   appcenter 的服务行注册**滞后 install_success 约 36 秒**：
       12:10:13  fnxtest05  install_start → install_success
       12:10:49  fnxtest05  success class=start     ← 36 秒后
   ⇒ 老实现「装完立刻查、零等待零重试」⇒ **必然误报**
     「应用已安装，但 fnOS 未注册应用服务」
   ⇒ **任何 NAS 第一次发布都会踩**（与 NAS 新旧 / 同名重装无关）。

本脚本用 mock 替换 `_service_row_exists` / `time.sleep`，验证：
   ① 延迟出现 → 等待后成功（不再误报）
   ② 一直不出现 → 超时后判失败，且**文案不再说"未注册"这种绝对话**
   ③ 查不到表（unknown）→ 跳过校验，不判失败
   ④ 超时后显式 start → 触发后出现 → 成功
   ⑤ 显式 start 也失败 → 判失败并带出真实错误
   ⑥ start 返回 code 10500（已在运行）→ **视为成功**

用法：python3 verify/verify_publish_wait_retry.py
"""

import os
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
APP_UI = os.path.abspath(os.path.join(HERE, "..", "app", "ui"))
sys.path.insert(0, APP_UI)

import docker_desktop as dd  # noqa: E402

FAILURES = []
CHECKS = [0]


def check(label, cond, detail=""):
    CHECKS[0] += 1
    if cond:
        print("  ✅ %s" % label)
    else:
        print("  ❌ %s%s" % (label, ("  —— " + detail) if detail else ""))
        FAILURES.append(label)


class FakeClock(object):
    """假时钟：sleep 不真睡，只推进虚拟时间。"""

    def __init__(self):
        self.t = 0.0
        self.slept = []

    def sleep(self, n):
        self.slept.append(n)
        self.t += n

    def time(self):
        return self.t


def run_case(name, rows_by_call, start_result=None, timeout=90, interval=3):
    """跑一个场景：rows_by_call 返回每次查询的状态序列。"""
    print("\n▶ %s" % name)
    clock = FakeClock()
    calls = {"n": 0}

    def fake_exists(appname):
        i = calls["n"]
        calls["n"] += 1
        seq = rows_by_call
        if i >= len(seq):
            return seq[-1]
        return seq[i]

    starts = []

    def fake_start(appname, timeout=120):
        starts.append(appname)
        return start_result if start_result else (True, "已触发启动")

    orig_exists = dd._service_row_exists
    orig_start = dd._cli_start_app
    orig_sleep = dd.time.sleep
    orig_time = dd.time.time
    orig_cli = dd._appcenter_cli
    try:
        dd._appcenter_cli = lambda: "/usr/local/bin/appcenter-cli"
        dd._service_row_exists = fake_exists
        dd._cli_start_app = fake_start
        dd.time.sleep = clock.sleep
        dd.time.time = clock.time
        ok, msg = dd._check_service_registered("fnxtest05", timeout=timeout,
                                               interval=interval)
    finally:
        dd._service_row_exists = orig_exists
        dd._cli_start_app = orig_start
        dd.time.sleep = orig_sleep
        dd.time.time = orig_time
        dd._appcenter_cli = orig_cli
    return ok, msg, clock, starts


# ---------------------------------------------------------------------------
# 时间线（timeout=90, interval=3, 退避 3→5→7→9→10→10…）：
#   查询点在 t = 0,3,8,15,24,34,44,54,64,74,84,90
#   ⇒ 第一轮窗口内共 **12 次**查询（调用序号 0~11）
#     ⚠️ 注意：t=90 那次查询**先查后判超时** ⇒ 第 12 次查询真实发生
#   第二轮窗口（timeout=45）：t = 90,93,98,105,114,124,134,135
#   ⇒ 第二轮共 8 次查询（调用序号 12~19）
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# ① 延迟到第 10 次查询才出现 ⇒ 等待后成功（老版本这里直接误报）
# ---------------------------------------------------------------------------
ok, msg, clock, starts = run_case(
    "① 服务行延迟出现 → 等待后成功（老版本这里直接误报）",
    [("no", "缺行")] * 10 + [("yes", "已有行")],
)
check("延迟出现最终成功", ok, msg)
check("成功文案内含等待秒数", "等待" in msg, msg)
check("未触发 start（第一轮就等到了）", len(starts) == 0, str(starts))
check("等待时长不超过 timeout", clock.t <= 90, "clock=%s" % clock.t)

# ---------------------------------------------------------------------------
# ② 一直不出现 → 超时判失败
# ---------------------------------------------------------------------------
ok, msg, clock, starts = run_case(
    "② 服务行始终不出现 → 超时判失败",
    [("no", "缺行")],
)
check("超时判失败", not ok, msg)
check("失败文案含已等待秒数", "等待" in msg, msg)
check("超时会触发一次显式 start", len(starts) == 1, str(starts))
check("总耗时被 timeout+45 兜住", clock.t <= 135 + 1, "clock=%s" % clock.t)

# ---------------------------------------------------------------------------
# ③ 查不到表（unknown）→ 跳过校验，不判失败
# ---------------------------------------------------------------------------
ok, msg, clock, starts = run_case(
    "③ 查不到 app_service 表 → 跳过校验，不判失败",
    [("unknown", "查不到 app_service：连接被拒")],
)
check("unknown 不判失败", ok, msg)
check("文案标明跳过校验", "跳过校验" in msg, msg)

# ---------------------------------------------------------------------------
# ④ 超时 → 显式 start → 之后出现 ⇒ 成功
# ---------------------------------------------------------------------------
ok, msg, clock, starts = run_case(
    "④ 超时 → 显式 start → 服务行出现 ⇒ 成功",
    [("no", "缺行")] * 12 + [("yes", "已有行")],
)
check("start 后成功", ok, msg)
check("成功文案内含显式启动说明", "显式启动" in msg, msg)
check("确实调用了 start", len(starts) == 1, str(starts))

# ---------------------------------------------------------------------------
# ⑤ start 也失败 → 判失败并带出真实错误
# ---------------------------------------------------------------------------
ok, msg, clock, starts = run_case(
    "⑤ 超时 + 显式 start 失败 → 判失败并带出真实错误",
    [("no", "缺行")],
    start_result=(False, "code 10330 端口被占用"),
)
check("start 失败 → 判失败", not ok, msg)
check("失败文案带出 start 的真实错误", "10330" in msg, msg)

# ---------------------------------------------------------------------------
# ⑥ 单元级：_cli_start_app 对 10500 的判定
# ---------------------------------------------------------------------------
print("\n▶ ⑥ _cli_start_app 对 code 10500 的判定")
orig_run = dd._run
orig_cli = dd._appcenter_cli
try:
    dd._appcenter_cli = lambda: "/usr/local/bin/appcenter-cli"
    dd._run = lambda cmd, timeout=20: (0, "[Error]Something wrong with appcenter: code 10500", "")
    sok, smsg = dd._cli_start_app("fnxtest05")
    check("10500 → 成功（应用已在运行，不算失败）", sok, smsg)
    check("10500 文案说明已在运行", "运行" in smsg, smsg)

    dd._run = lambda cmd, timeout=20: (0, "[Error]Something wrong with appcenter: code 10330", "")
    sok, smsg = dd._cli_start_app("fnxtest05")
    check("10330 → 失败", not sok, smsg)

    dd._run = lambda cmd, timeout=20: (0, "start success", "")
    sok, smsg = dd._cli_start_app("fnxtest05")
    check("正常输出 → 成功", sok, smsg)
finally:
    dd._run = orig_run
    dd._appcenter_cli = orig_cli

# ---------------------------------------------------------------------------
# ⑧ 单元级：install_fpk 的失败信号识别
# ---------------------------------------------------------------------------
print("\n▶ ⑧ install_fpk 的失败信号识别（退出码不可信）")


def run_install(text, rc=0, list_has=False, exists=None):
    """exists: 覆盖 _app_still_installed 的返回值。"""
    orig_run = dd._run
    orig_exists = dd._app_still_installed
    orig_cli = dd._appcenter_cli
    orig_path = dd.os.path.exists
    try:
        dd._appcenter_cli = lambda: "/usr/local/bin/appcenter-cli"
        dd.os.path.exists = lambda p: True
        dd._run = lambda cmd, timeout=20: (rc, text, "")
        dd._app_still_installed = lambda appname, timeout=60: list_has
        return dd.install_fpk("/tmp/fnxtest05.fpk", volume_id="1")
    finally:
        dd._run = orig_run
        dd._app_still_installed = orig_exists
        dd._appcenter_cli = orig_cli
        dd.os.path.exists = orig_path


ok, msg = run_install("[Info]Application [fnxtest05] is installed.", list_has=True)
check("★同名空操作 → 判失败（退出码 0 也算失败）", not ok, msg)

ok, msg = run_install("[Error]Something wrong with appcenter: code 10233", list_has=True)
check("code 10233 → 判失败", not ok, msg)

ok, msg = run_install("Error: unknown command \"common\" for \"appcenter-cli\"", list_has=True)
check("未知子命令 → 判失败", not ok, msg)

ok, msg = run_install("install success", list_has=False)
check("★装成功但应用中心查无此应用 → 判失败（安装请求被丢弃）", not ok, msg)

ok, msg = run_install("install success", list_has=True)
check("真成功 → 判成功", ok, msg)

# ---------------------------------------------------------------------------
# ⑨ _clean_downloads_residue 的安全边界
# ---------------------------------------------------------------------------
print("\n▶ ⑨ _clean_downloads_residue 只删同名 -tpk")
import re as _re  # noqa: E402
src = open(os.path.join(APP_UI, "docker_desktop.py"), encoding="utf-8").read()
fn_src = src[src.index("def _clean_downloads_residue"):]
fn_src = fn_src[:fn_src.index("\ndef ")]
check("路径限定在 appcenter-downloads 下", "appcenter-downloads" in fn_src)
check("只匹配 <appname>-*-tpk", _re.search(r"appcenter-downloads/%s-\*-tpk", fn_src) is not None)
check("无全盘遍历", "rm -rf" not in fn_src and "os.walk" not in fn_src)

# ---------------------------------------------------------------------------
print("\n" + "=" * 62)
print("断言：%d 项，失败：%d 项" % (CHECKS[0], len(FAILURES)))
if FAILURES:
    for f in FAILURES:
        print("  ❌ " + f)
    sys.exit(1)
print("✅ 全部通过")
