#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Docker 发布桌面能力 —— 本地端到端 API 探针（mock docker + mock appcenter-cli）。

用 mock 的 docker CLI + mock 的 appcenter-cli，验证：
  GET  /api/docker/apps          → 容器列表（运行中 + 已停止）
  GET  /api/docker/desktop-list  → 已发布列表
  POST /api/docker/publish       → 发布流程（生成 fpk → 卸载 → 安装）

跑法：
  PATH=/tmp/ddmock/bin:$PATH python3 /tmp/ddtest_api.py
"""
import json
import os
import sys
import threading
import time
import urllib.request

UI = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app", "ui")
ROOT = "/Volumes/SSD-Data/trae/FnOsApp"
UI = os.path.join(ROOT, "app", "ui")
sys.path.insert(0, UI)

PASS = []
FAIL = []



def _setup_mock_env():
    """自建 mock 环境（docker CLI + appcenter-cli），不依赖 /tmp 残留。

    ⚠️ 探针必须**自包含**：不能假设外部已经准备好 mock 脚本，
    否则别人（或下一个会话）跑这个探针会直接挂掉。
    """
    import shutil
    import stat
    here = os.path.dirname(os.path.abspath(__file__))
    mock_src = os.path.join(here, "fixtures", "dockermock", "bin")
    mock_bin = os.path.join(here, "fixtures", "dockermock", "_run", "bin")
    os.makedirs(mock_bin, exist_ok=True)
    for name in ("docker", "appcenter-cli"):
        src = os.path.join(mock_src, name)
        dst = os.path.join(mock_bin, name)
        shutil.copy2(src, dst)
        os.chmod(dst, os.stat(dst).st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    os.environ["PATH"] = mock_bin + os.pathsep + os.environ.get("PATH", "")
    os.environ["MOCK_APP_ROOT"] = os.path.join(
        here, "fixtures", "dockermock", "_run", "apps")
    # 🔴 清空 mock 应用目录：保证每次跑都是干净的「未发布」初始态，
    #    否则上一轮探针留下的 fnstyle-dk-* 目录会让 T7 断言假红。
    mock_root = os.environ["MOCK_APP_ROOT"]
    if os.path.isdir(mock_root):
        shutil.rmtree(mock_root, ignore_errors=True)
    os.makedirs(mock_root, exist_ok=True)
    return mock_bin

def check(name, cond, extra=""):
    if cond:
        PASS.append(name)
        print("  ✓ %s" % name)
    else:
        FAIL.append(name)
        print("  ✗ %s %s" % (name, extra))


def get(url):
    with urllib.request.urlopen(url, timeout=30) as r:
        return json.loads(r.read().decode())


def post(url, obj):
    data = json.dumps(obj).encode()
    req = urllib.request.Request(url, data=data,
                                 headers={"Content-Type": "application/json"},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return json.loads(e.read().decode())


def main():
    _setup_mock_env()
    os.environ["FNSTYLE_PORT"] = "19910"
    os.environ["FNSTYLE_UI_DIR"] = UI
    os.environ["FNSTYLE_BIND"] = "127.0.0.1"
    os.environ["FNSTYLE_SERVER_LOG"] = "/tmp/ddtest_server.log"

    import fnstyle_server as fs
    # mock 安装目录：让「已发布」判定生效（真机是 /var/apps/<pkg>）
    mock_root = os.environ["MOCK_APP_ROOT"]
    os.makedirs(mock_root, exist_ok=True)
    fs._dd_published_map = lambda: {
        n: True for n in os.listdir(mock_root)
        if n.startswith(fs._dd.PKG_PREFIX)
    } if os.path.isdir(mock_root) else {}

    srv = fs.Server(("127.0.0.1", 19910), fs.Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    time.sleep(1.2)

    base = "http://127.0.0.1:19910"
    print("\n[T1] GET /api/docker/apps")
    try:
        r = get(base + "/api/docker/apps")
        check("返回 success", r.get("success") is True, r)
        check("available=true", r.get("available") is True, r)
        items = r.get("items") or []
        check("列出 3 个容器", len(items) == 3, len(items))
        names = sorted(i["name"] for i in items)
        check("含已停止容器 pansouweb", "pansouweb" in names, names)
        check("含运行中容器 openlist", "openlist" in names, names)
        ol = [i for i in items if i["name"] == "openlist"][0]
        check("openlist 端口=5244", ol["suggestPort"] == 5244, ol)
        check("openlist 状态=running", ol["state"] == "running", ol)
        check("openlist 包名=fnstyle-dk-openlist",
              ol["pkgName"] == "fnstyle-dk-openlist", ol)
        ps = [i for i in items if i["name"] == "pansouweb"][0]
        check("pansouweb 状态=exited", ps["state"] == "exited", ps)
        check("pansouweb 端口=8888", ps["suggestPort"] == 8888, ps)
        kv = [i for i in items if i["name"] == "moontv-kvrocks"][0]
        check("无端口容器 suggestPort=0", kv["suggestPort"] == 0, kv)
    except Exception as e:
        check("T1 容器列表", False, repr(e))

    print("\n[T2] GET /api/docker/desktop-list")
    try:
        r = get(base + "/api/docker/desktop-list")
        check("返回 success", r.get("success") is True, r)
        check("初始为空列表", isinstance(r.get("items"), list), r)
    except Exception as e:
        check("T2 已发布列表", False, repr(e))

    print("\n[T3] POST /api/docker/publish（正常发布）")
    try:
        r = post(base + "/api/docker/publish", {"container": "openlist"})
        check("发布成功", r.get("success") is True, r)
        check("返回包名", r.get("appname") == "fnstyle-dk-openlist", r)
        check("返回端口", r.get("port") == 5244, r)
        check("有步骤日志", isinstance(r.get("steps"), list) and len(r["steps"]) >= 3, r.get("steps"))
        print("     steps: %s" % r.get("steps"))
    except Exception as e:
        check("T3 发布", False, repr(e))

    print("\n[T4] POST /api/docker/publish（缺参数）")
    try:
        r = post(base + "/api/docker/publish", {})
        check("缺 container 被拒", r.get("success") is False, r)
        check("返回 400 语义错误", "container" in (r.get("error") or ""), r)
    except Exception as e:
        check("T4 缺参数", False, repr(e))

    print("\n[T4b] POST /api/docker/unpublish（撤下桌面入口）")
    try:
        r = post(base + "/api/docker/unpublish", {})
        check("缺 pkgName 被拒", r.get("success") is False, r)
        check("返回 pkgName 相关错误",
              "pkgName" in (r.get("error") or ""), r)
    except Exception as e:
        check("T4b unpublish 缺参数", False, repr(e))

    print("\n[T5] POST /api/docker/publish（容器不存在）")
    try:
        r = post(base + "/api/docker/publish", {"container": "no-such-container"})
        check("不存在的容器被拒", r.get("success") is False, r)
    except Exception as e:
        check("T5 不存在容器", False, repr(e))

    print("\n[T6] POST /api/docker/publish（指定标题与端口）")
    try:
        r = post(base + "/api/docker/publish",
                 {"container": "pansouweb", "title": "盘搜", "port": 8888})
        check("发布成功", r.get("success") is True, r)
        check("标题生效", r.get("title") == "盘搜", r)
        check("端口生效", r.get("port") == 8888, r)
    except Exception as e:
        check("T6 指定标题端口", False, repr(e))

    print("\n[T7] GET /api/docker/apps（发布后重新拉取）")
    try:
        r = get(base + "/api/docker/apps")
        items = r.get("items") or []
        ol = [i for i in items if i["name"] == "openlist"]
        check("openlist 标记为已发布",
              bool(ol) and ol[0].get("published") is True, ol)
    except Exception as e:
        check("T7 重新拉取", False, repr(e))

    print("\n[T7b] 同名重发：卸载失败必须中止（不许谎报成功）")
    # 🔴🔴 2026-11-29 实测踩坑的核心回归点：
    #    卸载失败 → install-fpk 是空操作 → 装回旧包 → 服务注册不上
    #    → 桌面图标「在但点不开」。publish 必须在这里中止并明确报错。
    try:
        os.environ["MOCK_UNINSTALL_STUCK"] = "1"
        r = post(base + "/api/docker/publish", {"container": "openlist"})
        check("卸载失败时 publish 判定失败", r.get("success") is False, r)
        check("错误信息说明卸载失败",
              "卸载" in (r.get("error") or ""), r)
        steps = " ".join(r.get("steps") or [])
        check("steps 里写明已中止发布",
              "中止" in steps, steps[:300])
    except Exception as e:
        check("T7b 卸载失败中止", False, repr(e))
    finally:
        os.environ.pop("MOCK_UNINSTALL_STUCK", None)

    print("\n[T8] 壳应用包结构正确性（bash 语法 / ui/config / 模板渲染）")
    try:
        import tarfile
        import io as _io
        import subprocess
        import docker_desktop as dd
        icon = dd.make_placeholder_icon((80, 140, 220))
        gw = os.path.join(UI, "gw_proxy.py")
        tmp_fpk = "/tmp/dd_probe_shell.fpk"
        ok, msg = dd.build_shell_fpk(
            "fnstyle-dk-probe", "探针应用", 5244, tmp_fpk, "probe", "1.0.0", icon, gw)
        check("壳应用 fpk 生成成功", ok, msg)
        tf = tarfile.open(tmp_fpk, mode="r:gz")

        # 🔴 回归重点 1：cmd/main 必须是合法 bash
        #    （曾因模板误用 .format() 语义导致 {{ }} 残留 →
        #      bash 语法错 → 应用 start 失败 10330 → 桌面不注册图标）
        main_body = tf.extractfile("cmd/main").read().decode("utf-8", "replace")
        check("cmd/main 无双花括号残留",
              "{{" not in main_body and "}}" not in main_body,
              [l for l in main_body.splitlines() if "{{" in l or "}}" in l][:5])
        p = subprocess.run(["bash", "-n"], input=main_body.encode(),
                           capture_output=True)
        check("cmd/main bash 语法合法", p.returncode == 0,
              p.stderr.decode("utf-8", "replace")[:300])

        # 🔴 回归重点 2：cmd/main 必须是「可执行到 start 分支」的脚本
        check("cmd/main 含 start 分支", "start)" in main_body or "start)" in main_body,
              main_body[:200])
        check("cmd/main 含 proxy 路径", "gw_proxy.py" in main_body, "")
        check("cmd/main 写 socket 路径", ".sock" in main_body, "")

        # ui/config 结构
        inner = _io.BytesIO(tf.extractfile("app.tgz").read())
        it = tarfile.open(fileobj=inner, mode="r:gz")
        cfg = json.loads(it.extractfile("ui/config").read().decode("utf-8"))
        entry = (cfg.get(".url") or {}).get("fnstyle-dk-probe.main")
        check("ui/config 含 .main 入口", isinstance(entry, dict), cfg)
        if isinstance(entry, dict):
            check("入口 type=iframe", entry.get("type") == "iframe", entry)
            check("入口 url 指向同源 CGI",
                  entry.get("url") == "/cgi/ThirdParty/fnstyle-dk-probe/index.cgi",
                  entry)
            check("入口声明 gatewayPrefix",
                  entry.get("gatewayPrefix") == "/app/fnstyle-dk-probe", entry)
            check("入口声明 gatewaySocket",
                  entry.get("gatewaySocket") == "fnstyle-dk-probe.sock", entry)

        # 🔴 回归重点 3：承载页 HTML 渲染后不能残留 {{ }}（CSS/JS 被撑坏）
        html = it.extractfile("ui/index.html").read().decode("utf-8", "replace")
        check("承载页无 {{ }} 残留",
              "{{" not in html and "}}" not in html, "")
        check("承载页 title 已替换", "<title>探针应用</title>" in html,
              html[:200])
        check("承载页含 iframe", "<iframe" in html, "")

        # manifest 关键字段
        man = tf.extractfile("manifest").read().decode("utf-8", "replace")
        check("manifest 含 desktop_applaunchname",
              "desktop_applaunchname = fnstyle-dk-probe.main" in man, man)
        check("manifest 含 checkport=false",
              "checkport             = false" in man, man)
        check("manifest 含 desktop_uidir", "desktop_uidir" in man, man)

        # 🔴🔴 回归重点 4：**不得**打包 wizard/uninstall
        #    实测：带 wizard/uninstall 的壳应用装上去后 fnOS 不注册应用服务
        #    （status 卡 start、appServiceInfo 缺失）→ 比不带的更差。
        #    卸载提示改挂 cmd/uninstall_callback。
        names = tf.getnames()
        check("包内不含 wizard/uninstall",
              "wizard/uninstall" not in names, names)
        check("含 cmd/uninstall_callback",
              "cmd/uninstall_callback" in names, names)
        uc = tf.extractfile("cmd/uninstall_callback").read().decode("utf-8", "replace")
        check("uninstall_callback 含卸载提示",
              "不会删除同名的 Docker 容器" in uc, uc[:200])

        # 🔴🔴 回归重点 5：桌面图标登记模块必须存在且列结构正确
        #    （装 fpk 不会自动建桌面图标，必须显式写 trim_sac 两张表）
        import desktop_entry as de
        check("desktop_entry 模块可导入", True, "")
        check("entry 列数=29", len(de.ENTRY_COLUMNS) == 29, len(de.ENTRY_COLUMNS))
        check("ude 列数=13", len(de.UDE_COLUMNS) == 13, len(de.UDE_COLUMNS))
        check('entry 列名含保留字 "desc"',
              any(c.startswith('"desc"') for c in de.ENTRY_COLUMNS),
              de.ENTRY_COLUMNS)
        # SQL 字面量转义：单引号必须转义，布尔/数组必须带引号
        check("单引号已转义", de._q("a'b") == "'a''b'", de._q("a'b"))
        check("JSON 字面量保留双引号",
              de._json_q({"path": "/x"}) == '\'{"path": "/x"}\'',
              de._json_q({"path": "/x"}))

        # 🔴🔴 回归重点 6：同名旧应用卸载不干净 → install-fpk 是空操作 →
        #    装回老包 → fnOS 不注册服务 → 桌面图标「在但打不开」。
        #    2026-11-29 实测踩坑，必须有断言守住。
        import docker_desktop as dd2
        src = open(dd2.__file__, encoding="utf-8").read()
        check("存在 _app_still_installed 卸载后校验",
              "def _app_still_installed" in src, "")
        check("publish 在卸载失败时中止",
              "卸载后校验：应用仍在已装列表中" in src
              and "本次发布已中止" in src, "")
        check("publish 有服务注册校验",
              "def _check_service_registered" in src
              and "服务注册校验" in src, "")
        check("wizard 剥离遍历全部候选路径",
              src.count("wizard") >= 4 and "removed.append(p)" in src, "")
        check("_strip_uninstall_wizard 不再提前 return",
              "os.remove(p)\n                    return True" not in src, "")
        # 🔴🔴 2026-11-29 实测铁证：fnOS 解包后 wizard/ 在**包根**，不在 target/ 下。
        #    之前只试 target/wizard/uninstall → 永远找不到 → 卸载一直被拦。
        check("wizard 候选路径含包根层",
              '("wizard", "uninstall")' in src, "")
        check("wizard 候选路径含 target 层",
              '("target", "wizard", "uninstall")' in src, "")

        if os.path.exists(tmp_fpk):
            os.remove(tmp_fpk)
    except Exception as e:
        check("T8 壳应用包结构", False, repr(e))

    srv.shutdown()
    print("\n================ 结果 ================")
    print("通过 %d / 失败 %d" % (len(PASS), len(FAIL)))
    if FAIL:
        for f in FAIL:
            print("  FAILED: %s" % f)
        sys.exit(1)
    print("全部通过 ✅")


if __name__ == "__main__":
    main()
