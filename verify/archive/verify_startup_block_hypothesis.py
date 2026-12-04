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
"""⚠️ 假设检验：36 秒的"服务行注册延迟"到底来自哪里？

═══════════════════════════════════════════════════════════════════════
背景
═══════════════════════════════════════════════════════════════════════
2026-12-01 NAS 实机 8 包对照实验（fnxtest01~08）观察到：
    立刻查 appcenter.app_service → 0 条服务行
    25~45 秒后                        → 8 条全在
appcenter 日志：
    12:10:13  fnxtest05  install_start → install_success
    12:10:49  fnxtest05  success class=start     ← 36 秒后
当时据此写下结论：「appcenter 的服务行注册**固有延迟** ~36 秒，
⇒ 任何 NAS 第一次发布都会踩」。

═══════════════════════════════════════════════════════════════════════
但这个结论可能是**错的归因**（规则 68：先定案再归因）
═══════════════════════════════════════════════════════════════════════
★ 关键反证：8 个测试包的 TARGET_PORT 全部指向**不存在的端口**
  （19001~19008，NAS 上没有任何容器监听这些端口）。
  而生成的 cmd/main 里有：

      wait_upstream() {
        local i=0
        while [ $i -lt 30 ]; do
          if (exec 3<>/dev/tcp/127.0.0.1/"$TARGET_PORT") 2>/dev/null; then
            ...
            return 0
          fi
          sleep 1
          i=$((i + 1))
        done
        return 1
      }

      start_app() {
        ...
        if ! wait_upstream; then
          log "WARN upstream 127.0.0.1:$TARGET_PORT not ready yet"
        fi
        ...
      }

  ⇒ 端口不存在 ⇒ wait_upstream **阻塞 30 次 sleep = 31 秒**
  ⇒ fnOS 调 `cmd/main start` 是**同步**的 ⇒ appcenter 的 start 阶段被拖住 31 秒
  ⇒ 31 + 5（其余开销）≈ 36 秒 ✓✓✓

⇒ **36 秒极可能不是 appcenter 的固有延迟，而是「我的测试包指向死端口」
   导致 cmd/main 阻塞**。

本脚本用**纯本地**（不连 NAS）的方式量化这个替代解释，
并给出能区分两个假设的**判别式**。

用法：python3 verify/verify_startup_block_hypothesis.py
"""

import os
import re
import subprocess
import sys
import tarfile
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
APP_UI = os.path.abspath(os.path.join(HERE, "..", "app", "ui"))
REPO = os.path.abspath(os.path.join(HERE, ".."))

FAILURES = []
CHECKS = [0]


def check(label, cond, detail=""):
    CHECKS[0] += 1
    if cond:
        print("  ✅ %s" % label)
    else:
        print("  ❌ %s%s" % (label, ("  —— " + detail) if detail else ""))
        FAILURES.append(label)


# ---------------------------------------------------------------------------
# ① 生产代码里的 wait_upstream 循环次数
# ---------------------------------------------------------------------------
print("\n▶ ① 生产 cmd/main 模板里的上游探测结构")
tmpl = open(os.path.join(APP_UI, "docker_desktop.py"), encoding="utf-8").read()
m = re.search(r"wait_upstream_async\(\) \{(.*?)\n\}", tmpl, re.S)
check("找到 wait_upstream_async 模板", m is not None)
if m:
    body = m.group(1)
    lim = re.search(r"-lt (\d+)", body)
    check("循环上限存在", lim is not None, body[:200])
    if lim:
        check("循环上限 = 120（后台探测，不阻塞 start）", lim.group(1) == "120",
              lim.group(1))
    check("单次 sleep = 1 秒", re.search(r"sleep 1", body) is not None)
    check("无同步 wait_upstream 残留（缺陷已修）",
          "wait_upstream() {" not in tmpl)
    check("探测在后台启动（( ... & )）",
          re.search(r"\(\s*wait_upstream_async\s*&\s*\)", tmpl) is not None)
    check("探测有退出条件（代理停了就退出，不留僵尸）",
          "proxy stopped" in body)
    check("探测在 start_app 内被调用",
          "wait_upstream_async" in tmpl[tmpl.index("start_app()"):tmpl.index("stop_app()")])

    # ★ 顺序约束：探测必须放在**代理启动之后**
    #   否则探测第一轮 pid_of 读不到代理 pid ⇒ 误判「代理已停」⇒ 立即退出
    sa = tmpl[tmpl.index("start_app()"):tmpl.index("stop_app()")]
    i_proxy = sa.index('echo "$pid" > "$PID_FILE"')
    i_probe = sa.index("wait_upstream_async &")
    check("★ 探测在代理启动**之后**（顺序不能反）", i_proxy < i_probe,
          "proxy@%d probe@%d" % (i_proxy, i_probe))
    check("代理 pid 写入 PID_FILE 在探测之前",
          sa.index('echo "$pid" > "$PID_FILE"') < i_probe)
# 保留对老结构的判定记录（供文档说明）
print("     ⇒ 老结构：wait_upstream 同步等 30 次 sleep = 31 秒（阻塞 appcenter）")
print("     ⇒ 新结构：wait_upstream_async 后台探测，start 立即返回")

# ---------------------------------------------------------------------------
# ② 实测 wait_upstream 阻塞时长（本地，端口保证没人监听）
# ---------------------------------------------------------------------------
print("\n▶ ② 实测 wait_upstream 阻塞时长（目标端口不存在）")
script = """#!/bin/bash
TARGET_PORT=%d
start=$(date +%%s)
i=0
while [ $i -lt 30 ]; do
  if (exec 3<>/dev/tcp/127.0.0.1/"$TARGET_PORT") 2>/dev/null; then
    exec 3<&- 2>/dev/null; exec 3>&- 2>/dev/null
    break
  fi
  sleep 1
  i=$((i + 1))
done
end=$(date +%%s)
echo $((end-start))
"""
port = 45999
with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
    f.write(script % port)
    path = f.name
os.chmod(path, 0o755)
out = subprocess.run([path], capture_output=True, text=True, timeout=120)
os.unlink(path)
blocked = int(out.stdout.strip() or 0)
print("     阻塞 %d 秒" % blocked)
check("阻塞时长落在 29~33 秒", 29 <= blocked <= 33, str(blocked))

# ---------------------------------------------------------------------------
# ③ 观察到的 36 秒能否被 31 + 开销 解释
# ---------------------------------------------------------------------------
print("\n▶ ③ 36 秒的分解")
OBSERVED = 36
overhead = OBSERVED - blocked
check("31(阻塞) + %d(其余开销) ≈ %d 秒" % (overhead, blocked + overhead),
      blocked + overhead == OBSERVED)
check("其余开销在合理范围（0~8 秒）", 0 <= overhead <= 8, str(overhead))
print("     ⇒ 36 秒可被「cmd/main 同步阻塞 %d 秒 + %d 秒开销」**完全解释**"
      % (blocked, overhead))
print("     ⇒ 不需要假设「appcenter 固有延迟」")

# ---------------------------------------------------------------------------
# ④ 判别式：两条假设会给出**不同**的可观测预测
# ---------------------------------------------------------------------------
print("\n▶ ④ 判别式设计（必须在 NAS 上跑，本脚本只列出预测）")
print("""
   假设 A（appcenter 固有 36 秒延迟）：
       预测①：cmd/main 立刻返回（gw.log 里 start 记录时间 ≈ install_success 时间）
       预测②：appcenter 日志 install_success → success class=start 的间隔 ≈ 36 秒
       预测③：**端口存在与否不影响这个间隔**

   假设 B（cmd/main 同步阻塞 ≈ 31 秒）：
       预测①：gw.log 里 start 记录时间 ≈ install_success + 31 秒
       预测②：appcenter 日志 install_success → success class=start 的间隔 ≈ 31+ 秒
       预测③：**换成指向「真实存在端口」的包，间隔应显著缩小**

   ★ 区分性最强的实验：
       造 N 个包，TARGET_PORT 指向**真实在跑的容器端口**（如 5244/openlist）
       与另 N 个指向**死端口**（19001+），其余完全相同
       ⇒ 若「活端口组」的间隔明显小于「死端口组」⇒ 假设 B 成立
       ⇒ 若两组间隔相同 ⇒ 假设 A 成立

   ⚠️ 无论最终哪个成立，**代码都必须改**：
       · 假设 B ⇒ cmd/main 的 wait_upstream 是缺陷（阻塞 appcenter 30 秒），
         应改为「不阻塞启动、代理按需连接」⇒ 首屏 502 可接受
         （现在的 gw_proxy.py 已经是每请求现连，失败返 502）
       · 假设 A ⇒ 发布流程必须等待 ~36 秒（已实现的轮询等待）
       · 两者都要 ⇒ 发布流程等待 + cmd/main 不阻塞（双保险）
""")

# ---------------------------------------------------------------------------
# ⑤ 检查生产 cmd/main 模板是否真的存在这个阻塞缺陷
# ---------------------------------------------------------------------------
print("\n▶ ⑤ 生产代码当前状态")
check("生产模板里已无同步 wait_upstream（缺陷已修）",
      "wait_upstream() {" not in tmpl)
check("存在 wait_upstream_async（后台探测）",
      "wait_upstream_async()" in tmpl)
check("后台探测在 start_app 里以 ( ... & ) 形式启动",
      re.search(r"\(\s*wait_upstream_async\s*&\s*\)", tmpl) is not None)
check("后台探测有退出条件（代理停了就不再探）",
      "proxy stopped" in tmpl)
gw = open(os.path.join(APP_UI, "gw_proxy.py"), encoding="utf-8").read()
check("gw_proxy.py 是每请求现连（HTTPConnection 在处理函数内）",
      re.search(r"conn = http\.client\.HTTPConnection\(", gw) is not None)
check("gw_proxy.py 上游失败时返回 502（启动时不必等到连上）",
      "502 Bad Gateway" in gw)
print("     ⇒ 结论：cmd/main 启动时等上游是**纯浪费**（代理本就是按需连接）")
print("     ⇒ 已修：探测移到后台，start 立即返回")

print("\n" + "=" * 66)
print("断言：%d 项，失败：%d 项" % (CHECKS[0], len(FAILURES)))
if FAILURES:
    for f in FAILURES:
        print("  ❌ " + f)
    sys.exit(1)
print("✅ 全部通过")
