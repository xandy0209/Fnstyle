#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""升版：把 version.json 的 9 个键定点替换到目标版本（**不重排、不重新序列化**）。

★★ 为什么必须「枚举全部 9 个键」而不是「只改这次变了的键」
   v1.2.24~1.2.27 四次升版只改了 version/url/downloadUrl/changelog/sha256/md5/size
   **七个** ⇒ 漏掉了 v1.1.100 起就有的 releaseDate / publishedAt
   ⇒ 前端「发布日期」显示为空（v1.2.28 修复的正是这个回归）。
   ⇒ 本脚本**先断言基线就是 9 键**，再逐键定点替换，漏了会立刻报错。

★ 另一个教训（v1.2.29 实测）：
   `git checkout -- version.json` 会把**版本号/changelog 一起还原**（不只还原坏的那次编辑）
   ⇒ 改完 version.json 千万别顺手 checkout 它。

用法：python3 verify/_bump_version_json.py <目标版本> <fpk 路径>
"""
import datetime
import json
import subprocess
import sys
from collections import OrderedDict

EXPECTED_KEYS = ["version", "url", "downloadUrl", "changelog",
                 "sha256", "md5", "size", "releaseDate", "publishedAt"]


def die(msg):
    print("[fail] %s" % msg)
    sys.exit(1)


def main():
    if len(sys.argv) < 3:
        die("用法：python3 _bump_version_json.py <版本> <fpk>")
    ver, fpk = sys.argv[1], sys.argv[2]

    p = "version.json"
    raw = open(p, encoding="utf-8").read()
    data = json.loads(raw, object_pairs_hook=OrderedDict)

    # ★ 基线断言：必须是完整 9 键
    if list(data.keys()) != EXPECTED_KEYS:
        die("version.json 键集合不是预期的 9 键：%s" % list(data.keys()))
    print("[ok] 基线 9 键齐全")

    sha = subprocess.run(["shasum", "-a", "256", fpk],
                         capture_output=True, text=True).stdout.split()[0]
    md5 = subprocess.run(["md5", "-q", fpk],
                         capture_output=True, text=True).stdout.strip()
    size = str(subprocess.run(["wc", "-c", fpk],
                              capture_output=True, text=True).stdout.split()[0])
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # changelog 从 manifest 读（唯一权威来源，避免两处写不同）
    mf = open("manifest", encoding="utf-8").read()
    import re
    m = re.search(r"^changelog\s*=\s*(.*)$", mf, re.M)
    if not m:
        die("manifest 里解析不出 changelog")
    changelog = m.group(1).strip()

    base = "https://github.com/xandy0209/Fnstyle/releases/download/v%s/fnstyle_%s_all.fpk" % (ver, ver)
    repl = OrderedDict([
        ("version", json.dumps(ver)),
        ("url", json.dumps(base)),
        ("downloadUrl", json.dumps(base)),
        ("changelog", json.dumps(changelog, ensure_ascii=False)),
        ("sha256", json.dumps(sha)),
        ("md5", json.dumps(md5)),
        ("size", size),
        ("releaseDate", json.dumps(now)),
        ("publishedAt", json.dumps(now)),
    ])

    seen = {k: 0 for k in repl}
    out = []
    for ln in raw.split("\n"):
        s = ln.strip()
        hit = None
        for k in repl:
            if s.startswith('"%s"' % k):
                hit = k
                break
        if hit:
            indent = ln[:len(ln) - len(ln.lstrip())]
            # ⚠️ 末键（publishedAt）不能带尾逗号，否则 JSON 非法
            tail = "" if hit == "publishedAt" else ","
            ln = '%s"%s": %s%s' % (indent, hit, repl[hit], tail)
            seen[hit] += 1
        out.append(ln)
    open(p, "w", encoding="utf-8").write("\n".join(out))

    # ★ 复核：仍是 9 键、值全对
    d2 = json.loads(open(p, encoding="utf-8").read(), object_pairs_hook=OrderedDict)
    if list(d2.keys()) != EXPECTED_KEYS:
        die("替换后键集合变了：%s" % list(d2.keys()))
    for k in repl:
        if seen[k] != 1:
            die("键 %s 替换了 %d 次（期望 1 次）" % (k, seen[k]))
        if str(d2[k]) != str(repl[k].strip('"')) and k != "changelog":
            die("键 %s 值不符：%r != %r" % (k, d2[k], repl[k]))
    if not d2["changelog"].startswith(ver + "："):
        die("changelog 开头不是 %s：%s" % (ver, d2["changelog"][:40]))
    if not d2["releaseDate"] or not d2["publishedAt"]:
        die("releaseDate/publishedAt 为空")

    print("[ok] version.json 已升到 %s，9 键全部就位" % ver)
    print("     sha256 = %s" % sha)
    print("     md5    = %s" % md5)
    print("     size   = %s" % size)
    print("     releaseDate = publishedAt = %s" % now)


if __name__ == "__main__":
    main()
