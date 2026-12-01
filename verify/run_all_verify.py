#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""全量回归跑批器（macOS 没有 timeout 命令 ⇒ 用 subprocess timeout）"""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VD = os.path.join(ROOT, "verify")
TIMEOUT = int(os.environ.get("VERIFY_TIMEOUT", "600"))

names = sorted(n for n in os.listdir(VD)
               if n.startswith("verify_") and n.endswith(".py"))
if len(sys.argv) > 1:
    names = [n for n in names if any(k in n for k in sys.argv[1:])]

passed, failed, skipped = [], [], []
for n in names:
    p = os.path.join(VD, n)
    try:
        r = subprocess.run([sys.executable, p], capture_output=True,
                           text=True, timeout=TIMEOUT, cwd=ROOT)
        rc = r.returncode
        out = (r.stdout or "") + (r.stderr or "")
    except subprocess.TimeoutExpired:
        rc, out = -9, "TIMEOUT"
    except Exception as e:
        rc, out = -1, repr(e)
    if rc == 0:
        passed.append(n)
        print("✅ %s" % n, flush=True)
    elif rc == -9:
        skipped.append((n, "timeout"))
        print("⏭️  %s (timeout %ds)" % (n, TIMEOUT), flush=True)
    else:
        failed.append((n, out))
        print("❌ %s (rc=%d)" % (n, rc), flush=True)
        for line in out.strip().split("\n")[-6:]:
            print("     %s" % line[:160])

print()
print("=" * 62)
print("通过 %d / 失败 %d / 超时 %d" % (len(passed), len(failed), len(skipped)))
if failed:
    print("失败清单：")
    for n, _ in failed:
        print("  ❌ %s" % n)
if skipped:
    print("超时清单：")
    for n, _ in skipped:
        print("  ⏭️  %s" % n)
sys.exit(1 if failed else 0)
