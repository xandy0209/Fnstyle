#!/usr/bin/env python3
"""探针：v1.1.99 版本清单解析（TAB 串位 bug 的反向验证）。

★ 背景（实机复现）：
   v1.1.99 装到 NAS 后，`/api/version` 返回的 `latest` 是**整段 changelog**、
   `sha256` 是换行后的乱码 ⇒ 自动更新的哈希校验必然失败。
   根因：`parse_remote` 用 **TAB 分隔**单行输出 5 个字段，
         但 changelog 是多行文本 ⇒ 一行拆成多行 ⇒ `cut -f4` 只取首行，
         后续行串到后面的字段。

   正解：parse_remote 改为**逐字段 base64，一行一个** ⇒ 换行不会串位。

本探针做三件事：
  A 段：源码结构断言（parse_remote 用 base64、parse_manifest 按行取）
  B 段：**行为断言** —— 从 index.cgi 里抠出真实的 parse_remote + parse_manifest
        代码来跑（探针与实现同源，避免假绿）
  C 段：真实 version.json（含多行 changelog）跑一遍 ⇒ 断言字段不串位
"""
import base64
import io
import json
import os
import re
import subprocess
import sys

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
CGI = os.path.join(ROOT, "app", "ui", "index.cgi")
VJSON = os.path.join(ROOT, "version.json")

PASS = 0
FAIL = 0


def ck(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  ✓ %s" % name)
    else:
        FAIL += 1
        print("  ✗ %s  %s" % (name, detail))


def sh(script):
    p = subprocess.run(["bash", "-c", script], capture_output=True)
    return p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")


src = io.open(CGI, encoding="utf-8").read()

print("=== A 段：源码结构断言 ===")
# A-0 version.json 字段完整性（v1.1.100 补过 releaseDate，防止以后又漏）
with io.open(VJSON, encoding="utf-8") as f:
    _vd = json.load(f)
ck("A-0a version.json 有 version 字段", bool(_vd.get("version")))
ck("A-0b version.json 有 releaseDate（v1.1.100 补的字段）",
   bool(_vd.get("releaseDate")),
   "releaseDate 缺失 ⇒ 前端拿不到发布日期")
ck("A-0c version.json 的 downloadUrl 以 .fpk 结尾",
   str(_vd.get("downloadUrl", "")).endswith(".fpk"))
ck("A-0d version.json 的 sha256 是 64 位 hex",
   bool(re.match(r"^[0-9a-f]{64}$", str(_vd.get("sha256", "")))),
   "sha256=%r" % str(_vd.get("sha256"))[:80])

# A-1 parse_remote 用 base64 逐字段输出
m = re.search(r"parse_remote\(\)\s*\{(.*?)\n\}", src, re.S)
ck("A-1 找到 parse_remote 函数", m is not None)
if m:
    body = m.group(1)
    # 同理：先剥注释再断言（注释里写了 "'\\t'.join(...)" 的历史说明）
    code_only = re.sub(r"#[^\n]*", "", body)
    ck("A-2 parse_remote 引用 base64",
       "base64" in code_only, "base64 未出现")
    ck("A-3 parse_remote 不再用 '\\t'.join",
       "'\\t'.join" not in code_only and '"\\t".join' not in code_only,
       "仍在用 TAB join")
    ck("A-4 parse_remote 逐行输出（write 而非 print）",
       "sys.stdout.write" in code_only)
    ck("A-5 parse_remote 认 url 兜底",
       "d.get('url')" in code_only)

# A-6 parse_manifest 按行取
m2 = re.search(r"parse_manifest\(\)\s*\{(.*?)\n\}", src, re.S)
ck("A-6 找到 parse_manifest 函数", m2 is not None)
if m2:
    b2 = m2.group(1)
    # ⚠️ 必须先剥掉注释再断言「不用 cut -f」——
    #    注释里为了说明历史 bug 保留了 `cut -fN` 字样，会造成误报。
    code_only = re.sub(r"#[^\n]*", "", b2)
    ck("A-7 parse_manifest 代码里不用 cut -f（注释除外）",
       "cut -f" not in code_only, "仍在用 cut -f")
    ck("A-8 parse_manifest 用 sed -n 按行取",
       "sed -n" in code_only)
    ck("A-9 parse_manifest 用 base64 -d 解码",
       "base64 -d" in code_only)

print()
print("=== B 段：行为断言（抠出 index.cgi 真实代码来跑）===")
# 从 index.cgi 里抠出 parse_remote 与 parse_manifest 的真实函数体，
# 拼成一个独立脚本执行 ⇒ 探针与实现同源。
pr_body = ""
if m:
    pr_body = m.group(1)
pm_body = ""
if m2:
    pm_body = m2.group(1)

if pr_body and pm_body:
    # parse_manifest 依赖 parse_remote；两者都在同一个 shell 里
    harness = (
        "#!/bin/bash\n"
        "parse_remote() {\n" + pr_body + "\n}\n"
        "parse_manifest() {\n" + pm_body + "\n}\n"
        "R_VERSION=''; R_URL=''; R_DATE=''; R_NOTE=''; R_SHA=''\n"
        'parse_manifest "$1"\n'
        'printf "VERSION\\t%s\\n" "$R_VERSION"\n'
        'printf "URL\\t%s\\n" "$R_URL"\n'
        'printf "DATE\\t%s\\n" "$R_DATE"\n'
        'printf "NOTE_LEN\\t%s\\n" "${#R_NOTE}"\n'
        'printf "SHA\\t%s\\n" "$R_SHA"\n'
    )

    # 写入临时脚本文件执行（不要用 `bash -c "<harness> <path>"`：
    #   那样 harness 里的 "$1" 会取不到被测文件路径 ⇒ 解析必然失败 ⇒ 假红）
    hpath = "/tmp/_vjs_harness.sh"
    with io.open(hpath, "w", encoding="utf-8") as f:
        f.write(harness)

    def run_harness(json_path):
        p = subprocess.run(["bash", hpath, json_path], capture_output=True)
        return p.stdout.decode("utf-8", "replace"), \
            p.stderr.decode("utf-8", "replace")

    # B-0 用真实 version.json 跑
    tmp = "/tmp/_vjs_probe.json"
    subprocess.run(["cp", VJSON, tmp], check=False)
    out, err = run_harness(tmp)

    def field(k):
        for line in out.splitlines():
            if line.startswith(k + "\t"):
                return line.split("\t", 1)[1]
        return None

    ver = field("VERSION")
    url = field("URL")
    date = field("DATE")
    note_len = field("NOTE_LEN")
    sha = field("SHA")

    ck("B-1 parse_manifest 成功解析真实 version.json", ver is not None,
       "输出=%r err=%r" % (out[:200], err[:200]))
    # B-2 VERSION 精确等于 version.json 里的版本号
    #   ★ 动态读取，不写死版本号 ⇒ 以后升版不用改探针
    with io.open(VJSON, encoding="utf-8") as f:
        expect_ver = json.load(f).get("version", "")
    ck("B-2 VERSION 精确等于 version.json 的 %s" % expect_ver,
       ver == expect_ver, "got=%r expect=%r" % (ver, expect_ver))
    ck("B-3 URL 完整且未被 changelog 污染",
       url is not None and url.startswith("https://") and url.endswith(".fpk"),
       "got=%r" % (url or "")[:120])
    ck("B-4 DATE 是 ISO 时间戳（不是 changelog）",
       date is not None and re.match(r"^\d{4}-\d{2}-\d{2}T", date) is not None,
       "got=%r" % (date or "")[:120])
    ck("B-5 SHA 是 64 位十六进制（不是 changelog）",
       sha is not None and re.match(r"^[0-9a-f]{64}$", sha or "") is not None,
       "got=%r" % (sha or "")[:120])
    ck("B-6 NOTE 长度 > 100（多行 changelog 完整保留）",
       note_len is not None and note_len.isdigit() and int(note_len) > 100,
       "got=%r" % note_len)

    # B-7 构造一个「changelog 含换行 + 含 TAB」的极端清单
    extreme = "/tmp/_vjs_extreme.json"
    with io.open(extreme, "w", encoding="utf-8") as f:
        json.dump({
            "version": "9.9.9",
            "url": "https://example.com/x.fpk",
            "downloadUrl": "https://example.com/x.fpk",
            "releaseDate": "2026-01-02T03:04:05+08:00",
            "changelog": "第一行\n第二行\t带TAB\n第三行",
            "sha256": "a" * 64,
        }, f, ensure_ascii=False)
    out2, err2 = run_harness(extreme)

    def field2(k):
        for line in out2.splitlines():
            if line.startswith(k + "\t"):
                return line.split("\t", 1)[1]
        return None

    ck("B-7 极端清单：VERSION 正确", field2("VERSION") == "9.9.9",
       "got=%r" % field2("VERSION"))
    ck("B-8 极端清单：URL 未串位", field2("URL") == "https://example.com/x.fpk",
       "got=%r" % field2("URL"))
    ck("B-9 极端清单：DATE 未串位",
       field2("DATE") == "2026-01-02T03:04:05+08:00",
       "got=%r" % field2("DATE"))
    ck("B-10 极端清单：SHA 未串位", field2("SHA") == "a" * 64,
       "got=%r" % field2("SHA"))
    ck("B-11 极端清单：NOTE 长度 = 14（含 TAB 与 3 换行的原文长度）",
       field2("NOTE_LEN") == str(len("第一行\n第二行\t带TAB\n第三行")),
       "got=%r (expect %d)" % (field2("NOTE_LEN"),
                                len("第一行\n第二行\t带TAB\n第三行")))

    # B-12 反向：若换回 TAB 分隔，是否会串位（证明这个 bug 真实存在）
    tab_harness = (
        "#!/bin/bash\n"
        "python3 - \"$1\" <<'PY'\n"
        "import sys, json\n"
        "d=json.load(open(sys.argv[1],encoding='utf-8'))\n"
        "print('\\t'.join([str(d.get('version')),str(d.get('downloadUrl')),"
        "str(d.get('releaseDate')),str(d.get('changelog')),str(d.get('sha256'))]))\n"
        "PY\n"
    )
    tpath = "/tmp/_vjs_tab.sh"
    with io.open(tpath, "w", encoding="utf-8") as f:
        f.write(tab_harness)
    p3 = subprocess.run(["bash", tpath, extreme], capture_output=True)
    out3 = p3.stdout.decode("utf-8", "replace")
    tab_lines = out3.splitlines()
    tab_sha = None
    for line in tab_lines:
        parts = line.split("\t")
        if len(parts) >= 5:
            tab_sha = parts[4]
    ck("B-12 反向验证：TAB 分隔法确实会串位（sha 字段被换行污染）",
       tab_sha != "a" * 64,
       "TAB 法竟然没串位 ⇒ 说明 bug 场景不成立？")

    for f in (tmp, extreme, hpath, tpath):
        try:
            _safe_unlink(f)
        except OSError:
            pass
else:
    ck("B-0 能抠出 parse_remote/parse_manifest 真实代码", False,
       "抠取失败")

print()
print("=" * 60)
print("版本清单解析探针：通过 %d 项，失败 %d 项" % (PASS, FAIL))
print("=" * 60)
sys.exit(1 if FAIL else 0)
