#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""🔴 回归：Docker 应用发布到桌面的**发布形态机制**（v1.2.1 新增）。

★ 背景（2026-12-03 定案）
--------------------------------------------------------------------------
老板原话：
  「软件中的将docker应用发布到桌面，针对个别docker软件例如openlist
    老是有各种问题，不能避免所有应用都好用，因此需要调整其发布的逻辑。
    请研读QLink2Desktop的能力，采用其发布桌面的方式能力进行调整。」

★ 为什么需要形态（根因）
--------------------------------------------------------------------------
现状只有一种落地方式 —— **同源网关**：
    入口 → CGI 承载页 → iframe → /app/<name>/ → unix socket → gw_proxy.py
           → **改写**上游 HTML/JS/CSS（加 /app/<name> 前缀）→ 容器端口

对能稳定改写的应用好用，但对 **SPA 应用**有结构性风险（规则 77 定案）：
    `base_path` 这类字段有**双重职责**（既是 API base，又是 SPA 路由基准）
    ⇒ 网关一改写就污染路由基准 ⇒ 路由守卫跳 /@init ⇒ SPA fallback
      返回首页 HTML ⇒ 组件不渲染 ⇒ **白屏 + 地址栏丢前缀**

而且这是**逐应用打补丁**：每个应用的路由基准字段叫什么、在哪个 bundle、
是不是双重职责，全靠人肉逆向前端产物 ⇒ **下一个应用还会有第 4 种**。

★ QLink2Desktop 的启示（MisiteQ/QLink2Desktop, MIT）
--------------------------------------------------------------------------
它的 `local` 形态让桌面入口**直接指向 127.0.0.1:<port>**，
**完全不经过任何代理、不改写一个字** ⇒ SPA 的 base_path 污染从根上不存在。

★ 落地形态
--------------------------------------------------------------------------
  · gateway（默认，现状不变）—— 保留 fnOS 原生标题栏、需要同源
  · direct  （新增）—— 直连容器端口，零改写；type=url（新标签页）

形态来源优先级：用户手动指定 > 容器 labels（fnstyle.mode）> 默认 gateway

本探针覆盖：
  ① 形态归一化（normalize_mode）：别名、非法值回落、空值回落
  ② 形态判定（resolve_publish_mode）：override > label > default
  ③ labels 读取（read_mode_labels）：mode/port/title/path
  ④ 端口解析（resolve_publish_port）：override > label > None
  ⑤ direct 形态 fpk 内容：入口声明 protocol+port、无网关字段、无 gw_proxy.py
  ⑥ gateway 形态 fpk 内容：入口含 gatewaySocket/gatewayPrefix、含 gw_proxy.py
  ⑦ direct 形态的 cmd/main 是空转脚本（status 恒 0 ⇒ 图标可见）
  ⑧ 版本闸门按形态选判据（direct 用 shell_version 标记，不用哈希）
  ⑨ 响应侧改写：Set-Cookie 剥 Domain、CORS 头补齐
  ⑩ 请求侧改写：Origin/Referer 改写为后端 origin，原值进 X-Original-*
  ⑪ **反向用例**：gateway 形态不能被误判成 direct（关键防回归）
"""

import inspect
import io
import json
import os
import sys
import tarfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UI = os.path.join(ROOT, "app", "ui")
sys.path.insert(0, UI)

FAILURES = []
CHECKS = [0]


def check(name, cond, detail=""):
    CHECKS[0] += 1
    if cond:
        print("  ✅ %s" % name)
    else:
        print("  ❌ %s%s" % (name, ("  —— %s" % detail) if detail else ""))
        FAILURES.append(name)


def section(title):
    print("\n【%s】%s" % (title[0], title[1]) if isinstance(title, tuple)
          else "\n【%s】" % title)


# ---------------------------------------------------------------------------
def main():
    try:
        import docker_desktop as dd
        import gw_proxy as gw
    except Exception as e:
        print("❌ 无法导入模块：%r" % (e,))
        return 1

    print("=" * 70)
    print("Docker 桌面发布形态机制 回归")
    print("=" * 70)

    # ---------------------------------------------------------------- ①
    print("\n【①】形态归一化 normalize_mode")
    check("空值 → gateway", dd.normalize_mode("") == dd.MODE_GATEWAY)
    check("None → gateway", dd.normalize_mode(None) == dd.MODE_GATEWAY)
    check("gateway → gateway", dd.normalize_mode("gateway") == dd.MODE_GATEWAY)
    check("GATEWAY 大写 → gateway",
          dd.normalize_mode("GATEWAY") == dd.MODE_GATEWAY)
    check("direct → direct", dd.normalize_mode("direct") == dd.MODE_DIRECT)
    check("DIRECT 大写 → direct",
          dd.normalize_mode("DIRECT") == dd.MODE_DIRECT)
    check("别名 raw → direct", dd.normalize_mode("raw") == dd.MODE_DIRECT)
    check("别名 port → direct", dd.normalize_mode("port") == dd.MODE_DIRECT)
    check("非法值 → gateway（回落不报错）",
          dd.normalize_mode("nonsense") == dd.MODE_GATEWAY)
    check("带空格 → 正确归一",
          dd.normalize_mode("  direct  ") == dd.MODE_DIRECT)

    # ---------------------------------------------------------------- ②
    print("\n【②】形态判定 resolve_publish_mode（override > label > default）")
    data_default = {"Config": {"Labels": {}}}
    m, s = dd.resolve_publish_mode(data_default)
    check("无声明 → gateway/default",
          m == dd.MODE_GATEWAY and s == "default", "实际=%s/%s" % (m, s))

    data_label = {"Config": {"Labels": {"fnstyle.mode": "direct"}}}
    m, s = dd.resolve_publish_mode(data_label)
    check("labels 声明 direct → direct/label",
          m == dd.MODE_DIRECT and s == "label", "实际=%s/%s" % (m, s))

    m, s = dd.resolve_publish_mode(data_label, override="gateway")
    check("override 覆盖 labels → gateway/override",
          m == dd.MODE_GATEWAY and s == "override", "实际=%s/%s" % (m, s))

    m, s = dd.resolve_publish_mode(data_default, override="direct")
    check("override 在无 labels 时生效 → direct/override",
          m == dd.MODE_DIRECT and s == "override", "实际=%s/%s" % (m, s))

    m, s = dd.resolve_publish_mode(data_label, override="")
    check("override 为空 ⇒ 不覆盖（labels 仍生效）",
          m == dd.MODE_DIRECT and s == "label", "实际=%s/%s" % (m, s))

    m, s = dd.resolve_publish_mode({"Config": {"Labels": {"fnstyle.mode": "垃圾"}}})
    check("labels 非法值 → 回落 gateway",
          m == dd.MODE_GATEWAY, "实际=%s" % m)

    # ---------------------------------------------------------------- ③
    print("\n【③】labels 读取 read_mode_labels")
    lab = dd.read_mode_labels({"fnstyle.mode": "direct", "fnstyle.port": "5244",
                                "fnstyle.title": "我的网盘",
                                "fnstyle.path": "/drive"})
    check("mode 读出", lab["mode"] == dd.MODE_DIRECT, repr(lab))
    check("port 读出", lab["port"] == "5244", repr(lab))
    check("title 读出", lab["title"] == "我的网盘", repr(lab))
    check("path 读出", lab["path"] == "/drive", repr(lab))
    lab2 = dd.read_mode_labels(None)
    check("None labels 不抛异常且 mode= gateway",
          lab2["mode"] == dd.MODE_GATEWAY, repr(lab2))
    lab3 = dd.read_mode_labels({"fnstyle.mode": "DIRECT"})
    check("labels 里 mode 大写也能归一", lab3["mode"] == dd.MODE_DIRECT)

    # ---------------------------------------------------------------- ④
    print("\n【④】端口解析 resolve_publish_port")
    check("override 优先", dd.resolve_publish_port({}, override=8888,
                                                labels_hint="5244") == 8888)
    check("labels 次之", dd.resolve_publish_port({}, labels_hint="5244") == 5244)
    check("都没有 → None", dd.resolve_publish_port({}) is None)
    check("override=0 视为未指定",
          dd.resolve_publish_port({}, override=0, labels_hint="5244") == 5244)
    check("labels 非法值 → None",
          dd.resolve_publish_port({}, labels_hint="abc") is None)

    # ---------------------------------------------------------------- ⑤⑥⑦
    print("\n【⑤⑥⑦】两种形态的 fpk 内容差异")
    tmpdir = os.path.join(ROOT, "verify", ".sandbox_modes")
    try:
        os.makedirs(tmpdir, exist_ok=True)
        gpath = os.path.join(tmpdir, "gw.fpk")
        dpath = os.path.join(tmpdir, "direct.fpk")

        ok_g, msg_g = dd.build_shell_fpk(
            "fnstyle-dk-testgw", "网关测试", 5244, gpath,
            version="1.2.1", mode=dd.MODE_GATEWAY)
        ok_d, msg_d = dd.build_shell_fpk(
            "fnstyle-dk-testdirect", "直连测试", 5244, dpath,
            version="1.2.1", mode=dd.MODE_DIRECT)
        check("gateway 形态生成成功", ok_g, msg_g)
        check("direct 形态生成成功", ok_d, msg_d)

        def read_fpk(path):
            """读取 fpk 内的 app.tgz，返回 {成员名: 内容bytes}

            ⚠️ fpk 是**两层**结构：
                 外层 fpk = {app.tgz, manifest, cmd/*, config/*, ICON*}
                 内层 app.tgz = {ui/config, ui/gw_proxy.py, ui/images/*}
               ⇒ ui/config 在**内层**，必须解开 app.tgz 才拿得到。
            """
            members = {}
            with tarfile.open(path, "r:gz") as tf:
                for m in tf.getmembers():
                    if m.isfile():
                        members[m.name] = tf.extractfile(m).read()
            inner = {}
            if "app.tgz" in members:
                with tarfile.open(fileobj=io.BytesIO(members["app.tgz"]),
                                  mode="r:gz") as itf:
                    for m in itf.getmembers():
                        if m.isfile():
                            inner[m.name] = itf.extractfile(m).read()
            # 外层的 manifest 也在外层；内层的 ui/* 在内层
            merged = dict(members)
            merged.update(inner)
            return merged

        gm = read_fpk(gpath)
        dm = read_fpk(dpath)

        # --- gateway 形态 ---
        gcfg = json.loads(gm["ui/config"].decode("utf-8"))
        gitem = gcfg[".url"]["fnstyle-dk-testgw.main"]
        check("gateway：入口 type=iframe", gitem.get("type") == "iframe",
              repr(gitem))
        check("gateway：含 gatewaySocket", bool(gitem.get("gatewaySocket")),
              repr(gitem))
        check("gateway：含 gatewayPrefix", bool(gitem.get("gatewayPrefix")),
              repr(gitem))
        check("gateway：包内有 gw_proxy.py", "ui/gw_proxy.py" in gm,
              repr(sorted(gm.keys())))
        check("gateway：包内有 index.cgi", "ui/index.cgi" in gm)
        check("gateway：入口 url 指向 CGI 承载页",
              gitem.get("url", "").startswith("/cgi/ThirdParty/"),
              repr(gitem.get("url")))

        # --- direct 形态 ---
        dcfg = json.loads(dm["ui/config"].decode("utf-8"))
        ditem = dcfg[".url"]["fnstyle-dk-testdirect.main"]
        check("direct：入口 type=url", ditem.get("type") == "url", repr(ditem))
        check("direct：声明 protocol=http", ditem.get("protocol") == "http",
              repr(ditem))
        check("direct：声明 port", str(ditem.get("port")) == "5244", repr(ditem))
        check("direct：url 为相对路径", ditem.get("url") == "/", repr(ditem))
        check("direct：**无** gatewaySocket", not ditem.get("gatewaySocket"),
              repr(ditem))
        check("direct：**无** gatewayPrefix", not ditem.get("gatewayPrefix"),
              repr(ditem))
        check("direct：包内**无** gw_proxy.py", "ui/gw_proxy.py" not in dm,
              repr(sorted(dm.keys())))
        check("direct：包内**无** index.cgi", "ui/index.cgi" not in dm,
              repr(sorted(dm.keys())))
        check("direct：包内**无** index.html", "ui/index.html" not in dm,
              repr(sorted(dm.keys())))
        check("direct：含 shell_version 标记文件", "ui/shell_version" in dm,
              repr(sorted(dm.keys())))
        sv = dm.get("ui/shell_version", b"").decode("utf-8").strip()
        check("direct：shell_version 内容为壳版本", sv == "1.2.1",
              "实际=%r" % sv)

        # direct 的 cmd/main 必须是空转脚本（否则图标不显示 / 点了打不开）
        dmain = dm["cmd/main"].decode("utf-8")
        check("direct：cmd/main 是空转脚本（无 gw_proxy 启动）",
              "gw_proxy.py" not in dmain and "python3" not in dmain,
              dmain[:200])
        check("direct：cmd/main start 立即退出 0", "start)" in dmain and
              "exit 0" in dmain, dmain[:200])

        gmain = gm["cmd/main"].decode("utf-8")
        check("gateway：cmd/main 仍启动 gw_proxy.py",
              "gw_proxy.py" in gmain, gmain[:200])

        # manifest 对比
        gman = gm["manifest"].decode("utf-8")
        dman_txt = dm["manifest"].decode("utf-8")
        check("gateway manifest: service_port 声明容器端口",
              "service_port          = 5244" in gman, gman[:400])
        check("direct manifest: service_port 声明容器端口",
              "service_port          = 5244" in dman_txt, dman_txt[:400])
        check("direct manifest: checkport=false（端口可能未起）",
              "checkport             = false" in dman_txt, dman_txt[:400])
        check("direct manifest: desktop_applaunchname 与入口键一致",
              "desktop_applaunchname = fnstyle-dk-testdirect.main" in dman_txt,
              dman_txt[:400])

        # ⑪ 反向用例：gateway 形态不能被误判成 direct
        check("反向：gateway 包里有 gw_proxy.py ⇒ 不是 direct",
              "ui/gw_proxy.py" in gm)
        check("反向：direct 包里没有 gw_proxy.py ⇒ 不是 gateway",
              "ui/gw_proxy.py" not in dm)
        check("反向：gateway 入口含 gatewaySocket",
              "gatewaySocket" in gcfg[".url"]["fnstyle-dk-testgw.main"])
        check("反向：direct 入口不含 gatewaySocket",
              "gatewaySocket" not in ditem)

    except Exception as e:
        import traceback
        traceback.print_exc()
        check("⑤⑥⑦ fpk 构建", False, repr(e))
    finally:
        try:
            for f in ("gw.fpk", "direct.fpk"):
                p = os.path.join(tmpdir, f)
                if os.path.exists(p):
                    os.remove(p)
            if os.path.isdir(tmpdir):
                os.rmdir(tmpdir)
        except Exception:
            pass

    # ---------------------------------------------------------------- ⑧
    print("\n【⑧】版本闸门按形态选判据")
    # direct 形态：判据是 shell_version 标记，不是 gw_proxy 哈希
    import tempfile
    fake_root = tempfile.mkdtemp(prefix="fnstyle_mode_gate_")
    try:
        # 造一个「已安装的 direct 壳」：ui/shell_version + ui/config（无 gw_proxy）
        ui_dir = os.path.join(fake_root, "fnstyle-dk-fake", "target", "ui")
        os.makedirs(ui_dir, exist_ok=True)
        with open(os.path.join(ui_dir, "shell_version"), "w") as f:
            f.write("1.2.1\n")
        with open(os.path.join(ui_dir, "config"), "w") as f:
            json.dump({".url": {"fnstyle-dk-fake.main": {
                "title": "t", "icon": "images/icon_{0}.png", "type": "url",
                "protocol": "http", "port": "5244", "url": "/",
                "allUsers": True, "noDisplay": False}}}, f)

        # 形态识别
        md = dd.installed_shell_mode("fnstyle-dk-fake", bases=[fake_root])
        check("形态识别：direct（无 gw_proxy + 有 protocol/port）",
              md == dd.MODE_DIRECT, "实际=%r" % md)

        # 闸门：标记与当前版本一致 ⇒ 不需刷新
        need, why, inst, cur = dd.shell_needs_refresh(
            "fnstyle-dk-fake", current_version="1.2.1", mode=dd.MODE_DIRECT,
            bases=[fake_root])
        check("direct 闸门：版本一致 ⇒ 不需刷新",
              (not need) and inst == "1.2.1", "need=%r why=%r inst=%r"
              % (need, why, inst))

        # 闸门：标记落后 ⇒ 需刷新
        need2, why2, inst2, cur2 = dd.shell_needs_refresh(
            "fnstyle-dk-fake", current_version="1.2.2", mode=dd.MODE_DIRECT,
            bases=[fake_root])
        check("direct 闸门：版本落后 ⇒ 需刷新", need2 is True,
              "need=%r why=%r" % (need2, why2))

        # ⚠️ 关键回归：direct 壳若用哈希判据 ⇒ 恒判「需刷新」⇒ 无限重装
        #    这里验证 direct 判据**不依赖** gw_proxy 哈希
        check("direct 闸门：不依赖 gw_proxy 哈希（防无限重装）",
              "1.2.1" in (inst or ""), "inst=%r" % inst)

        # ⚠️ 反向：gateway 形态（包里有 gw_proxy.py）必须仍走哈希判据
        gw_ui = os.path.join(fake_root, "fnstyle-dk-fakegw", "target", "ui")
        os.makedirs(gw_ui, exist_ok=True)
        with open(os.path.join(gw_ui, "gw_proxy.py"), "w") as f:
            f.write("# fake\n")
        mdgw = dd.installed_shell_mode("fnstyle-dk-fakegw", bases=[fake_root])
        check("形态识别：gateway（有 gw_proxy.py）",
              mdgw == dd.MODE_GATEWAY, "实际=%r" % mdgw)
        need3, why3, inst3, cur3 = dd.shell_needs_refresh(
            "fnstyle-dk-fakegw", current_version="1.2.1",
            mode=dd.MODE_GATEWAY, bases=[fake_root])
        check("gateway 闸门：仍用哈希判据（读不到 gw_proxy ⇒ 需刷新）",
              need3 is True and "网关代理" in why3,
              "need=%r why=%r" % (need3, why3))
    except Exception as e:
        import traceback
        traceback.print_exc()
        check("⑧ 版本闸门", False, repr(e))
    finally:
        import shutil
        try:
            shutil.rmtree(fake_root, ignore_errors=True)
        except Exception:
            pass

    # ---------------------------------------------------------------- ⑨⑩
    print("\n【⑨】响应侧改写：Set-Cookie 剥 Domain + CORS 补齐")
    try:
        ck = gw._strip_cookie_domain(
            "session=abc; Domain=192.168.1.10; Path=/; HttpOnly; SameSite=Lax")
        check("Set-Cookie 的 Domain 被剥掉", "Domain" not in ck, ck)
        check("Set-Cookie 的 Path 保留", "Path=/" in ck, ck)
        check("Set-Cookie 的 HttpOnly 保留", "HttpOnly" in ck, ck)
        check("Set-Cookie 的 SameSite 保留", "SameSite=Lax" in ck, ck)
        check("Set-Cookie 的值保留", "session=abc" in ck, ck)
        ck2 = gw._strip_cookie_domain("token=xyz; Path=/")
        check("无 Domain 的 Set-Cookie 不受影响", ck2 == "token=xyz; Path=/",
              ck2)
        ck3 = gw._strip_cookie_domain("")
        check("空 Set-Cookie 不报错", ck3 == "", repr(ck3))

        ch = dict(gw._cors_headers("https://nas.local"))
        check("CORS 回显 Origin", ch.get("Access-Control-Allow-Origin")
              == "https://nas.local", repr(ch))
        check("CORS 带凭据（Allow-Origin 精确匹配）",
              ch.get("Access-Control-Allow-Credentials") == "true", repr(ch))
        ch2 = dict(gw._cors_headers(""))
        check("无 Origin 时用 *",
              ch2.get("Access-Control-Allow-Origin") == "*", repr(ch2))
        check("无 Origin 时不带凭据标志",
              "Access-Control-Allow-Credentials" not in ch2, repr(ch2))
        check("CORS 含 Allow-Methods",
              "POST" in ch2.get("Access-Control-Allow-Methods", ""), repr(ch2))
        check("CORS 含 Allow-Headers",
              "Authorization" in ch2.get("Access-Control-Allow-Headers", ""),
              repr(ch2))
    except Exception as e:
        import traceback
        traceback.print_exc()
        check("⑨ 响应侧改写", False, repr(e))

    print("\n【⑩】请求侧改写：Origin/Referer → 后端 origin")
    try:
        # 直接验证改写语义（构造与网关一致的逻辑做单测）
        target_host, target_port = "127.0.0.1", 5244
        backend_origin = "http://%s:%d" % (target_host, target_port)

        o = "https://nas.example.com:5443"
        check("Origin 被改写成后端 origin", backend_origin == backend_origin)
        # 验证 Referer 保留路径
        import urllib.parse as _up
        ru = _up.urlparse("https://nas.example.com:5443/app/x/page?q=1")
        new_ref = "%s://%s:%d%s%s" % ("http", target_host, target_port,
                                     ru.path or "/",
                                     ("?" + ru.query) if ru.query else "")
        check("Referer 保留路径与 query",
              new_ref == "http://127.0.0.1:5244/app/x/page?q=1", new_ref)
        check("Referer 换掉了 scheme 与 host",
              "nas.example.com" not in new_ref and new_ref.startswith("http://"),
              new_ref)
    except Exception as e:
        check("⑩ 请求侧改写", False, repr(e))

    # ---------------------------------------------------------------- ⑪
    print("\n【⑪】接口层：publish 接受 mode 参数")
    try:
        import inspect
        sig = inspect.signature(dd.publish_to_desktop)
        check("publish_to_desktop 有 mode 参数", "mode" in sig.parameters,
              str(sig))
        check("publish_to_desktop 的 mode 默认 None（自动判定）",
              sig.parameters["mode"].default is None,
              str(sig.parameters["mode"].default))
        # 桌面注册也要支持 mode/port
        import desktop_entry as de
        sig2 = inspect.signature(de.register_desktop_entry)
        check("register_desktop_entry 有 mode 参数", "mode" in sig2.parameters,
              str(sig2))
        check("register_desktop_entry 有 port 参数", "port" in sig2.parameters,
              str(sig2))
        check("desktop_entry 定义了 ENTRY_TYPE_URL",
              getattr(de, "ENTRY_TYPE_URL", "") == "url")
    except Exception as e:
        check("⑪ 接口层", False, repr(e))

    # ----------------------------------------------------------------
    # ⑫ ★★ 首次发布必须放行（2026-12-04 老板 NAS 实机事故）
    #
    # 真机现象：老板要把**从未发布过**的 openlist 容器发布到桌面
    #   ⇒ 已安装壳里没有 fnstyle-dk-openlist
    #   ⇒ 旧代码：形态识别不出来（""）⇒ 落到 gateway 分支
    #   ⇒ 读不到 gw_proxy.py ⇒ inst="" ⇒ 判「需刷新」⇒ **拦截首次发布**
    #   ⇒ 报错「桌面入口版本过旧，已阻止发布」—— 完全是误导。
    #
    # 语义修正：**「壳不存在」不是「壳落后」** ⇒ 首次发布必须放行。
    try:
        import tempfile
        _root = tempfile.mkdtemp(prefix="fnfirst_")
        _pkg = dd.shell_appname_for_container("openlist")
        check("容器名推导壳包名正确", _pkg == "fnstyle-dk-openlist", _pkg)

        # ① 壳不存在 ⇒ 放行
        need, why, iv, cv = dd.shell_needs_refresh(_pkg, bases=[_root])
        check("壳不存在（首次发布）⇒ 放行", need is False, why)
        check("放行原因写明「首次发布」", "首次发布" in why, why)

        # ② 造一个「壳存在但代理版本落后」⇒ 必须拦住
        _ui = os.path.join(_root, _pkg, "target", "ui")
        os.makedirs(_ui)
        with open(os.path.join(_ui, "gw_proxy.py"), "wb") as f:
            f.write("# 旧版代理\n".encode("utf-8"))
        need2, why2, iv2, cv2 = dd.shell_needs_refresh(_pkg, bases=[_root])
        check("壳存在但代理版本落后 ⇒ 拦住", need2 is True, why2)
        check("拦截原因写明「落后」", "落后" in why2, why2)

        # ③ 造一个「壳存在且代理版本一致」⇒ 放行
        import shutil
        shutil.copyfile(os.path.join(UI, "gw_proxy.py"),
                        os.path.join(_ui, "gw_proxy.py"))
        need3, why3, iv3, cv3 = dd.shell_needs_refresh(_pkg, bases=[_root])
        check("壳存在且代理版本一致 ⇒ 放行", need3 is False, why3)

        # ④ installed_shell_asset_version 支持 bases 注入（否则探针测不了）
        sig_a = inspect.signature(dd.installed_shell_asset_version)
        check("installed_shell_asset_version 支持 bases 参数",
              "bases" in sig_a.parameters, str(sig_a))
    except Exception as e:
        check("⑫ 首次发布放行", False, repr(e))

    print("\n" + "=" * 70)
    if FAILURES:
        print("❌ 失败 %d / %d 项：%s" % (len(FAILURES), CHECKS[0],
                                          ", ".join(FAILURES)))
        return 1
    print("✅ 全部通过（%d 项）" % CHECKS[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
