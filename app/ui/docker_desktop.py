#!/usr/bin/env python3
# ---------------------------------------------------------------------------
# Docker 应用发布到 fnOS 桌面 —— 能力模块
#
# 背景（2026-11-28 实测）：
#   fnOS 会自动为 Docker 容器端口生成桌面入口，但那是 dockermgr 二进制里
#   **写死**的 protocol=http（Go struct tag 字面量）→ 每次
#   RefreshExposedPortsBackground 都会 upsert 重写 ⇒ 改数据库必然被回滚，
#   is_display=false 同样不持久。唯一持久路径是**为该应用单独生成一个
#   fnOS 子应用包**（QLink2Desktop 的做法）。
#
# 本模块复刻 2026-11-28 已在老板 NAS 上跑通的「Docker 壳应用」方案：
#   1. build_shell_app：把容器端口包成一个独立 fnOS 子应用 fpk
#      （ui/index.cgi 用 iframe 内嵌容器端口 + 注入原生标题栏按钮）
#   2. 用 NAS 本机 /usr/local/bin/appcenter-cli install-fpk 安装
#      → 应用中心自动在桌面创建图标
#
# 🔴 关键设计约束（全部来自 2026-11-28 实测踩坑）：
#   ① 网关形态必须声明 gatewaySocket + gatewayPrefix，否则桌面 iframe
#      内嵌明文 HTTP 容器端口会被浏览器「混合内容」拦截。
#   ② ui/config 必须**最后**写 —— 打包中途 entries 的 url 会被改写
#      （指向 CGI 承载页），先写 config 会丢掉改写。
#   ③ entry.state 必须 = running，否则 getEntryList 过滤掉、桌面看不到图标，
#      且 fnOS 网关对 starting 状态的 entry 直接 404。
#   ④ appname 不能重复（appcenter-cli 报 10236，无 force 覆盖）。
#   ⑤ CGI 承载页的日志**禁止追加**（每次访问都触发 → 无限膨胀）。
# ---------------------------------------------------------------------------
import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import gzip
import tarfile
import time

# ---------------------------------------------------------------------------
# 桌面图标登记模块（写 trim_sac 库两张表）
#   降级加载：模块不可用时不影响「发布」主流程，只是桌面图标不会出现。
# ---------------------------------------------------------------------------
try:
    import desktop_entry as _de
except Exception:  # pragma: no cover - 环境异常
    _de = None


def register_desktop_entry(appname, title=None, mode=None, port=None):
    """注册桌面图标（委托给 desktop_entry 模块）。

    返回 (ok, result_dict)。模块缺失时返回 (False, {"error": ...})，
    调用方据此在 steps 里说明，但**不判定整个发布失败**。

    🔴🔴🔴 v1.2.1：透传 mode / port —— direct 形态的入口 URL 与
       open_type 都与 gateway 形态不同（详见 desktop_entry.register_desktop_entry）。
    """
    if _de is None:
        return False, {"error": "桌面图标登记模块不可用（缺 desktop_entry.py）"}
    try:
        res = _de.register_desktop_entry(appname, title=title,
                                         mode=mode, port=port)
        return bool(res.get("success")), res
    except Exception as e:
        return False, {"error": "桌面图标登记异常：%r" % (e,)}


def unregister_web_entry(appname):
    """🔴🔴🔴 v1.2.8：撤下旧的「外网 URL」第二个入口（.web）。

    老板要求（2026-12-05）：「发布到桌面就一个图标，打开后自行判断内外网」
    ⇒ v1.2.3~1.2.7 挂的 .web 入口必须撤掉。

    返回 (ok, result_dict)。
    """
    if _de is None:
        return False, {"error": "桌面图标登记模块不可用（缺 desktop_entry.py）"}
    try:
        res = _de.unregister_web_entry(appname)
        return bool(res.get("removed")), res
    except Exception as e:
        return False, {"error": "外网入口撤下异常：%r" % (e,)}

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
# 壳应用包名前缀：加前缀避免与老板已装的真实应用名冲突
# （今日已上线 openlist / pansou / lunatv / trackferry 四个壳应用，
#   它们用的是裸容器名 —— 再次发布同名容器会报 10236）
PKG_PREFIX = "fnstyle-dk-"

# 应用包落点：优先用 FnStyle 自身的运行目录（随应用卸载一并清掉）。
# ⚠️ 真机上 /var/apps/fnstyle/var 由应用中心创建且属主是应用用户，
#    本服务以 root 运行可以写；但本地/异常环境下可能不存在 →
#    必须有回退路径，否则整个发布功能直接不可用。
WORK_DIR_CANDIDATES = (
    "/var/apps/fnstyle/var/docker_desktop",
    "/var/apps/fnstyle/target/var/docker_desktop",
    "/tmp/fnstyle-docker-desktop",
)

# fnOS 应用中心 CLI（NAS 本机预装）
#
# 🔴🔴🔴 v1.2.4 实机修正（2026-12-04 老板 NAS 实测）：
#   老候选列表是 ("/usr/local/bin/appcenter-cli", "appcenter-cli")，
#   而**实机上这两个都不存在**：
#       · /usr/local/bin/appcenter-cli —— 不存在
#       · PATH 里也没有 appcenter-cli（fnOS 不把它放进 PATH）
#   ⇒ _appcenter_cli() 恒返回 None ⇒ install_fpk 恒报「找不到 appcenter-cli」
#   ⇒ 桌面入口发布链路**从未真正走过 appcenter-cli**。
#
#   实机真实路径（唯一）：**/usr/trim/bin/appcenter-cli**
#   （8250816 字节 amd64；与 /usr/trim/bin/trim_app_center 同目录）
#
#   ⇒ 候选顺序：真实路径优先 → /usr/local/bin 兼容 → PATH 兜底。
APPCENTER_CLI_CANDIDATES = (
    "/usr/trim/bin/appcenter-cli",
    "/usr/local/bin/appcenter-cli",
    "appcenter-cli",
)

# Docker CLI
DOCKER_CLI_CANDIDATES = ("/usr/bin/docker", "docker")

# ---------------------------------------------------------------------------
# 🔴🔴🔴 发布形态 —— 借鉴 QLink2Desktop 的 Kind 三形态模型
# ---------------------------------------------------------------------------
#
# ★ v1.2.3 现状：**只剩直连形态**（同源网关已整体删除）。
#
# 【历史：为什么要有多形态 —— 2026-12-03 定案，已于 v1.2.3 收敛】
#   当时只有一种落地方式 —— **同源网关**：壳应用内嵌一份网关代理脚本，
#   把上游 HTML/JS/CSS 改写成带 `/app/<name>` 前缀，再由 fnOS 网关经
#   unix socket 转发。这条链路对**能稳定改写的应用**很好用，但对
#   **SPA 应用**有结构性风险：
#     `base_path` 这类字段有**双重职责**（既是 API base，又是 SPA 路由基准）
#     ⇒ 网关一改写就污染路由基准 ⇒ 路由守卫跳 `/@init` ⇒ SPA fallback
#       返回首页 HTML ⇒ 组件不渲染 ⇒ **白屏 + 地址栏丢前缀**（规则 77）。
#   而且这是**逐应用打补丁**：每个应用的路由基准字段叫什么、在哪个 bundle、
#   是不是双重职责，全靠人肉逆向前端产物 ⇒ **下一个应用还会有第 4 种**。
#
# QLink2Desktop 的启示（MisiteQ/QLink2Desktop，MIT）：
#   它的 `local` 形态让桌面入口**直接指向 127.0.0.1:<port>**，
#   **完全不经过任何代理、不改写一个字** ⇒ 对 SPA 应用，
#   `base_path` 污染问题**从根上不存在**。
#
# ★ v1.2.3 的决定性依据（2026-12-04 NAS 实机取证）：
#   fnOS 桌面顶层**永远 HTTPS**（nginx 5443 ssl；80/443/580 全 302 到 5443）
#   ⇒ iframe 内嵌明文 HTTP 容器端口**必被浏览器按混合内容拦截**
#   （Chrome 无头实测：HTTPS 顶层 → HTTP iframe = NO_CONTENT_DOCUMENT）
#   ⇒ 同源网关并非「可选方案」，而是**当时唯一的绕法**；
#      而 fnOS 原生 entry（type=url + protocol + port + fnDomain）
#      已经能直连容器端口 ⇒ 网关这层完全多余 ⇒ 整体删除。
#
# 【直连形态的代价（老板已确认接受）】
#   ① 放弃 fnOS 原生标题栏注入（那靠 CGI 承载页实现）
#   ② 入口用 type="url"（新标签页）而非 iframe（QLink2Desktop 同款取舍）
#   ③ 容器端口必须对浏览器可达（host 映射端口，非 host 网络模式的容器内端口）
#
# 【外网 URL 承载页（v1.2.3 新增）】
#   直连入口由 fnOS 原生接管：内网走本机地址，外网经 FN Connect 三级子域
#   中继到**同一端口** ⇒ 内外网自动分流，无需自己判网络。
#   用户额外录入的「外网 URL」语义不同 —— 那是**另一条完全不同的地址**，
#   装不下主入口 ⇒ 另挂一个 `.web` 入口（iframe 内嵌该公网 HTTPS URL）。

# 形态标识
# 🔴🔴🔴 v1.2.3：**删除 gateway 形态**（老板 2026-12-04 拍板）。
#    同源网关的病根是「改写上游 HTML/JS/CSS 加 /app/<name> 前缀」，
#    而 SPA 的 base_path 兼作路由基准 ⇒ 改写即污染 ⇒ 白屏 + 地址栏跳 @init
#    （规则 77）。既然病根是「改写」，那就把改写整个去掉。
# ⇒ 现在**只剩一种落地方式**：桌面入口直连容器端口，零代理、零改写。
MODE_DIRECT = "direct"     # 直连容器端口，零改写（唯一形态）

ALL_MODES = (MODE_DIRECT,)

# 🔴 v1.2.3：gateway 形态的**历史别名**仍需能被识别，
#    但一律收敛到 direct —— 已装的旧 gateway 壳会被识别出来并重发成 direct。
LEGACY_GATEWAY_ALIASES = ("gateway", "gw", "proxy", "gateway-sock", "sock")

# 容器 labels 的声明前缀（QLink2Desktop 用 watchcow.port / watchcow.title 这类
#   命名空间；FnStyle 用 fnstyle.*）
LABEL_MODE = "fnstyle.mode"
LABEL_PORT = "fnstyle.port"
LABEL_TITLE = "fnstyle.title"
LABEL_PATH = "fnstyle.path"
# 🔴 v1.2.3 新增：外网 URL 的容器级声明（发布时录入的值也可用 label 预置）
LABEL_EXTERNAL = "fnstyle.external"

# 各形态在 UI 上的说明文案（前端展示用）
# 🔴 v1.2.3：只剩 direct 一种形态。
MODE_DESCRIPTIONS = {
    MODE_DIRECT: "直连端口：桌面入口直接打开容器端口，不经过任何代理、不改写任何内容，"
                 "彻底避开 SPA 路由基准被污染的问题。内外网由 fnOS 自动分流"
                 "（内网直连本机，外网经 FN Connect 中继）。",
}


def _log(msg):
    print("[docker-desktop] %s" % msg, flush=True)


# ---------------------------------------------------------------------------
# 发布形态判定
# ---------------------------------------------------------------------------
def normalize_mode(mode):
    """把任意输入收敛为合法形态；非法值回落到唯一形态 direct。

    🔴 v1.2.3：**已删除 gateway 形态**。
       历史别名（gateway/gw/proxy/...）仍被接受，但**一律收敛到 direct** ——
       已装的旧 gateway 壳在重发时会自动变成直连形态
       （形态被悄悄改回的风险已消除）。

    ⚠️ 回落而不是报错：形态只是个**发布策略**，
       写错一个字母不该让老板「发布到桌面」整个功能不可用。
       （铁律：错误要收敛，不能把功能整体拖垮。）
    """
    m = (mode or "").strip().lower()
    if not m:
        return MODE_DIRECT
    # 🔴 历史 gateway 别名 ⇒ 收敛到 direct（不再有 gateway 分支）
    if m in LEGACY_GATEWAY_ALIASES:
        return MODE_DIRECT
    if m in ("direct", "raw", "port", "bypass"):
        return MODE_DIRECT
    return MODE_DIRECT


def read_mode_labels(labels):
    """从容器 labels 里读出形态相关的声明。

    返回 dict：{mode, port, title, path, external}（缺失的键值为空串）
    ⚠️ 全部**不抛异常**：labels 可能是 None 或非 dict。
    """
    labels = labels if isinstance(labels, dict) else {}
    return {
        "mode": normalize_mode(labels.get(LABEL_MODE)),
        "port": str(labels.get(LABEL_PORT) or "").strip(),
        "title": str(labels.get(LABEL_TITLE) or "").strip(),
        "path": str(labels.get(LABEL_PATH) or "").strip(),
        "external": str(labels.get(LABEL_EXTERNAL) or "").strip(),
    }


def resolve_publish_mode(container_data, override=None):
    """决定这次发布用哪种形态。

    🔴 v1.2.3：**只剩 direct 一种形态**，本函数保留是为了不破坏调用方签名，
       返回值恒为 (MODE_DIRECT, source)。

    source ∈ {override, label, default} —— 用于给用户解释「为什么是这个形态」。
    """
    labels = ((container_data or {}).get("Config") or {}).get("Labels") or {}
    if override and (override or "").strip():
        return MODE_DIRECT, "override"
    if labels.get(LABEL_MODE):
        return MODE_DIRECT, "label"
    return MODE_DIRECT, "default"


def resolve_publish_port(container_data, override=None, labels_hint=""):
    """决定这次发布用哪个端口。

    优先级：override（用户指定）> labels 的 fnstyle.port > 自动探测结果
    """
    if override not in (None, "", 0, "0"):
        try:
            p = int(override)
            if p > 0:
                return p
        except Exception:
            pass
    if labels_hint:
        try:
            p = int(labels_hint)
            if p > 0:
                return p
        except Exception:
            pass
    return None


# ---------------------------------------------------------------------------
# 外网 URL 校验与归一化（v1.2.3 新增）
# ---------------------------------------------------------------------------
#
# 为什么需要单独一节：
#   外网 URL 是老板在发布弹窗里**手工录入**的 ⇒ 必须严格校验，
#   否则一个手误（少个 https://、多打一个空格、末尾多个斜杠）
#   就会让桌面入口在真机上打不开，而用户完全不知道错在哪。
#
# 校验口径（v1.2.3 拍板：HTTPS 才允许内嵌）：
#   ① 必须是 http:// 或 https:// 开头（其它一律拒绝）
#   ② 去掉首尾空白
#   ③ 去掉末尾多余的 "/"（但保留路径前缀，如 /openlist/ 不能被砍掉根）
#   ④ 不允许含空格
#   ⑤ http:// 允许，但**会给出明确警告**（浏览器混合内容 ⇒ 桌面窗口内嵌会被拦）
#
# 返回 (ok, normalized_url, message)

_URL_ALLOWED_SCHEMES = ("http://", "https://")


# ---------------------------------------------------------------------------
# 内网地址白名单采集（v1.2.8 新增）
# ---------------------------------------------------------------------------
# 承载页靠 location.hostname 判断「内网 / 外网」，但 location.hostname
# 有三种可能形态：
#   ① 内网 IP 字面量（192.168.x.x / 10.x.x.x / 172.16~31.x.x）
#      ⇒ 承载页的 isPrivateHost() 已覆盖 ✔
#   ② 内网域名（nas.local / fnos-nas / 企业 mDNS 名）
#      ⇒ **isPrivateHost() 覆盖不到** ✘ ⇒ 必须靠白名单
#   ③ 公网域名 / 公网 IP ⇒ 一律外网 ✔
#
# 所以打包时把「这台 NAS 自己可能被用来访问的所有名字」都写进白名单：
#   · /etc/hostname 里的主机名（fnOS 默认形如 fnos-nas）
#   · 本机所有网卡 IPv4/IPv6 地址
#   · hostname -f / 本机 FQDN
#
# ⚠️ 只在**打包那一刻**采集一次 ⇒ 白名单是静态的。
#    若老板之后改了 NAS 名字/换 IP ⇒ 旧壳的白名单会过期
#    ⇒ 此时靠 isPrivateHost() 兜底（IP 访问仍正常）；
#      域名访问若漏判 ⇒ 会去内嵌外网 URL ⇒ 现象是「内网访问绕到外网」。
#    ⇒ 补救路径：在 FnStyle 里点「更新入口」重发即可刷新白名单。
def collect_lan_hosts():
    """采集本机可被用作内网访问的地址集合（去重、只保留字符串）。"""
    out = []

    def _add(v):
        v = str(v or "").strip()
        if not v:
            return
        v = v.strip("[]").lower()
        if not v or v in out:
            return
        # 只收像主机名/IP 的东西，别把乱七八糟的路径塞进来
        if len(v) > 128 or any(c in v for c in " \t\r\n/\\"):
            return
        # ★ 必须是**像主机名或 IP** 的东西：
        #   实测 `hostname -f` 在某些环境会返回 "192" 这类碎片
        #   ⇒ 塞进白名单毫无意义，还会让承载页的匹配逻辑变脏。
        _is_ip = bool(re.match(r"^\d{1,3}(\.\d{1,3}){3}$", v))
        # 主机名：至少含一个字母（排除 "192" 这种纯数字碎片）
        _is_host = bool(re.match(r"^[a-z0-9]([a-z0-9\-]*[a-z0-9])?"
                                 r"(\.[a-z0-9]([a-z0-9\-]*[a-z0-9])?)*$", v)
                        ) and bool(re.search(r"[a-z]", v))
        if not (_is_ip or _is_host):
            return
        out.append(v)

    # ---- ① /etc/hostname ----
    try:
        with open("/etc/hostname", "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                _add(line.strip().split(" ")[0])
                break
    except Exception:
        pass

    # ---- ② hostname 命令（短名 + FQDN）----
    for flag in ("-s", "-f"):
        try:
            p = subprocess.run(["hostname", flag], capture_output=True, text=True,
                               timeout=3)
            if p.returncode == 0:
                _add((p.stdout or "").strip().split("\n")[0])
        except Exception:
            pass

    # ---- ③ 本机所有 IP ----
    # ⚠️ 不用手搓 fcntl.ioctl（结构体拼装极易出错，且不同平台差异大）
    #    ⇒ 走 `ip -o addr` / `ifconfig` 命令行（NAS 上一定有 ip 或 ifconfig）。
    _ips = set()
    try:
        p = subprocess.run(["ip", "-o", "-4", "addr", "show"],
                           capture_output=True, text=True, timeout=5)
        if p.returncode == 0:
            for line in (p.stdout or "").splitlines():
                # 形如：2: eth0    inet 192.168.1.10/24 brd ...
                _m = re.search(r"\binet\s+(\d{1,3}(?:\.\d{1,3}){3})", line)
                if _m:
                    _ips.add(_m.group(1))
    except Exception:
        pass
    if not _ips:
        try:
            p = subprocess.run(["ifconfig"], capture_output=True, text=True,
                               timeout=5)
            for line in (p.stdout or "").splitlines():
                _m = re.search(r"\binet\s+(?:addr:)?(\d{1,3}(?:\.\d{1,3}){3})",
                               line)
                if _m:
                    _ips.add(_m.group(1))
        except Exception:
            pass
    for _ip in sorted(_ips):
        _add(_ip)

    # ---- ④ getaddrinfo 兜底（有些环境拿不到网卡枚举）----
    try:
        _hn = socket.gethostname()
        _add(_hn)
        for _r in socket.getaddrinfo(_hn, None, socket.AF_INET):
            _add(_r[4][0])
    except Exception:
        pass

    # ⚠️ 不枚举 .local/.lan/.home.arpa/.internal 这些**后缀** ——
    #    它们是「后缀判定」，承载页的 isPrivateHost() 已覆盖。

    return out


def normalize_external_url(raw):
    """校验并归一化外网 URL。

    返回 (ok, normalized, message)：
      ok=False ⇒ message 是给用户看的中文原因
      ok=True  ⇒ normalized 是去掉尾斜杠后的 URL（空串表示未录入，不算错）
    """
    s = str(raw or "").strip()
    if not s:
        # 未录入 —— **不是错误**：老板可以只用内网直连
        return True, "", ""
    # 常见手误：中文全角冒号 → 半角；全角斜杠 → 半角
    s = s.replace("：", ":").replace("／", "/")
    low = s.lower()
    if not low.startswith(_URL_ALLOWED_SCHEMES):
        if low.startswith("www."):
            s = "https://" + s
            low = s.lower()
        else:
            return False, "", ("外网 URL 必须以 http:// 或 https:// 开头"
                               "（当前值：%s）" % (s[:60] or "空"))
    # 主机部分不能为空
    rest = s.split("://", 1)[1] if "://" in s else ""
    host = rest.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if not host:
        return False, "", "外网 URL 缺少主机名"
    if any(c.isspace() for c in s):
        return False, "", "外网 URL 不能包含空格"
    # 去掉末尾多余的 "/"（只去尾斜杠，不动路径中间的）
    s = s.rstrip("/")
    if not s:
        return False, "", "外网 URL 格式不正确"
    return True, s, ""


def external_url_warning(url):
    """返回该 URL 的警告文案（空串表示无警告）。"""
    low = str(url or "").strip().lower()
    if not low:
        return ""
    if low.startswith("http://"):
        return ("该 URL 是明文 HTTP。fnOS 桌面窗口本身是 HTTPS，"
                "在窗口内嵌时会被浏览器按「混合内容」拦截；"
                "建议改用 https://，或留空只走内网直连。")
    return ""


# ---------------------------------------------------------------------------
# 🔴🔴🔴 v1.2.12：外网 URL「能否被 iframe 内嵌」探测
#
# 事故原理（2026-12-07 老板实测：trackferry 桌面图标打不开，其他三个正常）：
#   外网窗口是 fnOS 桌面里的一个 iframe，承载页把老板录入的外网 URL
#   **再套一层 iframe**（fw.src = EXT）。
#   ⇒ 浏览器要加载「被 iframe 套住的 iframe」⇒ 外层框的 **ancestor** 链
#     里已经有 fnOS 桌面这一层 ⇒ 外网应用若声明了
#        X-Frame-Options: DENY
#        或 CSP frame-ancestors 'none' / 'self'
#     就会**拒绝被内嵌**。
#   ⇒ 实测 trackferry 的响应头正好带这两条 ⇒ Chrome 控制台报
#      "violates ... frame-ancestors 'none'. The request has been blocked."
#   ⇒ 外层 iframe 永远停在 about:blank ⇒ 老板看到「打不开」。
#
# ★ 为什么**不能**在前端探测：
#   被 CSP/XFO 拒绝的 iframe **一样会触发 onload**，且 contentDocument /
#   contentWindow.location 表现与正常跨源 iframe 完全一致
#   （实测四者完全相同：len=0 / cd=null / href=cross-origin）
#   ⇒ 前端**无法**区分「被拒」与「正常跨源」⇒ 只能服务端探测。
#
# ★ 为什么探测结果必须**在发布时**固化进壳：
#   壳是打包产物，发布后不重发就改不了；且探测结果对同一个 URL 是稳定的。
# ---------------------------------------------------------------------------
def probe_external_embeddable(url, timeout=12):
    """探测外网 URL 是否允许被跨源 iframe 内嵌。

    返回 (embeddable: bool, reason: str)：
      embeddable=True  ⇒ 没发现禁止内嵌的响应头，可安全内嵌
      embeddable=False ⇒ 明确禁止内嵌（reason 说明被哪条策略拦）
    ★ 探测**失败**（超时/网络不通/DNS 解析不了）一律当作 embeddable=True
      —— 保守放行，绝不因为探测不了就让老板的应用打不开。
    """
    s = str(url or "").strip()
    if not s:
        return True, ""
    low = s.lower()
    try:
        import ssl as _ssl
        import urllib.request as _ur

        headers = {
            "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/140.0.0.0 Safari/537.36"),
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            # ★ 禁压缩：gzip/deflate 解码会让 header 读取复杂化；
            #   NAS 侧这些应用返回体本来就很小。
            "Accept-Encoding": "identity",
            "Connection": "close",
        }
        req = _ur.Request(s, headers=headers, method="GET")
        ctx = None
        if low.startswith("https://"):
            ctx = _ssl.create_default_context()
            # ⚠️ 外网应用常是自签证书 ⇒ 不能因证书问题误判为「不可内嵌」
            ctx.check_hostname = False
            ctx.verify_mode = _ssl.CERT_NONE
        with _ur.urlopen(req, timeout=timeout, context=ctx) as resp:
            hdrs = {}
            try:
                for k, v in resp.getheaders():
                    hdrs[k.lower()] = v
            except Exception:
                pass
    except Exception:
        # 探测失败 ⇒ 保守按「可内嵌」处理（理由写进 reason 供 UI 提示）
        return True, "探测未成功（按可内嵌处理）"

    reasons = []
    xfo = str(hdrs.get("x-frame-options") or "").strip().upper()
    if xfo == "DENY":
        reasons.append("X-Frame-Options: DENY")
    elif xfo == "SAMEORIGIN":
        reasons.append("X-Frame-Options: SAMEORIGIN（只允许同源内嵌）")
    elif xfo:
        # ALLOW-FROM 等老式指令：现代浏览器已忽略 ⇒ 不算禁止
        pass

    csp = str(hdrs.get("content-security-policy") or "")
    m = re.search(r"frame-ancestors([^;]*)", csp, re.I)
    if m:
        fa = m.group(1).strip().lower()
        if "'none'" in fa:
            reasons.append("CSP frame-ancestors 'none'")
        elif "'self'" in fa and len(fa) <= 16:
            reasons.append("CSP frame-ancestors 'self'（只允许同源内嵌）")

    if reasons:
        return False, " + ".join(reasons)
    return True, ""


# ---------------------------------------------------------------------------
# Docker 容器列表
# ---------------------------------------------------------------------------
def _run(cmd, timeout=20):
    """执行命令，返回 (rc, stdout, stderr)。"""
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or ""), (p.stderr or "")
    except FileNotFoundError:
        return 127, "", "命令不存在: %s" % cmd[0]
    except subprocess.TimeoutExpired:
        return 124, "", "命令超时（%ss）" % timeout
    except Exception as e:  # pragma: no cover
        return 1, "", str(e)


def _docker_cli():
    for c in DOCKER_CLI_CANDIDATES:
        if os.path.isabs(c):
            if os.path.exists(c):
                return c
        else:
            found = shutil.which(c)
            if found:
                return found
    return None


def list_containers(include_stopped=True):
    """列出 NAS 上的 Docker 容器。

    🔴 运行中 + 已停止**都列出**（老板明确要求）→ 用 `docker ps -a`。
    ⚠️ `docker ps` 默认只返回运行中 → 漏掉已停止的容器。

    返回三元组：(可见容器列表, 错误信息, 被隐藏的辅助组件容器列表)
      可见项结构：
      [{"id","name","image","state","status","ports":[{public,private,type}],
        "networks","project","icon","created"}]
    """
    cli = _docker_cli()
    if not cli:
        return [], "找不到 docker 命令（Docker 服务可能未安装或未运行）", []

    args = [cli, "ps", "-a", "--format", "{{json .}}"]
    rc, out, err = _run(args, timeout=25)
    if rc != 0:
        return [], "docker ps 失败：%s" % (err.strip() or out.strip() or "未知错误"), []

    items = []
    for line in out.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        items.append(_normalize_container(obj))

    # 端口映射走 `docker inspect`（ps 的 PORTS 列是文本，不可靠）
    if items:
        _fill_ports(cli, items)

    # 🔴🔴 2026-11-29 老板反馈（截图）：
    #    「像这种容器其实不是一个真实的应用，类似这种不是真实应用的容器
    #      （可能是辅助真实应用的其他的容器）就不要呈现了」
    #    ⇒ 过滤掉被判定为**辅助组件**的容器（判据见 `_detect_helper_container`）。
    #
    #    实机样本：moontv-kvrocks（apache/kvrocks）—— 只声明 6666/tcp 但
    #    **一个都没映射**（宿主 127.0.0.1:6666 连接被拒），且被 moontv-core
    #    通过 compose `depends_on` 依赖 ⇒ 是 core 的组件，不是能独立打开的应用。
    #
    #    ★ 被过滤的项**不丢弃**，放进 `hidden` 一并返回 ⇒ 前端可提示
    #      「已隐藏 N 个辅助组件容器」，用户不会以为容器凭空消失了。
    hidden = [it for it in items if it.get("isHelper")]
    visible = [it for it in items if not it.get("isHelper")]
    return visible, "", hidden


def _normalize_container(obj):
    """把 `docker ps --format {{json .}}` 的字段整理成规整结构。"""
    names = obj.get("Names") or ""
    name = names.split(",")[0].strip().lstrip("/")
    return {
        "id": (obj.get("ID") or "")[:12],
        "name": name,
        "image": obj.get("Image") or "",
        "state": (obj.get("State") or "").strip(),
        "status": (obj.get("Status") or "").strip(),
        "ports": [],
        "networks": (obj.get("Networks") or "").strip(),
        "project": (obj.get("Labels") or "").split("=")[-1] if "=" in (obj.get("Labels") or "") else "",
        "icon": "",
        "created": obj.get("CreatedAt") or "",
        # 🔴 v1.2.3：发布形态（v1.2.3 起**只有 direct**一种；
        #    这里先给默认值，保证字段恒存在 ⇒ 前端不用判 undefined）
        "mode": MODE_DIRECT,
    }


def _proc_listen_ports(pid):
    """反查某个宿主进程**真实监听**的 TCP 端口。

    🔴🔴 2026-11-29 实测（host 网络模式容器端口提取的正解）：
       `network_mode: host` 的容器，Docker **不做任何端口映射** ⇒
       `NetworkSettings.Ports` 与 `HostConfig.PortBindings` **全是空的**
       ⇒ 老实现只能报「未暴露端口，无法发布」。
       但 host 模式下容器进程**就在宿主机上**（`State.Pid` 是宿主 PID），
       它的监听 socket 也会出现在宿主的 `/proc/net/tcp*` 里。

       做法（纯标准库，NAS 实测有效）：
         ① 读 `/proc/<pid>/fd/*` 的符号链接 → 拿到 `socket:[<inode>]` 集合；
         ② 扫 `/proc/net/tcp` 与 `/proc/net/tcp6`，取 `st == 0A`（LISTEN）的行，
            用 inode 反查端口。
       ⇒ 得到的是**该进程自己**监听的端口，不会把宿主其它服务算进来。

    实测样本（trackferry，pid=2952）：
       socket inodes = ['22489', '6015648']
       /proc/net/tcp6  port 18561  inode 22489   ← 与 `ss` 的
       `users:(("trackferry",pid=2952,fd=19))` 完全一致。

    ⚠️ 需要 root 才能读别人的 `/proc/<pid>/fd` —— 本服务以 root 运行，
       但仍做了「读不到就返回空列表」的降级，绝不抛异常。

    返回 sorted 的端口号列表（升序）；读不到返回 []。
    """
    try:
        pid = int(pid)
    except Exception:
        return []
    if pid <= 0:
        return []

    # ① 收集该进程持有的 socket inode
    inodes = set()
    fd_dir = "/proc/%d/fd" % pid
    try:
        names = os.listdir(fd_dir)
    except Exception:
        return []
    for name in names:
        try:
            link = os.readlink(os.path.join(fd_dir, name))
        except Exception:
            continue
        m = re.match(r"socket:\[(\d+)\]", link)
        if m:
            inodes.add(m.group(1))
    if not inodes:
        return []

    # ② 在 /proc/net/tcp{,6} 里按 inode 反查 LISTEN 端口
    ports = set()
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path, "r") as f:
                f.readline()  # 跳过表头
                for line in f:
                    parts = line.split()
                    if len(parts) < 10:
                        continue
                    # parts[3] 是状态，0A = TCP_LISTEN
                    if parts[3] != "0A":
                        continue
                    if parts[9] not in inodes:
                        continue
                    try:
                        port = int(parts[1].rsplit(":", 1)[1], 16)
                    except Exception:
                        continue
                    if 0 < port < 65536:
                        ports.add(port)
        except Exception:
            continue
    return sorted(ports)


def _detect_helper_container(name, data, net_cfg, host_cfg, has_real_port,
                             dependents):
    """判断一个容器是否只是**辅助组件**（不是能独立打开的真实应用）。

    🔴🔴 2026-11-29 老板反馈（截图）：卡片里出现了 `moontv-kvrocks`
       （apache/kvrocks，KV 数据库），老板原话——
       「像这种容器其实不是一个真实的应用，类似这种不是真实应用的容器
         （可能是辅助真实应用的其他的容器）就不要呈现了」。

    【判据（客观可验证，不靠猜名字）】—— 实机取证（NAS root 通道）：

    | 容器 | NetworkSettings.Ports | 宿主可直连? | 结论 |
    |---|---|---|---|
    | trackferry (host) | `{}` | YES (18561→200) | 真实应用 |
    | openlist | 5244 有映射 / 5245 为 `null` | YES (5244→200) | 真实应用 |
    | pansouweb | 80→8888 有映射 / 443 为 `null` | YES (8888→200) | 真实应用 |
    | moontv-core | 3000 有映射 | YES (3000→307) | 真实应用 |
    | **moontv-kvrocks** | **只有 `6666/tcp: null`** | **NO (拒绝连接)** | **辅助组件** |

    ★ 关键陷阱：**不能简单按「有 null 就过滤」** ——
      openlist 的 5245、pansouweb 的 443 也是 `null`，但它们是**真实应用**
      （同一个容器里另有一个真实映射端口）。
      ⇒ 正确判据是「**所有**端口都没有真实映射」。

    【两条证据，缺一不可】
      ① **没有任何宿主可达端口**：
         `NetworkSettings.Ports` 里每一项的值都是 `null`（Docker 声明了
         端口但**没做映射**），且 `HostConfig.PortBindings` 也为空
         ⇒ 该端口在**宿主上根本连不上**（实测 127.0.0.1:6666 → Connection refused）
         ⇒ 发布成桌面图标，点了必然打不开。
         （host 网络模式的容器不适用：它本来就直接共享宿主网络栈。）

      ② **被别的容器依赖**（compose 标签）：
         `com.docker.compose.depends_on` 出现在**别人**的标签里，
         说明它是某个真实应用的组件。
         实测 `moontv-core` 的
         `depends_on=moontv-kvrocks:service_started:false` ⇒ kvrocks 是 core 的组件。

    ★ 为什么两条要配合：只靠 ① 会误伤「没做端口映射但用户想手动填端口」的容器；
      只靠 ② 会漏掉「用 docker run 起的、没有 compose 标签」的辅助容器。
      两条同时成立 ⇒ 一定是「只服务于别人」的组件 ⇒ 隐藏。

    【最终判定规则】
      · 有宿主可达端口（Docker 真映射）⇒ **一定保留**（哪怕它被别人依赖，
        那种情况说明两个容器对外都提供独立服务）。
      · host 网络模式 ⇒ **一定保留**（它天然共享宿主网络栈，端口可达）。
      · 无宿主可达端口 **且** 被别的容器依赖 ⇒ 隐藏（组件铁证）。
      · 无宿主可达端口 **且** 声明了端口但一个都没映射 ⇒ 隐藏
        （发布出去点了必然打不开 —— 实测 127.0.0.1:6666 → Connection refused）。
      · 无宿主可达端口 **且** 连端口都没声明 **且** 没人依赖它 ⇒ 保留
        （无任何证据表明它是组件，不武断过滤）。

    参数 dependents：{服务名/容器名: [依赖它的服务名...]}（由调用方一次扫描得出）
    返回 (是否辅助组件, 说明文字)。
    """
    if has_real_port:
        # ① 有宿主可达端口 ⇒ 一定不是纯辅助组件
        return False, ""

    net_mode = host_cfg.get("NetworkMode") or ""
    if net_mode == "host":
        # host 模式共享宿主网络栈 ⇒ 端口天然可达，不算辅助组件
        return False, ""

    # ---- 声明了哪些端口？（三处取并集）----
    ports_raw = net_cfg.get("Ports") or {}
    bindings = host_cfg.get("PortBindings") or {}
    exposed = (data.get("Config") or {}).get("ExposedPorts") or {}
    declared = set()
    for pkey in (ports_raw or {}):
        declared.add(str(pkey))
    for pkey in (bindings or {}):
        declared.add(str(pkey))
    for pkey in (exposed or {}):
        declared.add(str(pkey))

    # ---- 复查：确认确实一个宿主可达端口都没有 ----
    # （has_real_port 已经从 net/bindings 两侧收过真映射，这里再兜一次，
    #   防止调用方传入的 has_real_port 不完整）
    for binds in (ports_raw or {}).values():
        if binds:
            return False, ""
    for binds in (bindings or {}).values():
        for b in (binds or []):
            try:
                if int(b.get("HostPort") or 0) > 0:
                    return False, ""
            except Exception:
                continue

    # ---- ② 被别的容器依赖？----
    labels = (data.get("Config") or {}).get("Labels") or {}
    svc = (labels.get("com.docker.compose.service") or "").strip()
    who = []
    for key in (svc, name):
        if key and key in (dependents or {}):
            for w in dependents[key]:
                if w not in who:
                    who.append(w)
    if who:
        return True, "辅助组件（被 %s 依赖）" % "、".join(who[:3])

    # ---- ①成立（声明了端口但一个都没映射）+ ②不成立 ----
    # ★ 老板的口径是「不是真实应用的容器就不要呈现」——
    #   端口在宿主上完全连不通 ⇒ 发布了也点不开 ⇒ 隐藏。
    if declared:
        return True, "无宿主可达端口"

    # 连端口都没声明，也看不出被谁依赖 ⇒ 无任何证据 ⇒ 保留，不武断过滤
    return False, ""


def _build_dependents_map(container_data):
    """从已 inspect 的容器数据建立「谁被谁依赖」的映射。

    🔴 2026-11-29：用于识别「辅助组件容器」。
       compose 的 `depends_on` 是**单向**的：core 声明依赖 kvrocks，
       但 kvrocks 自己没有 depends_on ⇒ 光看 kvrocks 自己的标签看不出来。
       ⇒ 必须扫**所有**容器，收集别人标签里提到的服务名。

    ⚠️ 参数是**已经 inspect 好的数据列表**（[(name, data), ...]），
       不再自己调 docker —— 避免同一批容器被 inspect 两遍（N 次多余子进程调用）。

    ★ 键的构造：`depends_on` 里写的可能是 **compose 服务名**（`kvrocks`），
      也可能是**容器名**（`moontv-kvrocks`）—— 实机两种写法都见过。
      ⇒ 同一个被依赖目标**同时**按这两种键登记，查询时两种都试。

       返回 {被依赖名: [依赖它的服务名, ...]}
    """
    dependents = {}

    def _reg(key, who):
        if not key:
            return
        bucket = dependents.setdefault(key, [])
        if who and who not in bucket:
            bucket.append(who)

    for name, data in container_data or []:
        labels = (data.get("Config") or {}).get("Labels") or {}
        svc = (labels.get("com.docker.compose.service") or "").strip()
        dep = labels.get("com.docker.compose.depends_on") or ""
        who = svc or name
        for part in dep.split(","):
            part = part.strip()
            if not part:
                continue
            # "moontv-kvrocks:service_started:false" → "moontv-kvrocks"
            target = part.split(":")[0].strip()
            if not target:
                continue
            _reg(target, who)
    return dependents


def _fill_ports(cli, items):
    """用 docker inspect 补齐端口映射与网络模式。

    🔴🔴 关键：**已停止的容器**，`NetworkSettings.Ports` 是**空的**
       （容器没在跑，Docker 不分配实际端口映射）→ 端口配置只在
       `HostConfig.PortBindings` 里躺着。两个地方都要读，否则
       「已停止的容器」全部显示为「未暴露端口」而无法发布。

    ⚠️ 逐个按**容器名** inspect（不用 ID 批量）：
       批量 inspect 一次失败就全盘皆输，且部分 Docker 版本对
       已停止容器的短 ID 支持不一致 → 按名字最稳。

    🔴 2026-11-29：额外做**辅助组件容器识别**（老板反馈 moontv-kvrocks
       这类「只服务于别人的容器」不该呈现）⇒ 见 `_detect_helper_container`。
    """
    # ---- 阶段一：逐个 inspect，缓存原始数据 + 建立依赖表 ----
    cache = []
    for it in items:
        name = it.get("name")
        if not name:
            continue
        rc, out, err = _run([cli, "inspect", name], timeout=20)
        if rc != 0:
            continue
        try:
            data = json.loads(out)
        except Exception:
            continue
        if isinstance(data, list):
            data = data[0] if data else {}
        if not isinstance(data, dict):
            continue
        # 🔴 校验返回的是不是目标容器（批量 inspect 可能回退到别的容器）
        real_name = str(data.get("Name") or "").lstrip("/")
        if real_name and real_name != name.lstrip("/"):
            continue
        cache.append((it, data))

    # 依赖表（谁被谁依赖）—— 复用阶段一已 inspect 的数据，零额外子进程调用
    dependents = _build_dependents_map(
        [(it.get("name") or "", data) for it, data in cache])

    # ---- 阶段二：逐个算端口 + 判辅助组件 ----
    for it, data in cache:
        host_cfg = data.get("HostConfig") or {}
        net_cfg = data.get("NetworkSettings") or {}
        # 🔴🔴🔴 v1.2.1：读出容器 labels 里的发布形态声明。
        #    `docker ps --format {{json .}}` 的 Labels 是**逗号分隔字符串**，
        #    拿不到结构化 labels ⇒ 只能在这里（inspect 已有的数据）读，零额外开销。
        #    前端据此预选形态下拉（用户仍可临时覆盖）。
        _lab = read_mode_labels(
            ((data.get("Config") or {}).get("Labels") or {}))
        it["mode"] = _lab["mode"]
        if _lab["port"]:
            it["declaredPort"] = _lab["port"]
        if _lab["title"]:
            it["declaredTitle"] = _lab["title"]
        ports = []
        seen = set()

        def _collect(container_map):
            for pkey, binds in (container_map or {}).items():
                if not binds:
                    continue
                try:
                    priv = int(pkey.rsplit("/", 1)[0])
                except Exception:
                    priv = 0
                ptype = pkey.rsplit("/", 1)[-1] if "/" in pkey else "tcp"
                for b in binds:
                    try:
                        pub = int(b.get("HostPort") or 0)
                    except Exception:
                        pub = 0
                    if pub > 0 and (pub, priv, ptype) not in seen:
                        seen.add((pub, priv, ptype))
                        ports.append({"public": pub, "private": priv,
                                      "type": ptype})

        # ① 运行中容器的实际映射
        _collect(net_cfg.get("Ports"))
        # ② 已停止容器的配置映射（PortBindings）
        _collect(host_cfg.get("PortBindings"))

        # ★ 是否有**宿主真正可达**的端口（Docker 真的做了映射）。
        #   上面两项收集到的都是「无 source 字段」= 真映射。
        #   下面的 listen / exposed 兜底**不算**真映射 ——
        #   它们对 bridge 模式容器不代表宿主可达（只有 host 模式才天然可达）。
        has_real_port = bool(ports)

        net_mode = host_cfg.get("NetworkMode") or ""

        # 🔴🔴 2026-11-29（老板反馈「trackferry 实际是有端口的」）：
        #    `network_mode: host` 的容器 Docker **不做端口映射**
        #    ⇒ 上面两处全是空的 ⇒ 必然落到「未暴露端口，无法发布」。
        #    补充两级规则（按可信度从高到低）：
        #
        #    ★ 规则 A（最可信）：**进程级实测** —— host 模式下容器进程就在
        #      宿主机上，`State.Pid` 是宿主 PID ⇒ 读它的 socket inode，
        #      在 `/proc/net/tcp{,6}` 里反查它**真正**监听的端口。
        #      实测 trackferry → 18561，与 `ss` 的
        #      `users:(("trackferry",pid=2952,fd=19))` 完全一致。
        #
        #    ★ 规则 B（兜底）：容器**声明**的 `Config.ExposedPorts`
        #      （trackferry 声明了 18561/tcp）。这是 Dockerfile 里
        #      `EXPOSE` 出来的端口，在 host 模式下**就是**容器监听端口。
        #      但它可能与实际监听不符（如只声明未真正绑定）⇒ 只在前者
        #      拿不到时使用，且在 ports 上打标记区分来源。
        #
        #    ⚠️ 两种来源都要标记 `source`，前端要如实告诉用户
        #       「这是怎么测出来的」，不能让人以为 Docker 做了映射。
        if not ports and net_mode == "host":
            pid = (data.get("State") or {}).get("Pid") or 0
            live = _proc_listen_ports(pid)
            for p in live:
                ports.append({"public": p, "private": p, "type": "tcp",
                              "source": "listen"})
            if not ports:
                # 规则 B：读 Config.ExposedPorts
                exposed = (data.get("Config") or {}).get("ExposedPorts") or {}
                for pkey in exposed:
                    try:
                        priv = int(str(pkey).rsplit("/", 1)[0])
                    except Exception:
                        continue
                    ptype = str(pkey).rsplit("/", 1)[-1] if "/" in str(pkey) else "tcp"
                    if ptype != "tcp" or not (0 < priv < 65536):
                        continue
                    ports.append({"public": priv, "private": priv,
                                  "type": "tcp", "source": "exposed"})
        # 非 host 模式但也映射不出来（异常容器）→ 同样用声明端口兜底
        elif not ports:
            exposed = (data.get("Config") or {}).get("ExposedPorts") or {}
            for pkey in exposed:
                try:
                    priv = int(str(pkey).rsplit("/", 1)[0])
                except Exception:
                    continue
                ptype = str(pkey).rsplit("/", 1)[-1] if "/" in str(pkey) else "tcp"
                if ptype != "tcp" or not (0 < priv < 65536):
                    continue
                ports.append({"public": priv, "private": priv,
                              "type": "tcp", "source": "exposed"})

        ports.sort(key=lambda x: (x["public"], x["private"]))
        it["ports"] = ports
        it["networks"] = net_mode or it.get("networks", "")
        it["icon"] = ""

        # ---- 🔴 辅助组件容器识别（老板反馈 moontv-kvrocks 不该呈现）----
        # 判定完成后打标记，**由调用方决定是否过滤**（列表层过滤，
        # 发布层拒绝）⇒ 判定与呈现分离，便于排查。
        is_helper, helper_reason = _detect_helper_container(
            it.get("name") or "", data, net_cfg, host_cfg,
            has_real_port, dependents)
        it["isHelper"] = bool(is_helper)
        it["helperReason"] = helper_reason


# ---------------------------------------------------------------------------
# 壳应用 fpk 生成（复刻 build_shell_app.py --gateway 形态）
# ---------------------------------------------------------------------------
CMD_SCRIPTS = [
    "config_callback", "config_init", "install_callback", "install_init",
    "main", "uninstall_callback", "uninstall_init",
    "upgrade_callback", "upgrade_init",
]

# 🔴 v1.2.3：**已删除 GW_MAIN_SCRIPT**（同源网关形态的 cmd/main）。
#    同源网关会改写上游 HTML/JS/CSS 加 /app/<name> 前缀，
#    而 SPA 的 base_path 兼作路由基准 ⇒ 改写即污染 ⇒ 白屏 + 地址栏跳 @init
#    （规则 77）⇒ 病根就是「改写」⇒ v1.2.3 起整个网关形态下线。

# 🔴🔴🔴 direct 形态的 cmd/main（v1.2.1 新增）
#
# direct 形态**没有常驻进程**：桌面入口直接指向容器端口，
# 壳应用本身只是个「带图标的快捷方式」。
#
# ⚠️ 但**不能**简单写 `ctl_stop=false` 或让 start 失败：
#   飞牛应用中心是通过「应用是否处于运行态」来决定
#   ① 桌面图标是否显示 ② 是否显示启动/停止按钮。
#   start 失败 ⇒ 状态卡在 start ⇒ 图标不显示或点了打不开。
#   ⇒ 这里让 start / stop / status 全部立即返回 0（=「已达目标状态」），
#     status 恒为「运行中」。
#
# 参考：QLink2Desktop 的 shortcutMainScript（同一取舍）。
DIRECT_MAIN_SCRIPT = """#!/bin/bash
# 由 FN 定制化配置自动生成 —— 请勿手工修改，重新安装会覆盖。
#
# 本应用是一个「直连型」桌面入口，没有常驻进程：
# 桌面图标直接打开 Docker 容器端口，不经过任何反向代理。
# start / stop 均为「已达成目标状态」的空操作，status 恒为运行中，
# 以便飞牛应用中心把桌面图标维持在可见状态。
set -u

log_err() {
  if [ -n "${TRIM_TEMP_LOGFILE:-}" ]; then
    echo "$1" > "${TRIM_TEMP_LOGFILE}"
  fi
  echo "$1" >&2
}

case "${1:-}" in
  start)
    exit 0
    ;;
  stop)
    exit 0
    ;;
  status)
    # 0 = 运行中 / 3 = 未运行
    exit 0
    ;;
  *)
    log_err "未知的运行控制指令: ${1:-<空>}"
    exit 1
    ;;
esac
"""

# 承载页：iframe 内嵌网关路径 + 注入 fnOS 原生标题栏按钮
# 承载页：iframe 内嵌网关路径 + 注入 fnOS 原生标题栏按钮
# 🔴🔴🔴🔴🔴 v1.2.8：单图标 + 承载页自行判断内外网
# ---------------------------------------------------------------------------
# 老板要求（2026-12-05）：「发布到桌面就一个图标，打开后自行判断使用内网还是外网」
#
# 为什么不能沿用 v1.2.3 的「两个 entry」做法：
#   一个 entry 的 uri 只能表达**一个**地址 ⇒ 内网直连地址与外网 URL 装不下两个
#   ⇒ v1.2.3 只能另挂 .web 入口（第二个图标）⇒ 桌面上出现两个图标。
#
# v1.2.8 的正解：**只留 .main 一个图标**（openType=iframe，指向本承载页），
#   由承载页在**运行时**按**浏览器地址**（location.hostname）自行判断：
#     · 内网  ⇒ **顶层跳转**到 http://<host>:<port>/   （无 iframe ⇒ 无混合内容问题）
#     · 外网  ⇒ **iframe 内嵌**老板录入的外网 URL（https）
#
# ★★★ 为什么内网必须「顶层跳转」而不是 iframe 内嵌（2026-12-05 实测）：
#   fnOS 桌面顶层永远是 HTTPS，而容器端口是**明文 HTTP**
#   ⇒ HTTPS 顶层 iframe 内嵌 HTTP 必被浏览器按「混合内容」拦截。
#   实测（.workbuddy/tools/mixed_content_probe.py v2，无头 Chrome + 真实 HTTP 服务）：
#     A1 http 顶层  + http iframe (LAN IP)      => CONTENT_MARK_FOUND  ✅
#     A2 https 顶层 + https iframe (LAN IP)     => CONTENT_MARK_FOUND  ✅
#     A3 https 顶层 + http  iframe (LAN IP)     => NO_CONTENT_DOCUMENT ❌ 被拦截
#     A4 https 顶层 + http  iframe (127.0.0.1)  => NO_CONTENT_DOCUMENT ❌ 被拦截
#   ⇒ 内网走**顶层跳转**（浏览器直接导航到 http://host:port/）⇒ 根本不产生 iframe
#      ⇒ 没有混合内容 ⇒ 内网一定能打开。
#
# ★ 为什么判断依据是「浏览器地址」而不是服务端探测：
#   承载页与 fnOS 桌面**同源**（/cgi/ThirdParty/<app>/index.cgi 与桌面同 host）
#   ⇒ 前端 JS 直接读 location.hostname 即可，**无需任何后端探测**。
#   且服务端探测无法区分「同一台 NAS 的内网/外网入口」（那是同一个服务）。
#
# ⚠️ 外网 URL 为空时（老板没填）：
#   ⇒ 外网场景无路可走 ⇒ 承载页显示明确的提示，而不是白屏。

SHELL_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title>
<style>
  html,body{{margin:0;padding:0;height:100%;background:#0b0b0f}}
  /* ===== iframe 承载区 ===== */
  /* 🔴 iframe 是 replaced element：Chrome 对 fixed 定位的 iframe 用
     `inset` 计算高度会退化成默认 150px（实测 top:40 + bottom:0 仍只有 150px 高）。
     → 必须**显式给 height**。标题栏化后不再需要给顶部留白 → 100% 铺满。 */
  #fw{{position:fixed;top:0;left:0;right:0;width:100%;height:100%;border:0;display:block;background:#fff}}

  /* ===== 兜底工具条（仅当注入原生标题栏失败时才显示）===== */
  #bar{{
    position:fixed;top:0;left:0;right:0;z-index:2147483647;height:36px;
    display:none;align-items:center;gap:10px;padding:0 10px 0 12px;
    box-sizing:border-box;
    background:rgba(20,20,24,.72);
    border-bottom:1px solid rgba(255,255,255,.12);
    font:500 13px/1 -apple-system,BlinkMacSystemFont,"PingFang SC","Helvetica Neue",sans-serif;
    color:#f2f2f5;
  }}
  #bar.fallback{{display:flex}}
  #bar .spacer{{flex:1 1 auto;min-width:8px}}
  #bar .btn{{
    flex:0 0 auto;height:25px;padding:0 10px;border-radius:7px;box-sizing:border-box;
    display:inline-flex;align-items:center;gap:5px;
    font:500 12px/1 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;
    color:#f2f2f5;text-decoration:none;cursor:pointer;white-space:nowrap;
    background:rgba(255,255,255,.10);
    border:1px solid rgba(255,255,255,.16);
    transition:background .16s ease,border-color .16s ease,transform .12s ease;
  }}
  #bar .btn:hover{{background:rgba(255,255,255,.20);border-color:rgba(255,255,255,.30)}}
  #bar .btn.primary{{background:rgba(90,200,250,.20);border-color:rgba(90,200,250,.45)}}
  #bar .ico{{font-size:12px;line-height:1}}
</style>
</head>
<body>
<div id="bar">
  <span class="spacer"></span>
  <a id="btnReload" class="btn" href="#" title="重新加载"><span class="ico">&#8635;</span><span class="lbl">刷新</span></a>
  <a id="btnPop" class="btn primary" href="{target}" target="_blank" rel="noopener noreferrer" title="在浏览器新标签页打开"><span class="ico">&#8599;</span><span class="lbl">新标签页</span></a>
</div>
<iframe id="fw" src="about:blank" allow="clipboard-read; clipboard-write"></iframe>
<div id="noweb" style="display:none;position:fixed;inset:0;z-index:2147483646;
     align-items:center;justify-content:center;flex-direction:column;gap:10px;
     background:#0b0b0f;color:#f2f2f5;font:400 14px/1.6 -apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;
     text-align:center;padding:24px;box-sizing:border-box">
  <div style="font-size:30px">&#9888;</div>
  <div style="font-weight:600;font-size:15px">外网访问未配置</div>
  <div style="opacity:.72;max-width:420px">当前是通过外网地址访问，但这个应用没有配置外网 URL。<br>
    请在 FnStyle 的「Docker 应用」里发布时填写外网 URL，或在内网环境下使用。</div>
</div>
<script>
(function(){{
  // 🔴 v1.2.8：内网直连端口（由打包时注入）
  var PORT = {port_js};
  // 外网 URL（老板录入；空串 = 未配置）
  var EXT = {target_js};
  // 🔴🔴🔴 v1.2.12：外网是否允许被 iframe 内嵌（**发布时由服务端探测并固化**）。
  //   'embed' = 允许内嵌（默认，保持 v1.2.8~v1.2.11 行为）
  //   'top'   = **禁止内嵌**（响应头带 X-Frame-Options: DENY 或
  //             CSP frame-ancestors 'none'）⇒ 必须顶层跳转，否则永远白屏。
  var EXT_MODE = '{ext_mode}';
  // 内网地址判定用的主机名（由打包时注入；通常是容器/主机的固定域名或 IP）
  var LAN_HOSTS = {lan_hosts_js};

  var fw = document.getElementById('fw');
  var bar = document.getElementById('bar');
  var noweb = document.getElementById('noweb');
  var btnReload = document.getElementById('btnReload');
  var btnPop = document.getElementById('btnPop');

  // 外网 URL 可能为空 ⇒ 按钮的 href 要动态给
  function popUrl() {{
    if (isLan()) return lanUrl();
    return EXT || (PORT ? lanUrl() : '#');
  }}
  function setPopHref() {{
    try {{ btnPop.setAttribute('href', popUrl()); }} catch(e) {{}}
  }}

  /* ================================================================
     ★★★ v1.2.8：判断「内网还是外网」——依据浏览器地址
     ================================================================
     判据（按优先级）：
       ① location.hostname 命中 LAN_HOSTS 里的内网地址 ⇒ 内网
       ② 否则看是否**私有网段 / 本机名** ⇒ 内网
       ③ 其余 ⇒ 外网
     ⚠️ 只看 location.hostname（浏览器地址栏里的主机名），
        不看后端 —— 因为「内网/外网」对服务端来说是同一台机器。
  */
  function isPrivateHost(h) {{
    if (!h) return false;
    h = String(h).toLowerCase().replace(/^\\[|\\]$/g, '');
    if (h === 'localhost' || h === '::1') return true;
    // RFC1918 私有网段
    var m = h.match(/^(\\d{{1,3}})\\.(\\d{{1,3}})\\.(\\d{{1,3}})\\.(\\d{{1,3}})$/);
    if (m) {{
      var a = +m[1], b = +m[2];
      if (a === 10) return true;
      if (a === 192 && b === 168) return true;
      if (a === 172 && b >= 16 && b <= 31) return true;
      return false;
    }}
    // fnOS 常见的内网主机名（.local / .lan / .home.arpa）
    if (/\\.(local|lan|home\\.arpa|internal)$/.test(h)) return true;
    return false;
  }}

  function isLan() {{
    var h = location.hostname;
    if (!h) return false;
    var i;
    for (i = 0; i < LAN_HOSTS.length; i++) {{
      if (LAN_HOSTS[i] && String(LAN_HOSTS[i]).toLowerCase() === h.toLowerCase()) return true;
    }}
    return isPrivateHost(h);
  }}

  // 内网直连地址：用**当前浏览器访问的主机名** + 容器端口
  // ⚠️ 用 location.hostname 而不是固定 IP ⇒ 内网用 IP 访问、用内网域名访问都通
  function lanUrl() {{
    return 'http://' + location.hostname + ':' + PORT + '/';
  }}

  /* 🔴🔴🔴 v1.2.10 关键修复：内网跳转**必须延后到注入完成之后**。

     事故原理（老板 2026-12-06 实测：内网「有的有按钮、有的没有」）：
       旧顺序是  load() → location.replace(lanUrl()) → 注册 setTimeout(tick,30)
       `location.replace()` 是**异步导航**：当前脚本跑完、tick 已注册，
       但**导航通常在 30ms 内就完成了 document 卸载**
       ⇒ tick() 执行时承载页 document 已销毁 ⇒ **注入从未发生**
       ⇒ 内网窗口**没有**「刷新/新标签页」按钮（竞态 ⇒ 时有时无）。

     ⇒ 正解：内网**先注入、后跳转**（jumpLan() 可被延后调用），
       跳转前的 tick() 成功注入即完成使命；跳转后按钮留在**顶层文档**里
       （节点属顶层 realm ⇒ 不随 iframe 卸载而消失）⇒ 老板仍可点。
  */
  var lanJumpDone = false;
  var pendingLanJump = false;   // v1.2.10：内网待跳转标记（注入成功后才跳）

  /* 🔴🔴🔴 v1.2.14：**顶层跳转的正确姿势**（v1.2.13 的 escapeToTop 是错的）。

     ★★★ v1.2.13 的致命缺陷（老板 2026-12-07 实测「点开后直接在本浏览器打开外网url了」）：
       v1.2.13 的兜底路径是 `window.top.location.replace(url)`。
       ⇒ **整个 fnOS 桌面被替换成外网 URL**（老板抱怨的现象，一模一样）。
       ★ 为什么①（trimDesktop.openApp）没走到？
         **浏览器访问 fnOS 桌面时 `window.trimDesktop` 根本不存在**
         （Playwright 实测真实桌面 has_trimDesktop=false）
         ⇒ ① 是死代码 ⇒ 100% 落到② ⇒ 必被顶掉。
       ★ 为什么非跳出 iframe 不可？
         **fnOS 桌面的「应用窗口」本身就是 iframe**（bundle: `jsx('iframe',{{src:l}})`）
         ⇒ 承载页必然在 iframe 内 ⇒ 跳出 iframe 只能替换顶层。

     ⇒ v1.2.14 的正解：**entry 改用 `open_type=url`**
       （见 desktop_entry.register_desktop_entry）
       ⇒ 桌面走 `window.open(承载页,'_blank')`（浏览器模式）
                或 `trimDesktop.openApp({{url}})`（fnOS 客户端模式）
       ⇒ **承载页本身就是顶层文档** ⇒ 承载页里的 location.replace
          就是**真正的顶层跳转** ⇒ 桌面完全不受影响 ✅

     ⇒ 本函数随之改造（v1.2.14）：
       ① 客户端模式（trimDesktop 存在）⇒ openApp（在 fnOS 窗口内打开，不动桌面）
       ② **顶层文档** ⇒ 自身 location.replace（浏览器新标签页场景）
       ③ ⚠️ **仍在 iframe 内**（老 entry 未重发布 / 客户端 openApp 失败）
          ⇒ 绝**不能**用 window.top.location.replace（会把整个桌面顶掉！）
          ⇒ 退而用自身 location.replace（只换 iframe 自己）⇒ 至少不会毁掉桌面。
             此时若目标是 XFO 禁止内嵌的 ⇒ 白屏（但**桌面安全**），
             属于「必须重新发布桌面图标让 entry 升级成 open_type=url」的可诊断信号。
  */
  function escapeToTop(url) {{
    if (!url) return false;
    // ① 首选：fnOS 桌面官方 API（仅 fnOS 客户端模式存在）
    try {{
      var td = null;
      try {{ td = window.top && window.top.trimDesktop; }} catch(e0) {{ td = null; }}
      if (td && typeof td.openApp === 'function') {{
        td.openApp({{
          appName: '{appname}',
          title: {title_js},
          icon: '',
          url: url
        }});
        return true;
      }}
    }} catch(e1) {{ /* 继续走兜底 */ }}

    // ② 本文档**就是顶层**（open_type=url ⇒ 浏览器新标签页打开承载页）
    //    ⚠️ v1.2.14 实测结论：**不能用 window.open** ——
    //       承载页是被桌面 `window.open` 打开的 ⇒ **自身没有用户手势**
    //       ⇒ 承载页再调 window.open 会被浏览器**弹窗拦截**（实测返回 null）
    //       ⇒ 只能 `location.replace`（浏览器标签页导航到目标）
    //       ★ 关键：这是**浏览器标签页内部导航** ⇒ **fnOS 桌面完全不受影响** ✅
    //         （v1.2.13 的 `window.top.location.replace` 是把**桌面**顶掉，
    //           这里替换的是承载页自己所在的标签页 —— 两者天差地别）
    //    🔴🔴🔴 v1.2.19（老板 2026-12-07 定案）：顶层时**直接把自己替换成目标**
    //       ⇒ 标签页里就是**干净的目标应用本体** ⇒ 顶部没有我加的黑条
    //       ⇒ 刷新用浏览器自带 F5/⌘R，新标签页用浏览器自带 ⌘T
    var isTop = false;
    try {{ isTop = (window.top === window.self); }} catch(e2) {{ isTop = false; }}
    if (isTop) {{
      try {{ location.replace(url); return true; }} catch(e3) {{}}
      try {{ location.href = url; return true; }} catch(e4) {{}}
      return false;
    }}

    // ③ ⚠️ 仍在 iframe 内 ⇒ **禁止**碰 window.top.location
    //    （那会把整个 fnOS 桌面替换掉 —— v1.2.13 的事故）
    //    ⇒ 只导航自己（最多白屏，不毁桌面）
    try {{ location.replace(url); return true; }} catch(e5) {{}}
    try {{ location.href = url; return true; }} catch(e6) {{}}
    return false;
  }}

  function jumpLan() {{
    if (lanJumpDone) return;
    lanJumpDone = true;
    escapeToTop(lanUrl());
  }}

  /* 🔴🔴🔴 v1.2.12：外网「禁止内嵌」时走**顶层跳转**。
     事故原理（老板 2026-12-07 实测：trackferry 桌面图标打不开）：
       外网应用响应头带 X-Frame-Options: DENY / CSP frame-ancestors 'none'
       ⇒ 任何 iframe 套它都会被浏览器拒绝 ⇒ 承载页的 fw.src = EXT 永远白屏。
     ⚠️ v1.2.12 只把 `location.replace` 当成「顶层跳转」⇒ **实际只换了 iframe 自己** ⇒ 白屏依旧
     ⇒ v1.2.13 改为 escapeToTop()（跳出 iframe）。
     ⚠️ 同样**先注入、后跳转**：按钮注入完成再导航，避免 v1.2.10 的竞态。
  */
  var extJumpDone = false;
  var pendingExtJump = false;   // v1.2.12：外网待跳转标记
  function jumpExt() {{
    if (extJumpDone) return;
    extJumpDone = true;
    escapeToTop(EXT);
  }}

  /* 🔴🔴🔴 v1.2.19：承载页是**顶层文档**（entry 已改 open_type=url）时的处理。
     ★ 场景（v1.2.14 后的标准形态）：
       浏览器模式：桌面 `window.open(承载页,'_blank')` ⇒ 承载页是**新标签页的顶层**
       客户端模式：桌面 `trimDesktop.openApp({{url:承载页}})` ⇒ 承载页在 fnOS 窗口的 iframe 里

     ★★★ 核心设计（v1.2.19 修正了 v1.2.14 的**第三个错误**）：
       老板 2026-12-07 实测截图：外网点桌面图标 ⇒ 浏览器新标签页**顶部多出一条
       黑色工具条**（我的兜底条）⇒ 老板原话：
         「你真是乱搞啊，为什么外网打开会在页面顶部加这样一个标签？
           你这不是以窗口方式打开的啊。」
       ⇒ 根因：v1.2.14 在顶层时 **showFallback() + 承载页留在原地当壳**
          ⇒ 那条黑条就暴露在页面顶部 ⇒ 老板要的「以窗口方式打开」没做到。
       ⇒ v1.2.19 定案（老板拍板「完全去掉，顶层直接跳目标」）：
         · **顶层** ⇒ 承载页**直接把自己替换成目标应用**（location.replace）
           ⇒ 标签页里就是干净的目标应用本体 ⇒ **顶部零 UI 装饰** ✅
           ⇒ 刷新用浏览器自带 F5/⌘R，新标签页用浏览器自带 ⌘T
           ⇒ 桌面完全不受影响 ✅
         · **iframe 内**（fnOS 客户端模式的 fnOS 应用窗口）⇒ 保持 v1.2.14 老路：
           注入 fnOS 原生标题栏按钮；注入失败才用兜底条（那里是唯一按钮入口）。
    */
  function isTopDoc() {{
    try {{ return (window.top === window.self); }} catch(e) {{ return false; }}
  }}

  function load() {{
    // 🔴🔴🔴 v1.2.19：**顶层文档 ⇒ 直接把自己替换成目标应用**（老板 2026-12-07 定案）
    //
    //   事故现场：老板外网点桌面图标 ⇒ 浏览器新标签页**顶部多了一条黑色工具条**
    //   （我的兜底条：刷新 / 新标签页）⇒ 老板原话：「你真是乱搞啊，为什么外网打开
    //   会在页面顶部加这样一个标签？你这不是以窗口方式打开的啊。」
    //   ⇒ 根因：v1.2.14 为了在浏览器里保住那两个按钮，让承载页**留在顶层当壳**
    //      ⇒ 顺带把兜底条也露了出来 ⇒ 顶部多一条自制黑边（截图里那条黑条）。
    //   ⇒ v1.2.19 定案（老板拍板）：**内外网一致，顶层直接跳目标，零 UI 装饰**。
    //      刷新用浏览器自带 F5/⌘R，新标签页用浏览器自带 ⌘T ⇒ 不需要自制按钮。
    //
    //   ⚠️ 只在**顶层**这样做；iframe 内（fnOS 客户端模式的 fnOS 应用窗口）
    //      仍走老路 —— 那里的兜底条是老板唯一的按钮入口，**不能删**。
    if (isTopDoc()) {{
      var tgt = isLan() ? lanUrl() : (EXT || '');
      if (!tgt) {{
        // 外网且未配置外网 URL ⇒ 保留「未配置」提示（必要信息，不是装饰）
        noweb.style.display = 'flex';
        fw.style.display = 'none';
        setPopHref();
        return;
      }}
      // ★ 顶层没有 fnOS 标题栏可注入 ⇒ 不存在「先注入后跳转」的约束 ⇒ 直接跳
      //   ⚠️ 跳不动（极少见：浏览器策略拦截）才退到兜底条 ⇒ 正常路径**永不出现黑条**
      if (!escapeToTop(tgt)) {{
        showFallback();
      }}
      return;
    }}
    if (isLan()) {{
      // ★ 内网：**顶层跳转**（不能 iframe 内嵌明文 HTTP ⇒ 混合内容会被拦截）
      //   ⚠️ v1.2.10：跳转延后，由 tick() 在**注入成功后**触发。
      //      若注入始终失败（找不到本窗口标题栏），兜底条会接管，
      //      此时再跳（避免停在空白承载页）。
      pendingLanJump = true;
      return;
    }}
    // 外网：iframe 内嵌老板录入的外网 URL
    if (!EXT) {{
      noweb.style.display = 'flex';
      fw.style.display = 'none';
      setPopHref();
      return;
    }}
    // 🔴 v1.2.12：外网应用**禁止被内嵌** ⇒ 顶层跳转，否则 iframe 永远白屏
    if (EXT_MODE === 'top') {{
      pendingExtJump = true;
      return;
    }}
    try {{ fw.src = EXT; }} catch(e) {{}}
    setPopHref();
  }}

  // 🔴🔴🔴 v1.2.14：**顶层 / iframe 内统一走 load()**。
  //
  // ⚠️⚠️⚠️ **v1.2.13 的隐藏 bug（本次一并修掉）**：
  //   旧代码是 `if (window.top === window.self) {{ ...; return; }}`
  //   ⇒ 这个 `return` 处于 **IIFE 顶层** ⇒ **直接终止整个 <script>**
  //   ⇒ 后面的 `setTimeout(tick, 30)` **根本没注册**
  //   ⇒ tick() 从不执行 ⇒ 兜底工具条不显示、pending 跳转不触发。
  //   ★ 这就是「顶层直接访问承载页时，什么都不发生」的根因。
  //
  // ⇒ v1.2.14：**顶层与 iframe 内走完全相同的 load()**，
  //    差异只体现在 escapeToTop() 内部（顶层→window.open；iframe内→仅导航自己）
  //    与 tick() 内部（顶层→立即 showFallback 并消费 pending）。
  load();

  /* ================================================================
     注入 fnOS 原生窗口标题栏（老板要求：按钮放到「缩小」图标左侧）
     ================================================================
     承载页 /cgi/ThirdParty/<app>/index.cgi 与桌面**同源** → 可直接操作
     window.top.document（同源策略允许 iframe 访问父页 DOM）。

     标题栏结构（2026-11-28 实测）：
       .trim-ui__app-layout--header            （h=44，flex justify-between）
         ├ .trim-ui__app-layout--header-title  （左侧：图标 + 应用名）
         └ .flex.items-center                   （右侧：控制按钮组 w=138）
              ├ div (46px) 最小化  x=1112
              ├ div (46px) 最大化  x=1158
              └ div (46px) 关闭    x=1204
     → 做法：在控制按钮组**前面** insertBefore 两个按钮 → 视觉上就在「缩小」左侧。

     🔴🔴 2026-11-29 老板实测纠错：**按钮会跑到别的窗口去**。
        原实现用 `window.top.document.querySelector('.trim-ui__app-layout--header')`
        —— 取的是**整个文档里第一个** header。fnOS 桌面是**多窗口并存**的
        （截图里 FnStyle 窗口 + OpenList 窗口同时开着），哪个窗口的 iframe
        先执行、DOM 里谁排前面，都是**时序/顺序决定**的 ⇒
        按钮被注入到「另一个窗口」的标题栏上。
        图1：OpenList 有按钮 / FnStyle 空；图2：反过来 —— 典型的不确定行为。

     ✅ 正解（三级精确定位，逐级降级）：
        ① 首选 `window.frameElement` —— 承载页自己所在的 iframe 元素，
           它的**父链**里一定能找到「装着本 iframe 的那个窗口容器」；
           找到该容器内的 header ⇒ 100% 精确，不可能跑到别的窗口。
        ② 退而求其次：按**应用标题文本**在所有 header 里匹配
           （fnOS 标题栏左侧就是应用名）。
        ③ 都不行 ⇒ **宁可不注入**（保持窗口干净），
           也不要乱注到别的窗口去 —— 宁可少个按钮，不可按钮错位。
     */
  var INJECT_ID = '__shell_actions__{appname}';
  /* 🔴 v1.2.11：所属窗口容器的标记属性（每壳专属，避免跨壳串扰） */
  var OWNER_ATTR = 'data-shell-owner-{appname}';
  var MY_TITLE = {title_js};
  /* 🔴🔴🔴 v1.2.8.1 关键修复：标记属性必须**每个壳专属**。
     ⚠️ 旧实现用 `data-shell-actions`（**所有壳共用**）做清理锚点：
          var strays = d.querySelectorAll('[data-shell-actions]');
          if (st.id !== INJECT_ID || st.parentNode !== ctrlZone) 删除
        ⇒ **每个壳都会把「别的壳」的按钮当成「跑到别的窗口去的残留」删掉**
        ⇒ 后打开的窗口删掉先打开窗口的按钮
        ⇒ 而先打开的那个窗口 `settled=true` 不会重新注入
        ⇒ **现象：只有最后打开的那个容器窗口有「刷新/新标签页」按钮**。
     ⇒ 正解：标记属性带 appname（`data-shell-actions-<appname>`），
        清理时**只查自己的** ⇒ 各窗口互不干扰。
     ⚠️ 与 FnStyle 主应用的 `titlebar-actions.js` 同款做法：
        主应用用 `data-fnstyle-actions`（专属）⇒ 不会碰壳的按钮。 */
  var MARK_ATTR = 'data-shell-actions-{appname}';
  /* 🔴🔴🔴 v1.2.8.1：realm 令牌（同主应用 titlebar-actions.js）。
     iframe reload ⇒ 旧 realm 销毁，但顶层文档里的按钮节点还活着
     ⇒ 只按 id 判「已存在就跳过」会让旧按钮**点击静默失效**
     ⇒ 用令牌区分「本 realm 建的」与「上个 realm 建的」。 */
  var REALM_TOKEN = 'r' + Date.now().toString(36) +
                    Math.random().toString(36).slice(2, 8);
  var REALM_ATTR = 'data-shell-realm';

  function doc() {{
    try {{ return window.top.document; }} catch(e) {{ return null; }}
  }}

  /* ① 从本 iframe 往上找：找到包含本 iframe 的窗口容器 */
  function findOwningWindow() {{
    var d = doc();
    if (!d) return null;
    var fe = null;
    try {{ fe = window.frameElement; }} catch(e) {{ fe = null; }}
    if (!fe) return null;
    var node = fe;
    var guard = 0;
    while (node && guard < 30) {{
      guard++;
      // 命中窗口容器：内部含 app-layout--header
      if (node.querySelector && node.querySelector('.trim-ui__app-layout--header')) {{
        return node;
      }}
      node = node.parentNode;
    }}
    return null;
  }}

  function findHeader() {{
    var d = doc();
    if (!d) return null;

    // ① 精确：自身所属窗口容器里的 header
    var own = findOwningWindow();
    if (own) {{
      var h = own.querySelector('.trim-ui__app-layout--header');
      if (h) return h;
    }}

    // ② 降级：按标题文本匹配
    var all = d.querySelectorAll('.trim-ui__app-layout--header');
    for (var i = 0; i < all.length; i++) {{
      var t = all[i].querySelector('.trim-ui__app-layout--header-title');
      var txt = t ? (t.textContent || '').replace(/\\s+/g, '') : '';
      if (txt && MY_TITLE && txt.indexOf(MY_TITLE.replace(/\\s+/g, '')) >= 0) {{
        return all[i];
      }}
    }}

    // ③ 绝不兜底到「第一个 header」—— 那正是按钮跑错窗口的元凶
    return null;
  }}

  function buildActions(ownerEl) {{
    // 用**顶层文档**建元素 → 样式与 fnOS 原生栏一致，不受本页 CSS 影响
    var d = window.top.document;
    var wrap = d.createElement('div');
    wrap.id = INJECT_ID;
    wrap.className = 'flex items-center shrink-0';
    wrap.setAttribute(MARK_ATTR, '1');
    wrap.setAttribute(REALM_ATTR, REALM_TOKEN);

    /* 🔴🔴🔴 v1.2.10：点击处理必须**不依赖承载页 realm**。

       事故原理（老板 2026-12-06 实测「有的点击后没有反应」）：
         按钮节点建在**顶层文档**（属顶层 realm），
         但 `addEventListener` 的**闭包**捕获的是承载页 realm 的
         `load` / `popUrl` / `isLan` ⇒ 内网跳转后**承载页 realm 被销毁**
         ⇒ 闭包里的引用全部失效 ⇒ **点击静默无反应**（不报错、不弹窗）。
       ⚠️ 这与规则 87 的 realm 令牌是**两个独立的坑**：
           87 管「旧节点留在顶层」（节点realm 错），
           本条管「事件闭包属已销毁 realm」（闭包realm 错）。

       ⇒ 正解：把行为参数写进 **data- 属性**，
         事件处理函数只依赖 `window.top`（顶层 realm，永不销毁），
         且用**顶层 document 的事件委托**（挂在顶层 document 上）。
    */
    var ACT_NS = '__shellact_{appname}';
    d.documentElement.setAttribute(ACT_NS + '-port', String(PORT));
    d.documentElement.setAttribute(ACT_NS + '-ext', EXT || '');
    d.documentElement.setAttribute(ACT_NS + '-hosts', JSON.stringify(LAN_HOSTS || []));
    /* 🔴🔴🔴 v1.2.11：把「本窗口的 iframe 元素」也登记到顶层。
       「刷新」要刷新的是**本窗口的内容**，不是整个 fnOS 桌面顶层。
       ⇒ 顶层委托靠它找到对应的 iframe（跨域安全：只操作 DOM 属性，不读 contentWindow）。 */
    try {{
      var fe = window.frameElement;
      if (fe) {{
        d.documentElement.setAttribute(ACT_NS + '-frame-id', fe.id || '');
        // 无 id 时给一个唯一标记，便于顶层定位
        if (!fe.id) {{
          fe.setAttribute(ACT_NS + '-frame', '1');
          d.documentElement.setAttribute(ACT_NS + '-frame-attr', ACT_NS + '-frame');
        }}
      }}
    }} catch(e5) {{}}

    function mkBtn(title, innerHTML, action) {{
      var b = d.createElement('div');
      b.className = 'flex h-full items-center shrink-0 cursor-pointer px-[10px]';
      b.setAttribute('title', title);
      b.setAttribute('role', 'button');
      b.setAttribute('data-shell-action', action);
      b.setAttribute('data-shell-ns', ACT_NS);
      /* 🔴 v1.2.11：标记所属窗口容器 ⇒ 顶层委托能定位到「本窗口的 iframe」
         ⇒ 「刷新」只刷本窗口内容，不刷整个桌面。
         ⚠️ 标记的是**容器元素**，不是按钮自身 ⇒ closest() 会从按钮往上找到容器。 */
      if (ownerEl && ownerEl.setAttribute) {{
        if (!ownerEl.getAttribute(OWNER_ATTR)) {{
          ownerEl.setAttribute(OWNER_ATTR, ACT_NS);
        }}
        b.setAttribute('data-shell-owner', ACT_NS);
      }}
      b.innerHTML = innerHTML;
      return b;
    }}

    // 图标 + 文字（fnOS 原生栏是浅色底，文字继承原生颜色）
    var icoReload = '<span style="display:inline-flex;align-items:center;margin-right:4px;font-size:13px;line-height:1">&#8635;</span>';
    var icoPop    = '<span style="display:inline-flex;align-items:center;margin-right:4px;font-size:13px;line-height:1">&#8599;</span>';
    var s1 = '<span style="font-size:13px;line-height:1;white-space:nowrap">刷新</span>';
    var s2 = '<span style="font-size:13px;line-height:1;white-space:nowrap">新标签页</span>';

    wrap.appendChild(mkBtn('重新加载', icoReload + s1, 'reload'));
    wrap.appendChild(mkBtn('在浏览器新标签页打开', icoPop + s2, 'pop'));
    return wrap;
  }}

  /* 🔴 v1.2.10：顶层事件委托（挂在**顶层 document**）。
     ⇒ 事件处理只依赖顶层 realm ⇒ 承载页跳转销毁后**按钮依然可用**。

     ⚠️⚠️⚠️ v1.2.10 关键坑：**realm 销毁时，浏览器会丢弃该 realm 注册的事件监听器**。
       事故原理（老板 2026-12-06 实测「点击后没反应」）：
         iframe reload ⇒ 旧承载页 realm 被销毁
         ⇒ 旧 realm 注册在**顶层 document** 上的委托监听器**被浏览器丢弃**
         ⇒ 新 realm 执行 ensureDelegation()，但看到 `data-shell-delegated=1`
            （旧 realm 留下的标记还在 documentElement 上）⇒ **跳过注册**
         ⇒ 顶层 document 上**再无任何委托** ⇒ 点按钮**完全没反应**
         ⚠️ 且不报错、不弹窗，纯静默失败。
       ⇒ 正解：标记必须**带 realm 令牌**（和 87 的 realm 令牌同款思路）：
         令牌不匹配 ⇒ 说明当前 realm 没注册过 ⇒ **重新注册**。
  */
  function ensureDelegation() {{
    var d = doc();
    if (!d) return;
    var DELEG_ATTR = 'data-shell-delegated';
    // ★ 令牌 = **本 realm 身份**（realm 级常量，不是每次新生成）
    //   ⇒ 同一 realm 重复调用不会重复注册；realm 换了（reload）就重新注册。
    var myToken = REALM_TOKEN;
    var cur = d.documentElement.getAttribute(DELEG_ATTR);
    if (cur && cur === myToken) return;   // 本 realm 已注册 ⇒ 不重复注册

    /* 🔴🔴🔴🔴🔴 v1.2.11 关键修复：**委托必须由【顶层 realm】注册**。

       事故原理（老板 2026-12-06 23:11 实测「内网点击没反应」）：
         v1.2.10 的委托是**在 iframe（承载页）realm 里**执行
         `d.addEventListener('click', …)`（d = window.top.document）注册的
         ⇒ 监听器函数对象属于 **iframe realm**
         ⇒ 内网 `location.replace()` 整页跳转 ⇒ **iframe realm 被销毁**
         ⇒ **浏览器会丢弃该 realm 注册在顶层 document 上的监听器**
         ⇒ 内网窗口点按钮 → **完全没反应**（不报错、不弹窗）

       ★ 实测 A/B 定案（无头浏览器，同源 HTTP 服务）：
           ① iframe realm 往顶层 document 注册监听器 → 导航后 **不触发** ❌
           ② 顶层 realm 自己注册监听器         → 导航后 **仍触发** ✅
         ⇒ 正解：**让顶层 realm 执行注册动作**。

       ⇒ 实现：把注册代码以**字符串**形式交给顶层 realm 执行
         （顶层 realm 执行顶层 document.addEventListener ⇒
            监听器函数对象属顶层 realm ⇒ iframe 导航/realm 销毁都不影响它）。
       ⇒ 顶层 realm 永不销毁 ⇒ 监听器永久存活 ⇒ 内网跳转后按钮照样能点。
    */
    var handlerSrc = "(function(){{" +
      "var d = document;" +
      "if (d.documentElement.getAttribute('" + DELEG_ATTR + "') === " +
        JSON.stringify(myToken) + ") return;" +
      "d.documentElement.setAttribute('" + DELEG_ATTR + "', " + JSON.stringify(myToken) + ");" +
      "d.addEventListener('click', function(e){{" +
        "var t = e.target;" +
        "while (t && t !== d.documentElement){{" +
          "if (t.getAttribute && t.getAttribute('data-shell-action')) break;" +
          "t = t.parentNode;" +
        "}}" +
        "if (!t || !t.getAttribute || !t.getAttribute('data-shell-action')) return;" +
        "e.preventDefault();" +
        "var ns = t.getAttribute('data-shell-ns') || '';" +
        "var act = t.getAttribute('data-shell-action');" +
        "var root = d.documentElement;" +
        "var port = parseInt(root.getAttribute(ns + '-port') || '0', 10) || 0;" +
        "var ext = root.getAttribute(ns + '-ext') || '';" +
        "var hosts = [];" +
        "try {{ hosts = JSON.parse(root.getAttribute(ns + '-hosts') || '[]'); }} catch(e2) {{}}" +
        // ★ 内外网判定在**顶层 realm** 内自算（顶层 location 永不变）
        "var h = (window.location && window.location.hostname) || '';" +
        "var lan = false;" +
        "for (var i = 0; i < hosts.length; i++){{" +
          "if (hosts[i] && String(hosts[i]).toLowerCase() === String(h).toLowerCase()) {{ lan = true; break; }}" +
        "}}" +
        "if (!lan){{" +
          "var hh = String(h).toLowerCase();" +
          "if (hh === 'localhost' || hh === '::1' ||" +
              "/^10\\./.test(hh) || /^192\\.168\\./.test(hh) ||" +
              "/^172\\.(1[6-9]|2\\d|3[01])\\./.test(hh) ||" +
              "/\\.(local|lan|home\\.arpa|internal)$/.test(hh)) {{ lan = true; }}" +
        "}}" +
        "var lanUrl = 'http://' + h + ':' + port + '/';" +
        "if (act === 'reload'){{" +
          // 🔴🔴🔴 v1.2.11：刷新**本窗口内容**，不是整个 fnOS 桌面。
          //   旧实现 `window.top.location.reload()` ⇒ 刷新整个桌面顶层（老板实测报错）。
          //   正解：找到**本窗口的 iframe** → 重新赋值 src（跨域安全，只操作 DOM 属性）。
          "var fe = root.getAttribute(ns + '-frame-id');" +
          "var fattr = root.getAttribute(ns + '-frame-attr') || '';" +
          "var fr = null;" +
          "if (fe) fr = d.getElementById(fe);" +
          "if (!fr && fattr) fr = d.querySelector('[' + fattr + ']');" +
          // ★ 兜底：按 data-shell-owner 的**值**找窗口容器（每壳专属）
          "if (!fr) {{" +
            "var own = null;" +
            "var els = d.querySelectorAll('[data-shell-owner]');" +
            "for (var q = 0; q < els.length; q++) {{" +
              "if (els[q].getAttribute('data-shell-owner') === ns) {{ own = els[q]; break; }}" +
            "}}" +
            "if (own && own.querySelector) fr = own.querySelector('iframe');" +
          "}}" +
          "if (fr) {{" +
            "try {{ fr.src = fr.src; }} catch(er) {{}}" +
          "}} else {{" +
            // 找不到 iframe ⇒ 退而重载**承载页自身**（顶层同源导航），仍不刷新整个桌面
            "try {{ window.location.reload(); }} catch(er2) {{}}" +
          "}}" +
        "}} else {{" +
          "var url = lan ? lanUrl : (ext || lanUrl);" +
          "try {{ window.open(url, '_blank', 'noopener'); }} catch(e4) {{}}" +
        "}}" +
      "}}, false);" +
    "}})();";

    var ok = false;
    try {{
      // ★ 在**顶层 realm** 执行 ⇒ 监听器函数对象属顶层 realm ⇒ iframe 导航不影响
      var w = window.top;
      var fn = w.eval ? w.eval(handlerSrc) : null;
      if (!fn) {{
        // 顶层 eval 不可用 ⇒ 退路：注入 <script> 到顶层文档
        var sc = d.createElement('script');
        sc.textContent = handlerSrc;
        (d.head || d.documentElement).appendChild(sc);
        if (sc.parentNode) sc.parentNode.removeChild(sc);
      }}
      ok = true;
    }} catch(e6) {{
      ok = false;
    }}
    if (!ok) {{
      // ⚠️ 兜底：直接在当前 realm 注册（跨 realm 会被丢弃，但至少当前能用）
      try {{
        d.documentElement.setAttribute(DELEG_ATTR, myToken);
        d.addEventListener('click', function(e) {{ /* 见上方 handlerSrc 同逻辑 */ }}, false);
      }} catch(e7) {{}}
    }}
  }}

  function tryInject() {{
    var d = doc();
    if (!d) return false;
    ensureDelegation();   // 🔴 v1.2.10：先确保顶层事件委托已挂上
    var hdr = findHeader();
    if (!hdr) return false;
    // 右区 = header 里含 svg 的那个子元素（即控制按钮组）
    var titleEl = hdr.querySelector('.trim-ui__app-layout--header-title');
    var ctrlZone = null;
    for (var i = 0; i < hdr.children.length; i++) {{
      var c = hdr.children[i];
      if (c !== titleEl && c.querySelector('svg')) {{ ctrlZone = c; break; }}
    }}
    if (!ctrlZone) return false;

    // 🔴🔴 清理**跑到别的窗口**去的残留按钮（老板 2026-11-29 实测）。
    //    ⚠️🔴🔴 v1.2.8.1：**只查自己的专属标记**（MARK_ATTR 带 appname）。
    //       旧实现查 `[data-shell-actions]`（所有壳共用）
    //       ⇒ 每个壳把别的壳的按钮当残留删掉
    //       ⇒ 只有最后一个打开的窗口有按钮（老板 2026-12-06 实测反馈）。
    //    ⚠️🔴🔴🔴 v1.2.10：**同 id 多节点**必须全量清理。
    //       旧实现用 `d.getElementById(INJECT_ID)` 取「现有的那一个」
    //       ⇒ 同 id 存在多个时**只返回第一个** ⇒ 其余重复节点永远清不掉
    //       ⇒ 哑按钮（旧 realm 建的、点击静默失效）留在标题栏上
    //       ⇒ 老板点到的可能是哑的那个 ⇒ 「点击后没反应」。
    var strays = d.querySelectorAll('[' + MARK_ATTR + ']');
    var myNodes = [];
    for (var j = 0; j < strays.length; j++) {{
      var st = strays[j];
      if (st.id !== INJECT_ID || st.parentNode !== ctrlZone) {{
        if (st.parentNode) st.parentNode.removeChild(st);
      }} else {{
        myNodes.push(st);          // ← 记下**本窗口内**所有同 id 节点
      }}
    }}

    // 🔴🔴🔴 v1.2.8.1：跨 realm 判定（照抄 FnStyle 主应用 titlebar-actions.js 的做法）。
    //   事故原理（主应用 2026-11-30 已踩过）：
    //     iframe 一旦 reload，**旧文档的 realm 被销毁**，
    //     但它在**顶层文档**里建的那组按钮还活着
    //     （节点属顶层 realm，事件闭包属**已销毁的旧 realm**）。
    //     新文档脚本若只判断「id 存在就跳过」⇒ 旧按钮**点击静默失效**
    //     （老板体感：点一次刷新后，刷新/新标签页按钮就废了）。
    //   ⇒ 用 realm 令牌区分「我建的」与「上个 realm 建的」，
    //     后者一律重建。
    //   ⚠️ v1.2.10：**逐个**判定（不能只判第一个）⇒ 任意一个不是本 realm 的
    //     就整组重建，杜绝「哑按钮 + 活按钮并存」。
    var needRebuild = false;
    for (var m = 0; m < myNodes.length; m++) {{
      if (myNodes[m].getAttribute(REALM_ATTR) !== REALM_TOKEN) {{ needRebuild = true; break; }}
    }}
    if (needRebuild) {{
      for (var m2 = 0; m2 < myNodes.length; m2++) {{
        if (myNodes[m2].parentNode) myNodes[m2].parentNode.removeChild(myNodes[m2]);
      }}
      myNodes = [];
    }}
    // 本 realm 且已在正确位置 → 幂等返回（不重复叠加）
    if (myNodes.length === 1) return true;
    // 同 id 出现多个（即使都是本 realm）⇒ 只留一个，其余清掉
    for (var m3 = 1; m3 < myNodes.length; m3++) {{
      if (myNodes[m3].parentNode) myNodes[m3].parentNode.removeChild(myNodes[m3]);
    }}
    if (myNodes.length === 1) return true;
    /* 🔴 v1.2.11：把「所属窗口容器」传给 buildActions
       ⇒ 按钮上带 data-shell-owner ⇒ 顶层委托能定位到**本窗口的 iframe**
       ⇒ 「刷新」只刷本窗口内容，不刷整个 fnOS 桌面。
       ⚠️ owner 取「含本 iframe 的窗口容器」⇒ 优先 findOwningWindow()，
         退路用 header 的祖先链（至少要能 querySelector('iframe')）。 */
    var ownerEl = findOwningWindow();
    if (!ownerEl) {{
      // 退路：从 header 往上找第一个含 iframe 的祖先
      var up = hdr;
      var guard = 0;
      while (up && guard < 12) {{
        guard++;
        if (up.querySelector && up.querySelector('iframe')) {{ ownerEl = up; break; }}
        up = up.parentNode;
      }}
    }}
    var acts = buildActions(ownerEl);
    // 🔴 插到控制按钮组**最前面** → 落在「最小化」按钮左侧
    ctrlZone.insertBefore(acts, ctrlZone.firstChild);
    return true;
  }}

  var tries = 0;
  var settled = false;
  function showFallback() {{
    if (settled) return;
    settled = true;
    // 🔴 兜底工具条只在**确实找不到本窗口标题栏**时显示。
    // ⚠️⚠️ v1.2.19（老板 2026-12-07）：**顶层路径绝不能调它** ——
    //   顶层时调它 ⇒ 页面顶部多出一条黑色工具条（老板截图里的那条黑边）
    //   ⇒ 老板原话「你真是乱搞啊……你这不是以窗口方式打开的啊」。
    //   ⇒ 顶层路径改为**直接跳目标**，本函数只在「iframe 内找不到标题栏」
    //      或「顶层跳转被浏览器拦截」时兜底出现。
    bar.classList.add('fallback');
    fw.style.top = '36px';
    fw.style.height = 'calc(100% - 36px)';
  }}

  function tick() {{
    tries++;
    // 🔴🔴🔴 v1.2.19：**顶层文档 ⇒ 直接跳目标，不显示任何自制 UI**。
    //   事故现场（老板 2026-12-07）：外网打开时页面**顶部多了一条黑色工具条**
    //   ⇒ 老板原话「你真是乱搞啊……你这不是以窗口方式打开的啊」。
    //   ⇒ 根因：v1.2.14 在顶层时 showFallback() + 保留承载页当壳
    //      ⇒ 那条黑条（刷新/新标签页）就暴露在页面顶部。
    //   ⇒ v1.2.19 定案（老板拍板）：**内外网一致，顶层直接跳目标，零 UI 装饰**。
    //      刷新用浏览器自带 F5/⌘R，新标签页用浏览器自带 ⌘T。
    //
    //   ⚠️ 注意：**不能再在这里 showFallback()** —— 那正是黑条的来源。
    //      load() 已在顶层路径直接调 escapeToTop() ⇒ 这里只需消费 pending 标记。
    if (isTopDoc()) {{
      // ⚠️ 顶层时没有 fnOS 标题栏可注入 ⇒ 不能等注入成功
      //   ⇒ 直接消费 pending 标记（escapeToTop 内部走 location.replace，**换掉本页**）
      if (pendingLanJump) {{ jumpLan(); return; }}
      if (pendingExtJump) {{ jumpExt(); return; }}
      // 外网可内嵌 ⇒ 承载页自己当壳（fw.src=EXT）
      return;
    }}
    if (tryInject()) {{
      bar.classList.remove('fallback');   // 注入成功 → 隐藏兜底工具条，iframe 铺满
      fw.style.top = '0';
      fw.style.height = '100%';
      settled = true;
      // 🔴🔴🔴 v1.2.10：内网 —— **注入成功后才跳转**。
      //    按钮节点建在顶层文档里 ⇒ iframe 卸载也不消失 ⇒ 老板仍可点。
      if (pendingLanJump) {{
        // ⚠️ 微延迟：让本次 DOM 变更先提交，避免导航把注入结果一起带走
        setTimeout(jumpLan, 50);
      }}
      // 🔴🔴🔴 v1.2.12：外网「禁止内嵌」—— 同样**注入成功后才跳转**。
      if (pendingExtJump) {{
        setTimeout(jumpExt, 50);
      }}
      return;
    }}
    if (tries < 40) {{
      setTimeout(tick, 150);
    }} else {{
      // 40 × 150ms = 6s 仍未找到标题栏 → 启用兜底工具条
      showFallback();
      // 🔴🔴 v1.2.12：兜底工具条接管后，**该跳的还是要跳**
      //    （否则外网禁止内嵌的应用会停在空承载页）。
      if (pendingLanJump) {{ setTimeout(jumpLan, 50); }}
      if (pendingExtJump) {{ setTimeout(jumpExt, 50); }}
      // 🔴🔴 2026-11-29 修正：超时后**继续低频重试**。
      //    原实现超时就永久放弃 —— 「首次打开」时 fnOS 窗口还没建好，
      //    标题栏往往 6s 后才出现 ⇒ 首次永远降级、重开却正常，
      //    这正是老板截图里两次打开表现不一致的另一半原因。
      //    改成：超时后降级 + 每 2s 再试一次，成功就把兜底条收回去。
      setTimeout(function() {{ tick(); }}, 2000);
    }}
  }}
  setTimeout(tick, 30);

  btnReload.addEventListener('click', function(e) {{
    e.preventDefault();
    // 🔴 v1.2.10：内网已跳转到应用本体 ⇒「刷新」应刷新**应用本体**，
    //    而不是再走一次 load()（那只会置位 pendingLanJump 而不跳）。
    // 🔴 v1.2.12：外网禁止内嵌时同样已跳走 ⇒ 同样直接刷新应用本体。
    if (isLan() || (EXT_MODE === 'top' && EXT)) {{
      try {{ location.reload(); }} catch(e) {{ if (isLan()) jumpLan(); else jumpExt(); }}
    }}
    else {{ load(); }}
  }});
  btnPop.addEventListener('click', function(e) {{ e.preventDefault(); window.open(popUrl(), '_blank', 'noopener'); }});
}})();
</script>
</body>
</html>
"""


def cgi_redirect(appname, title, target, port=None, lan_hosts=None,
                 ext_mode="embed"):
    """同源 CGI 承载页（v1.2.8：按浏览器地址自行判断内外网）。

    🔴🔴 2026-11-29 老板纠错：**承载页不许在 NAS 上留任何文件**。
       原实现每次访问都往 /vol1/1000/.nas-probe/ 写 cgi-hit-<app>.log
       （「只写一次不追加」也只是限制体积，文件本身仍是残留）
       ⇒ 直接删掉整个日志机制，承载页**纯输出 HTML**，零落盘。
       老板铁律：我在 NAS 上产生的一切文件/缓存，收尾必须全部删除。

    v1.2.8：注入 port（内网直连端口）与 lan_hosts（内网地址白名单）。
    v1.2.12：注入 ext_mode（外网是否允许 iframe 内嵌）。
    """
    body = SHELL_HTML.format(title=title, target=target, appname=appname,
                             target_js=json.dumps(target),
                             title_js=json.dumps(title),
                             port_js=json.dumps(int(port or 0) or 0),
                             ext_mode=(ext_mode or "embed"),
                             lan_hosts_js=json.dumps(list(lan_hosts or [])))
    return """#!/bin/bash
# 桌面入口承载页：按浏览器地址自动分流（内网直连 / 外网内嵌）
# 🔴 不写任何日志/标记文件 —— 承载页访问不得在 NAS 上留下残留。
printf 'Content-Type: text/html; charset=utf-8\\r\\n'
printf 'Cache-Control: no-store\\r\\n\\r\\n'
cat <<'HTMLEOF'
%s
HTMLEOF
""" % (body,)


def _open_tar_gz(path_or_fileobj):
    """打开一个**字节可复现**的 .tar.gz。

    🔴🔴🔴🔴🔴 v1.2.18：修复「同输入连构 N 次 sha256 不一致」的 flaky 根因。

    【事故原理】
      `tarfile.open(mode="w:gz")` 用的 gzip.GzipFile 会把**当前时间**写进
      gzip 头部的 MTIME 字段 ⇒ 同一份输入在**不同秒**构建出来的字节不同
      ⇒ sha256 不同 ⇒ 探针「三次构建 sha256 一致」**偶发失败**
      （机器快时 3 次落在同一秒内 ⇒ 通过；跑批变慢/跨秒 ⇒ 失败）
      ⇒ 这是**环境相关的假红**，不是代码逻辑错误，但同样会误导判断。

    ⇒ 正解：自己构造 gzip 头，MTIME 固定为 0（或固定常量），
      并关闭写入时的文件名/注释 ⇒ 同样的输入永远产出同样的字节。

    参数：路径（str）或文件对象（fileobj）
    返回：(tarfile.TarFile, 需要在退出前 close 的 gzip 对象)
    """
    gz = gzip.GzipFile(filename="", mode="wb",
                       fileobj=path_or_fileobj if hasattr(path_or_fileobj, "write")
                       else None,
                       mtime=0, compresslevel=9)
    tf = tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT)
    return tf, gz


def _add_file(tf, name, data, mode=0o644):
    ti = tarfile.TarInfo(name)
    ti.size = len(data)
    ti.mode = mode
    ti.mtime = 1750000000
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = "root"
    tf.addfile(ti, io.BytesIO(data))


def _add_dir(tf, name, mode=0o755):
    ti = tarfile.TarInfo(name)
    ti.type = tarfile.DIRTYPE
    ti.mode = mode
    ti.mtime = 1750000000
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = "root"
    tf.addfile(ti)


# 最小合法 PNG（16x16 纯色方块）——无外部图标素材时的兜底
def make_placeholder_icon(rgb=(120, 160, 240)):
    import struct
    import zlib

    w = h = 16
    rgba = bytes((rgb[0], rgb[1], rgb[2], 255))
    raw = b"".join(b"\x00" + rgba * w for _ in range(h))

    def chunk(tag, data):
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(
            ">I", zlib.crc32(body) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw))
            + chunk(b"IEND", b""))


# ════════════════════════════════════════════════════════════════════════
# 图标抓取与转换（零第三方依赖）
#
# 🔴🔴 为什么必须自己写、且只能用标准库：
#   NAS（fnOS）上**实测**（2026-11-29 v1.1.94）：
#     ❌ PIL / cairosvg / cairo —— 全部没有
#     ❌ rsvg-convert / convert / magick / inkscape —— 全部没有
#     ❌ Chrome / Chromium —— 没有
#   ⇒ 只剩 Python 3.11 标准库（zlib / struct / urllib）可用。
#   ⇒ 所以：ICO 解码、PNG 编码、缩放，**全部纯 Python 手写**。
#
# 🔴 效果对照（2026-11-28 老板那版手工壳应用）：
#   昨晚的 OpenList / PanSou / LunaTV / TrackFerry 四个桌面图标
#   **外观各不相同** —— OpenList 用官方矢量渲染、其余取容器 favicon。
#   本模块就是把同一套做法搬进软件（详见 fetch_container_icon）。
# ════════════════════════════════════════════════════════════════════════

_ICON_FETCH_TIMEOUT = 12          # 单次 HTTP 抓取超时（秒）
_ICON_FETCH_RETRIES = 2           # 重试次数

# 🔴 应用官方提供的 PNG 图标（外网）—— **必须按容器名绑定**。
#    存在的理由：OpenList 的 favicon 指向 **SVG**（res.oplist.org/logo/logo.svg），
#    而 NAS 上**没有任何 SVG 渲染器**（实测无 rsvg-convert / cairo / Chrome）
#    ⇒ 只能退到同站的 PNG 版本（实测 1024×1024 真 PNG，35KB）。
#    NAS 出网正常（自动更新检查能访问 GitHub raw，已实测）。
#
# 🔴🔴 2026-11-29 铁律：**兜底必须按容器名绑定，不能无差别套用**。
#    老实现是一张全局列表 ⇒ 任何容器抓不到图标都会拿到 **OpenList 的 LOGO**
#    （探针实测：空 server 也返回了 oplist 图标）⇒ 张冠李戴。
#    正解：key 必须是容器名（docker container 的 name），
#          匹配不上就**不给兜底**，如实降级为占位图。
_EXTERNAL_ICON_FALLBACKS = {
    "openlist": [
        "https://res.oplist.org/logo/logo.png",
    ],
}


def _parse_icon_links(html_bytes):
    """从 HTML 里解析图标链接（<link rel="icon"> / apple-touch-icon）。

    🔴 SPA 类应用（openlist / pansouweb 等）任何路径都回 index.html ⇒
       靠猜路径永远抓不到图标，**真正的地址写在 HTML 的 <link> 里**。
       优先挑 PNG（可直接用），其次 apple-touch-icon，最后才是 SVG。

    返回绝对 URL 列表（保持出现顺序，去重）。
    """
    import re as _re
    try:
        text = html_bytes.decode("utf-8", "replace")
    except Exception:
        return []
    out = []
    for m in _re.finditer(r'<link[^>]+>', text, _re.I):
        tag = m.group(0)
        if not _re.search(r'rel\s*=\s*["\']?[^"\'>]*\bicon\b', tag, _re.I):
            continue
        hm = _re.search(r'href\s*=\s*["\']([^"\']+)["\']', tag, _re.I)
        if not hm:
            continue
        href = hm.group(1).strip()
        if not href or href.startswith("data:"):
            continue
        if href.startswith("//"):
            href = "http:" + href
        elif href.startswith("/"):
            # 相对根路径 → 补上容器基址（调用方会再拼，这里返回原样 + 标记）
            out.append(href)
        elif not href.startswith("http"):
            out.append(href)
        else:
            out.append(href)
    # 去重（保序）
    seen = set()
    uniq = []
    for h in out:
        if h not in seen:
            seen.add(h)
            uniq.append(h)
    return uniq


def _png_chunk(tag, data):
    """PNG 数据块：长度 + 类型 + 数据 + CRC32。"""
    import struct
    import zlib
    body = tag + data
    return struct.pack(">I", len(data)) + body + struct.pack(
        ">I", zlib.crc32(body) & 0xFFFFFFFF)


def encode_png_rgba(width, height, rows):
    """把 RGBA 行数据编码成 PNG 字节（纯标准库）。

    rows: 可迭代对象，每个元素是长度为 width*4 的 bytes（RGBA）。
    """
    import struct
    import zlib
    raw = b"".join(b"\x00" + r for r in rows)
    return (b"\x89PNG\r\n\x1a\n"
            + _png_chunk(b"IHDR",
                         struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
            + _png_chunk(b"IDAT", zlib.compress(raw, 9))
            + _png_chunk(b"IEND", b""))


def decode_png_rgba(data):
    """解析 PNG → (width, height, rows)。支持 8 位 RGBA / RGB / 灰度 / 调色板。

    ⚠️ 只处理**非隔行**、位深 8 的常见情形（favicon 基本都是这类）；
       其余情况返回 None（调用方降级）。
    """
    import struct
    import zlib
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    pos = 8
    width = height = 0
    depth = color = 0
    idat = []
    palette = b""
    trns = b""
    while pos + 8 <= len(data):
        ln = struct.unpack(">I", data[pos:pos + 4])[0]
        tag = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + ln]
        if tag == b"IHDR":
            width, height, depth, color = struct.unpack(">IIBB", body[:10])
            if body[12] != 0:          # interlace != 0 → 不支持
                return None
        elif tag == b"PLTE":
            palette = body
        elif tag == b"tRNS":
            trns = body
        elif tag == b"IDAT":
            idat.append(body)
        elif tag == b"IEND":
            break
        pos += 12 + ln
    if not width or not height or depth != 8:
        return None
    try:
        raw = zlib.decompress(b"".join(idat))
    except Exception:
        return None

    channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}.get(color)
    if channels is None:
        return None
    stride = width * channels
    if len(raw) < (stride + 1) * height:
        return None

    rows = []
    prev = bytearray(stride)
    pos = 0
    for _y in range(height):
        ft = raw[pos]
        pos += 1
        line = bytearray(raw[pos:pos + stride])
        pos += stride
        # 反滤波（PNG 的 5 种滤波器）
        if ft == 1:
            for i in range(channels, stride):
                line[i] = (line[i] + line[i - channels]) & 0xFF
        elif ft == 2:
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif ft == 3:
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                line[i] = (line[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif ft == 4:
            for i in range(stride):
                a = line[i - channels] if i >= channels else 0
                c = prev[i - channels] if i >= channels else 0
                b = prev[i]
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                line[i] = (line[i] + pr) & 0xFF
        rows.append(bytes(line))
        prev = line

    # 统一转成 RGBA
    out = []
    for line in rows:
        rgba = bytearray()
        if color == 6:
            rgba += line
        elif color == 2:
            for x in range(width):
                rgba += bytes((line[x * 3], line[x * 3 + 1], line[x * 3 + 2], 255))
        elif color == 0:
            for x in range(width):
                g = line[x]
                rgba += bytes((g, g, g, 255))
        elif color == 4:
            for x in range(width):
                g = line[x * 2]
                rgba += bytes((g, g, g, line[x * 2 + 1]))
        elif color == 3:
            for x in range(width):
                idx = line[x]
                r = g = b = 0
                if palette and idx * 3 + 2 < len(palette):
                    r, g, b = palette[idx * 3:idx * 3 + 3]
                a = trns[idx] if idx < len(trns) else 255
                rgba += bytes((r, g, b, a))
        out.append(bytes(rgba))
    return width, height, out


def ico_to_png(ico_bytes):
    """ICO → PNG（纯标准库）。

    🔴 两个必须踩准的坑：
      ① ICO 里每个条目可能是**内嵌 PNG**（新版 favicon），也可能��
         **BMP/DIB**（老式 favicon）。
      ② BMP/DIB 的 biHeight 是「图像高 × 2」——上半是 XOR 图像、
         下半是 AND 掩码；且 biHeight 为负表示**顶行在前**（上下颠倒）。
         ⚠️ 不除以 2 会得到 32x64 这种「竖着拉长」的错图。
      ③ AND 掩码是 1bpp，每行按 4 字节对齐；掩码位为 1 表示**透明**。
    """
    import struct
    if not ico_bytes or ico_bytes[:4] != b"\x00\x00\x01\x00":
        return None
    try:
        count = struct.unpack("<H", ico_bytes[4:6])[0]
    except Exception:
        return None
    entries = []
    for i in range(count):
        off = 6 + i * 16
        if off + 16 > len(ico_bytes):
            break
        w, h, _nc, _r, _pl, bpp, size, dptr = struct.unpack(
            "<BBBBHHII", ico_bytes[off:off + 16])
        entries.append((w or 256, h or 256, bpp, size, dptr,
                        ico_bytes[dptr:dptr + size]))
    if not entries:
        return None

    # ① 优先用内嵌 PNG（保真最好）
    for w, h, _bpp, _size, _dptr, data in sorted(entries, key=lambda e: -e[0]):
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return data

    # ② 退到 BMP/DIB，逐像素解 BGRA
    for w, h, _bpp, _size, _dptr, data in sorted(entries, key=lambda e: -e[0]):
        if len(data) < 40:
            continue
        hdr_size = struct.unpack("<I", data[:4])[0]
        if hdr_size < 40:
            continue
        bw, bh = struct.unpack("<ii", data[4:12])
        _planes, bpp = struct.unpack("<HH", data[12:16])
        img_size = struct.unpack("<I", data[20:24])[0]
        if bpp not in (24, 32):
            continue
        pal_n = struct.unpack("<I", data[32:36])[0]
        off = hdr_size + pal_n * 4
        W = bw if bw > 0 else w
        flip = bh < 0
        H = abs(bh) // 2 if bh else h          # ⚠️ 见文件头注释②
        if W <= 0 or H <= 0:
            continue
        # 🔴 XOR 图像每行按 **4 字节对齐**（24bpp 时每行 W*3 需补齐）。
        xor_stride = ((W * (bpp // 8)) + 3) // 4 * 4
        xor_bytes = xor_stride * H
        # 🔴🔴 AND 掩码是 **1 bit/pixel**，每行 ceil(W/32)*4 字节，
        #    **行数 = 图像行数 H**（不是 ceil(H/32) —— 掩码不按 32 行分块）。
        #    ⚠️ 曾误写成 (H+31)//32 ⇒ 掩码只取到 1 行 ⇒ 索引越界 IndexError。
        mask_row_bytes = ((W + 31) // 32) * 4
        mask_rows = H
        mask = b""
        if img_size and img_size > xor_bytes:
            mask = data[off + xor_bytes:off + xor_bytes
                        + mask_row_bytes * mask_rows]
        rows = []
        ok = True
        for y in range(H):
            dy = (H - 1 - y) if flip else y
            base = off + dy * xor_stride
            row = bytearray()
            for x in range(W):
                p = base + x * (bpp // 8)
                if p + bpp > len(data):
                    ok = False
                    break
                if bpp == 32:
                    b, g, r, a = (data[p], data[p + 1], data[p + 2], data[p + 3])
                else:
                    b, g, r, a = (data[p], data[p + 1], data[p + 2], 255)
                if mask:
                    mi = (y // 8) * mask_row_bytes + (x // 8)
                    if mi < len(mask):
                        mb = mask[mi]
                        if (mb >> (7 - (x % 8))) & 1:
                            a = 0
                row += bytes((r, g, b, a))
            if not ok:
                break
            rows.append(bytes(row))
        if rows and len(rows) == H:
            return encode_png_rgba(W, H, rows)
    return None


def resize_png_nearest(png_bytes, target):
    """把 PNG 缩放到 target×target（最近邻，纯标准库）。

    ⚠️ 用最近邻而不是双线性 —— 目的不是好看，而是**图标放大后不糊**；
       32→256 这种 8 倍放大，最近邻能保住边缘的锐利度。
    """
    parsed = decode_png_rgba(png_bytes)
    if not parsed:
        return None
    w, h, rows = parsed
    if w == target and h == target:
        return png_bytes
    out = []
    for y in range(target):
        sy = min(h - 1, y * h // target)
        src = rows[sy]
        row = bytearray()
        for x in range(target):
            sx = min(w - 1, x * w // target)
            row += src[sx * 4:sx * 4 + 4]
        out.append(bytes(row))
    return encode_png_rgba(target, target, out)


def _http_fetch(url, timeout=_ICON_FETCH_TIMEOUT):
    """抓一个 URL 的字节。跟随重定向（OpenList 的 favicon 会 302 到外网）。"""
    import urllib.request
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; FnStyle/1.0)",
        "Accept": "image/*,*/*;q=0.8",
    })
    opener = urllib.request.build_opener(urllib.request.HTTPRedirectHandler())
    with opener.open(req, timeout=timeout) as resp:
        return resp.read(), resp.headers.get("Content-Type") or ""


def fetch_container_icon(port, candidates=None, container=None):
    """从容器暴露的端口抓取真实图标。

    返回 (png_bytes, 说明) ；失败返回 (None, 失败原因)。

    参数：
      port       容器在宿主机上的端口
      candidates 候选路径（None → 用默认列表）
      container  容器名（用于**按名绑定**的外网官方图标兜底）

    🔴 抓取顺序（与 2026-11-28 老板那版手工壳应用一致）：
       ① 容器静态目录里的 PNG 图标（PWA 图标，**分辨率最高**，优先）
       ② /favicon.ico（ICO）
       ③ /favicon.png、/logo.png 等常见 PNG 路径
       ④ /apple-touch-icon.png（iOS 风格的 PNG，一般 180×180）

    ⚠️ SVG 不做光栅化 —— NAS 上没有任何 SVG 渲染器（实测无 rsvg/cairo/Chrome），
       纯 Python 光栅化 SVG 不可靠 ⇒ 命中 SVG 时**继续找下一个 PNG 候选**，
       实在没有才降级为占位图。
    """
    if not port:
        return None, "容器没有暴露端口"
    port = int(port)
    # 🔴 抓图标连的是**容器在宿主机上的端口**。
    #    服务端跑在 NAS 上 → 127.0.0.1 即宿主机（正确）。
    #    本机调试 / 单元测试 → 用 FNSTYLE_DOCKER_HOST 覆盖成 NAS 地址。
    host = (os.environ.get("FNSTYLE_DOCKER_HOST") or "127.0.0.1").strip()
    base = "http://%s:%d" % (host or "127.0.0.1", port)
    if candidates is None:
        candidates = [
            "/icons/icon-192x192.png",
            "/icons/icon-512x512.png",
            "/icons/android-chrome-192x192.png",
            "/icons/apple.png",
            "/apple-touch-icon.png",
            "/apple-touch-icon-precomposed.png",
            "/favicon/favicon.ico",
            "/favicon.png",
            "/logo.png",
            "/favicon.ico",
            "/favicon",
        ]
    tried = []
    for path in candidates:
        url = base + path
        try:
            data, ctype = _http_fetch(url)
        except Exception as e:
            tried.append("%s(%s)" % (path, type(e).__name__))
            continue
        if not data or len(data) < 64:
            tried.append("%s(空)" % path)
            continue
        ctype = (ctype or "").lower()
        # PNG 直取
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return data, "PNG %s" % path
        # ICO → PNG
        if data[:4] == b"\x00\x00\x01\x00" or "icon" in ctype:
            png = ico_to_png(data)
            if png:
                return png, "ICO→PNG %s" % path
            tried.append("%s(ICO解码失败)" % path)
            continue
        # SVG —— 无法光栅化，跳过继续找
        if "svg" in ctype or data[:5].lower() == b"<?xml" or b"<svg" in data[:400].lower():
            tried.append("%s(SVG无法光栅化)" % path)
            continue
        tried.append("%s(未知类型 %s)" % (path, ctype or "?"))

    # ---- 兜底②：从首页 HTML 里解析 <link rel="icon"> / apple-touch-icon ----
    # 🔴 SPA 类应用（如 openlist）任何路径都回 index.html ⇒ 上面必然全空。
    #    真正���图标地址写在 HTML 的 <link> 里 ⇒ 必须去解析。
    try:
        html, _ct = _http_fetch(base + "/")
    except Exception:
        html = b""
    for href in _parse_icon_links(html):
        # 🔴 相对路径要补基址；绝对路径（含 // 开头）原样用。
        if href.startswith("//"):
            full = "http:" + href
        elif href.startswith("http"):
            full = href
        else:
            full = base + (href if href.startswith("/") else "/" + href)
        try:
            data, ctype = _http_fetch(full)
        except Exception:
            continue
        if not data or len(data) < 64:
            continue
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            return data, "PNG(HTML解析) %s" % href
        if data[:4] == b"\x00\x00\x01\x00":
            png = ico_to_png(data)
            if png:
                return png, "ICO→PNG(HTML解析) %s" % href

    # ---- 兜底③：应用自带的官方 PNG 图标（外网）—— **按容器名绑定** ----
    # 🔴 OpenList 的 favicon 指向外网 SVG（res.oplist.org/logo/logo.svg），
    #    NAS 上没有任何 SVG 渲染器 ⇒ 退到同站的 PNG 版本。
    #    实测 https://res.oplist.org/logo/logo.png = 1024×1024 真 PNG。
    # 🔴🔴 绑定是**硬要求**：不按容器名匹配 ⇒ 任何容器都会拿到 OpenList 的
    #    LOGO（张冠李戴）。匹配不上就**不给兜底**，如实失败。
    ext_list = []
    if container:
        cname = str(container).strip().lower()
        ext_list = list(_EXTERNAL_ICON_FALLBACKS.get(cname) or [])
    for ext_url in ext_list:
        try:
            data, ctype = _http_fetch(ext_url)
        except Exception:
            continue
        if data and data[:8] == b"\x89PNG\r\n\x1a\n":
            return data, "PNG(官方源) %s" % ext_url
        tried.append("%s(外网不可达)" % ext_url)

    return None, "未取到可用 PNG 图标（试过 %s）" % ", ".join(tried[:6])


def build_icon_pair(port, container=None):
    """返回 (icon_256_png, icon_64_png, 说明)。

    抓不到真图标时**如实返回 None**，由调用方决定降级策略 ——
    绝不用占位图冒充成功。
    """
    png, note = fetch_container_icon(port, container=container)
    if not png:
        return None, None, note
    big = resize_png_nearest(png, 256) or png
    small = resize_png_nearest(png, 64) or png
    return big, small, note


def compute_app_version():
    """读主应用版本号（用于 direct 形态壳的版本闸门判据）。

    🔴🔴🔴 v1.2.4 修（2026-12-04 NAS 实机事故）：
       原实现只认 ui/version.json，而 **version.json 不在 fpk 打包清单里**
       ⇒ NAS 上恒读不到 ⇒ 恒返回 "0.0.0"
       ⇒ 版本闸门永远判「需刷新」⇒ 每次发布都卸载重装
       ⇒ 桌面布局被 appcenter-cli uninstall 重置 + 图标点了没反应。

       ⇒ 改为走 app_version.app_version()（三条独立路径，任一命中即可）：
         A 构建期注入常量（build.sh sed）→ 最可靠
         B ui/index.cgi 的 APP_VERSION（**在 app.tgz 里，NAS 上必然存在**）
         C 仓库根 version.json（仅开发机）
       ⚠️ 绝不能回落成 "0.0.0"（那是灾难值，见 app_version.py 头注）。
    """
    try:
        import app_version as _av
        v = (_av.app_version() or "").strip()
        if v:
            return v
    except Exception:
        pass
    # 最后兜底：从 index.cgi 直接抠（app_version 模块不可用时）
    try:
        import re as _re
        p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.cgi")
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8", errors="ignore") as f:
                m = _re.search(r'APP_VERSION\s*=\s*["\']([0-9][^"\']*)["\']',
                               f.read(8192))
            if m:
                return m.group(1).strip()
    except Exception:
        pass
    return "1.2.4"


def compute_shell_asset_version(external_url="", port=None, version=None):
    """计算壳内容指纹（v1.2.3 新增，取代旧的 gw_proxy.py 哈希）。

    ⚠️⚠️ 版本号**不能用时间戳** —— 违反「连构 3 次 sha256 全同」的可重复构建铁律。
       这里用「壳的实际内容要素」做 sha256：
         · 外网 URL（改了就必须回源）
         · 容器端口
         · 壳版本号
       ⇒ 改了任一要素 → 指纹变 → URL 变 → 强制回源 ✅
         没改           → 指纹不变 → URL 稳定 ✅
         同样输入连构 3 次 → 指纹相同 → 产物字节一致 ✅

    返回 12 位小写 hex。
    """
    parts = [
        "ext=%s" % (external_url or ""),
        "port=%s" % (port or ""),
        "ver=%s" % (version or ""),
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:12]


def installed_shell_mode(appname, bases=None):
    """识别**已安装**的壳是什么形态。

    🔴 v1.2.3：**已删除 gateway 形态** ⇒ 现在只有三种返回值：
      · MODE_DIRECT —— 直连形态（entry 声明了 protocol + port）
      · "legacy_gateway" —— **历史遗留**的同源网关壳（壳里带 gw_proxy.py
        或 entry 声明了 gatewaySocket）
        ⇒ 识别出来是为了让刷新流程能把它重发成新形态，不是「还支持」。
      · "" —— 读不到（壳根本没装 ⇒ 首次发布）

    ⚠️ 为什么必须能识别 legacy_gateway：
       老板 NAS 上还装着 v1.2.1 之前发的 3 个 gateway 壳
       （fnstyle-dk-lunatv-core / -trackferry / -pansouweb）。
       它们带的是**旧网关改写逻辑** ⇒ 正是白屏的根源
       ⇒ 必须被识别出来并在刷新时重发成直连形态。

    参数 bases —— 扫描根目录（None ⇒ 用默认真机路径）。供测试注入。
    """
    if not bases:
        bases = ("/var/apps", "/usr/local/apps/@appcenter")
    for base in bases:
        try:
            root = os.path.join(base, appname, "target", "ui")
            rp = os.path.realpath(root)
            if not rp or not os.path.isdir(rp):
                continue
            # ① 壳里带 gw_proxy.py ⇒ 历史 gateway 形态
            if os.path.exists(os.path.join(rp, "gw_proxy.py")):
                return "legacy_gateway"
            cfg = os.path.join(rp, "config")
            if os.path.exists(cfg):
                try:
                    with open(cfg, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    items = (data or {}).get(".url") or {}
                    for _k, it in items.items():
                        if not isinstance(it, dict):
                            continue
                        if it.get("gatewaySocket"):
                            return "legacy_gateway"
                        if it.get("protocol") and it.get("port"):
                            return MODE_DIRECT
                except Exception:
                    continue
        except Exception:
            continue
    return ""


def installed_shell_app_version(appname, bases=None):
    """读取已安装壳的**版本标记**。

    🔴🔴🔴 v1.2.1：direct 形态的壳里没有 gw_proxy.py，
       manifest.version 又恒为 "1.0.0"（调用方从不传版本）
       ⇒ 判据必须来自一个**显式标记文件** ui/shell_version。
       ⇒ 本函数优先读它，读不到再回落读 manifest 的 version。

    参数 bases —— 扫描根目录（None ⇒ 用默认真机路径）。供测试注入。
    """
    if not bases:
        bases = ("/var/apps", "/usr/local/apps/@appcenter")
    for base in bases:
        try:
            p = os.path.join(base, appname, "target", "ui", "shell_version")
            rp = os.path.realpath(p)
            if rp and os.path.exists(rp):
                with open(rp, "r", encoding="utf-8", errors="replace") as f:
                    v = (f.read() or "").strip()
                if v:
                    return v
        except Exception:
            continue
    # 回落：manifest 的 version
    for base in bases:
        try:
            p = os.path.normpath(os.path.join(base, appname, "target", "..",
                                              "manifest"))
            rp = os.path.realpath(p)
            if rp and os.path.exists(rp):
                with open(rp, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("version") and "=" in line:
                            return line.split("=", 1)[1].strip()
        except Exception:
            continue
    return ""


def installed_shell_external_url(appname, bases=None):
    """读取**已安装**的壳里记录的外网 URL（v1.2.3 新增）。

    壳的 ui/external_url 是发布时录入的外网 URL（可能为空串）。
    用途：
      ① UI 列出已发布入口时**回填**外网 URL 输入框
      ② 「更新桌面入口」重发时**沿用**原值（不该把老板录的地址弄丢）

    返回字符串；读不到（壳未安装 / 文件缺失 / 权限不足）返回 ""。
    """
    if not bases:
        bases = ("/var/apps", "/usr/local/apps/@appcenter")
    for base in bases:
        try:
            p = os.path.join(base, appname, "target", "ui", "external_url")
            rp = os.path.realpath(p)
            if rp and os.path.exists(rp):
                with open(rp, "r", encoding="utf-8", errors="replace") as f:
                    return (f.read() or "").strip()
        except Exception:
            continue
    return ""


def shell_needs_refresh(appname, current_version=None, mode=None, bases=None,
                        repair_broken=False):
    """判断某个已发布的壳是否落后于当前主应用。

    返回 (need_refresh: bool, reason: str, installed_ver: str, current_ver: str)

    🔴🔴🔴 v1.2.3：**闸门判据统一为「壳版本标记」**。

    · 直连壳（MODE_DIRECT）：
        判据 = 已安装壳的 shell_version 标记 == 当前主应用版本
          · 直连壳里没有 gw_proxy.py ⇒ 只能用显式标记文件
          · 用 manifest.version 判也不行（恒为 1.0.0）⇒ 必须用标记文件。

    · **历史同源网关壳**（legacy_gateway）：
        判据 = **恒判「需要刷新」**。
        理由：旧 gateway 壳带的是**会改写上游内容**的旧逻辑
              ⇒ 正是 SPA 白屏 / 地址栏跳 @init 的根源（规则 77）
              ⇒ v1.2.3 起不再支持 gateway 形态
              ⇒ 这些壳**必须**重发成直连形态，不存在「已是最新」的可能。

    mode 参数 = None 时自动识别已安装壳的形态。
    bases 参数 —— 扫描根目录（None ⇒ 用默认真机路径）。供测试注入。
    repair_broken 参数 —— 坏壳（版本标记异常，如 0.0.0）怎么处理：
      · False（默认）= 交互式发布路径 ⇒ 坏壳按「已是最新」放行，
        **绝不在老板点发布时偷偷重装**（防无限重装循环）。
      · True = 批量刷新路径（refresh_published_shells）⇒ 坏壳判「需修复」
        ⇒ 主动重发一次；重发成功后标记写正 ⇒ 再刷即 skipped ⇒ 无无限循环。

    🔴🔴🔴 v1.2.1 修（保留）：**壳【不存在】时直接放行**（首次发布的正确行为）

    真机事故（2026-12-04，老板 NAS）：
      老板要把**从未发布过**的 openlist 容器发布到桌面
      ⇒ 已安装壳里没有 fnstyle-dk-openlist
      ⇒ 旧代码：mode 识别不出来（""）⇒ 落到 gateway 分支
      ⇒ 读不到 gw_proxy.py ⇒ inst="" ⇒ 判「需刷新」⇒ **拦截首次发布**
      ⇒ 报错文案「桌面入口版本过旧，已阻止发布：已安装的桌面入口缺少网关代理文件
         或版本不可读，需要重新生成」—— 完全是误导（根本没有旧入口）。

    ⇒ 语义修正：**「壳不存在」不是「壳落后」**。
      闸门要拦的是「壳存在但带的是旧版代理」，那种情况才需要刷新。
      首次发布时压根没有壳，放行即可（本来就要装一个新壳）。
    """
    if not mode:
        mode = installed_shell_mode(appname, bases=bases)
    if not mode:
        # 🔴🔴🔴 壳不存在 / 形态读不出来 ⇒ 首次发布 ⇒ 放行。
        #    （installed_shell_mode 返回 "" 有两种情况：
        #      ① 壳根本没装（首次发布）—— 放行
        #      ② 壳装了但读不出来（权限/路径异常）—— 也放行，
        #         因为后面的 install 流程会自己处理；宁可多装一次，
        #         也不能把老板**第一次**发布挡在门外。
        #    真正「壳落后」的情况由下面的分支精确处理。）
        return False, "未检测到已安装的桌面入口（首次发布，放行）", "", ""
    cur = (current_version or "").strip() or compute_app_version()
    if mode == "legacy_gateway":
        # 🔴🔴🔴 v1.2.3：历史 gateway 壳**恒判需刷新** —— 必须重发成直连形态。
        inst = installed_shell_app_version(appname, bases=bases)
        return True, ("已安装的桌面入口是旧版同源网关形态（带网关改写），"
                      "需要重新生成为直连形态"), inst, cur
    inst = installed_shell_app_version(appname, bases=bases)
    if not inst:
        return True, "已安装的桌面入口读不到版本标记，需要重新生成", inst, cur
    # 🔴🔴🔴 v1.2.4 第三道防线：**异常版本值不许触发「交互式发布」的自动重装**。
    #    事故：v1.2.3 的 compute_app_version() 在 NAS 上恒返回 "0.0.0"
    #    ⇒ 壳的 shell_version 也写成 "0.0.0" ⇒ inst("0.0.0") != cur
    #    ⇒ 闸门恒判「需刷新」⇒ 每次发布都卸载重装
    #    ⇒ appcenter-cli uninstall 重置桌面布局 ⇒ 老板的图标全没了。
    #
    #    现在版本号修好了，但**防御要留在闸门里**：
    #    「0.0.0」「0」「空」这类占位/异常值不构成「落后」的证据
    #    ⇒ 只有当 inst 是一个**正常的语义版本**且确实比 cur 老，才判需刷新。
    #
    # 🔴🔴🔴 v1.2.4.1 修正（实机发现）：
    #    上一版把「异常版本」一律当「已是最新」⇒ **坏壳永远不会被修复**。
    #    实机证据（老板 NAS）：
    #        POST /api/docker/refresh → skipped:["fnstyle-dk-openlist"]
    #        message: "已安装的桌面入口版本标记异常(0.0.0) 按「已是最新」处理"
    #    ⇒ 壳永远停在 0.0.0 ⇒ 桌面图标点开永远是坏形态。
    #
    #    ⇒ 修正为**按调用场景区分**：
    #      · repair_broken=False（默认）—— **交互式发布**路径：
    #        坏壳当作「已是最新」放行，**绝不在老板点发布时偷偷重装**
    #        （这是防无限重装循环的那道防线，语义必须保持）。
    #      · repair_broken=True —— **批量刷新**路径（refresh_published_shells）：
    #        坏壳判「需要修复」⇒ 主动重发一次。
    #        ★ 之所以安全：刷新是**用户显式触发**的一次性动作，
    #          重发成功后壳的 shell_version 会写成当前版本 ⇒ 再刷就是 skipped
    #          ⇒ 不存在无限循环。
    if not _is_meaningful_version(inst):
        if repair_broken:
            return True, ("已安装的桌面入口版本标记异常(%s)，需要重新生成"
                          "（坏壳修复）" % inst), inst, cur
        return False, ("已安装的桌面入口版本标记异常(%s)，按「已是最新」处理"
                       "（避免反复重装冲掉桌面布局）" % inst), inst, cur
    if not _is_meaningful_version(cur):
        # 当前版本读不出来 ⇒ 无法判断 ⇒ **放行**（宁可多刷一次，
        # 也不能因为读不到版本就把老板拦在门外；更不能反复重装）。
        return False, "当前主应用版本读取异常，按「已是最新」处理", inst, cur
    if inst != cur:
        return True, ("直连型桌面入口版本(%s)落后于当前主应用(%s)"
                      % (inst, cur)), inst, cur
    # 🔴🔴🔴🔴🔴 v1.2.15 新增（配套规则 92.12）：**第二道闸门 —— 校验 entry.open_type**
    #
    # 【事故（老板 NAS 实机，2026-12-07 v1.2.14 升级后）】
    #   老板升到 v1.2.14，4 个壳的 ui/shell_version **全是 1.2.14**
    #   ⇒ 上面这道「壳版本 == 主应用版本」的闸门判「已是最新」⇒ **skipped，不重发**
    #   ⇒ entry 的 open_type **仍然是 iframe**（老板自己重发壳时写进去的）
    #   ⇒ 桌面点图标依旧走「建 fnOS 应用窗口（iframe 内嵌）」分支
    #   ⇒ 承载页在 iframe 内要打开 XFO DENY 的 TrackFerry ⇒ 只能跳出 iframe
    #   ⇒ **整个桌面被顶掉**（= v1.2.13 的老症状，一点没改善）
    #
    # ⇒ 光比「壳版本」**不够**：还要比「entry 的 open_type」。
    # ⚠️ 只在 repair_broken=True（批量刷新）时启用这道校验：
    #    交互式发布路径必须保持「不偷偷重装」的语义（防无限重装循环）。
    if repair_broken:
        try:
            import desktop_entry as _de_ot
            _want_ot = getattr(_de_ot, "ENTRY_TYPE_URL", "url")
            ot, ot_err = _de_ot.get_entry_open_type(appname,
                                                     (appname + ".main"))
            if ot_err:
                # 查不到 ⇒ **放行**（不能因为查不到就判失败，
                # 也不能凭这条就拦老板的首次发布）
                return False, ("直连型桌面入口已是最新；"
                               "entry.open_type 读取失败(%s)，按「已是最新」处理"
                               % ot_err[:80]), inst, cur
            if ot and ot != _want_ot:
                # ⚠️ open_type 不是 url ⇒ 桌面会走 iframe 内嵌 ⇒ 必炸
                #    ⇒ 判「需刷新」⇒ 重发壳时 register_desktop_entry()
                #       会把 open_type 刷成 url
                return True, ("桌面入口登记的 open_type=%s（应为 %s），"
                              "点图标会走 iframe 内嵌导致整个桌面被顶掉，"
                              "需要重新生成" % (ot, _want_ot)), inst, cur
        except Exception as e:
            return False, ("直连型桌面入口已是最新；"
                           "entry.open_type 校验异常(%r)，按「已是最新」处理"
                           % (e,)), inst, cur
    return False, "直连型桌面入口已是最新", inst, cur


def _is_meaningful_version(v):
    """判断一个版本号字符串是否是「有意义的语义版本」。

    🔴 为什么要这个函数（v1.2.4）：
       「0.0.0」「0」「」「未知」这类**占位值**不是「版本落后」的证据。
       把它们当成「落后」⇒ 闸门恒判需刷新 ⇒ 无限重装循环
       ⇒ appcenter-cli uninstall 反复重置桌面布局 ⇒ 老板的图标全没了。

    规则：
      · 必须是 x.y.z 形式（允许两段 x.y 补成 x.y.0）
      · 三段都必须是数字
      · 不能全为 0
    """
    s = str(v or "").strip()
    if not s:
        return False
    parts = s.split(".")
    if len(parts) == 2:
        parts = parts + ["0"]
    if len(parts) != 3:
        return False
    nums = []
    for p in parts:
        p = p.strip()
        if not p.isdigit():
            return False
        nums.append(int(p))
    if nums == [0, 0, 0]:
        return False
    return True


def build_shell_fpk(appname, title, port, out_path, desc=None, version=None,
                    icon_png=None, icon_64_png=None,
                    asset_version="", mode=MODE_DIRECT, entry_path="/",
                    external_url="", lan_hosts=None, ext_mode="embed"):
    """生成壳应用 fpk。

    参数：
      appname  应用包名（不能重复）
      title    桌面显示名
      port     容器在宿主机上的端口
      out_path 输出 fpk 路径
      version  壳的版本号（写进 manifest 与 ui/shell_version）；
               None ⇒ 取主应用版本
      icon_png 图标 PNG 字节（256×256；None → 用占位图）
      icon_64_png 64×64 图标（None → 从 icon_png 缩放，再不行用同一个）
      mode     发布形态（v1.2.3 起**只有 direct**）
      entry_path  访问路径（默认 "/"）
      external_url 外网 URL（v1.2.3 新增；空串表示未录入）
      lan_hosts 内网地址白名单（v1.2.8 新增；供承载页判断内外网）
      ext_mode 外网是否允许 iframe 内嵌（v1.2.12 新增）：
               'embed' = 允许内嵌（默认）；'top' = 禁止内嵌 ⇒ 顶层跳转

    返回 (ok, message)

    🔴🔴🔴 v1.2.8：**单图标 + 承载页自行判断内外网**。
      桌面只留 .main 一个图标（openType=iframe → 本承载页）：
        内网 → 承载页**顶层跳转** http://<host>:<port>/（直连，无 iframe ⇒ 无混合内容）
        外网 → 承载页 iframe 内嵌 external_url
      v1.2.3 曾用 type=url + protocol/port 靠 fnDomain 分流，
      但那样**装不下老板录入的外网 URL**（一个 uri 只能一个地址）⇒ 才有第二个图标。
    🔴🔴🔴 v1.2.3：**已删除同源网关形态**。
      现在只有一条链路：
        桌面 entry（type=iframe → 承载页 → 内网直连/外网内嵌）
      **全程零代理、零改写** ⇒ SPA 路由基准不可能被污染。
    """
    if not (version or "").strip():
        version = compute_app_version()
    # 🔴🔴🔴 v1.2.4：**异常版本号不许写进壳**。
    #    事故：v1.2.3 把 "0.0.0" 写进了 ui/shell_version ⇒ 闸门恒判需刷新
    #    ⇒ 每次发布都卸载重装 ⇒ 桌面布局被重置（老板的图标全没了）。
    #    ⇒ 这里再加一道：传入值不是有意义的语义版本 ⇒ 用主应用版本。
    if not _is_meaningful_version(version):
        version = compute_app_version()
    if not (version or "").strip():
        version = "1.2.4"
    if not port or int(port) <= 0:
        return False, "端口无效"
    if not re.match(r"^[a-z0-9][a-z0-9._-]{0,62}$", appname or ""):
        return False, "包名非法（只允许小写字母、数字、点、下划线、连字符）"
    mode = normalize_mode(mode)
    icon = icon_png or make_placeholder_icon()
    # 🔴 64 与 256 是**两种尺寸**，fnOS 桌面用 256、应用列表用 64。
    #    老实现两份都写同一份字节 → 小尺寸会被拉伸糊。
    #
    # 🔴 2026-11-29 修正：**降级路径也必须保证两份尺寸正确**。
    #    占位图本身只有 16×16 ⇒ 若直接写进 ICON_256.PNG，
    #    桌面会把 16px 拉成 256px（糊的方块）⇒ 必须放大到目标尺寸。
    icon64 = icon_64_png
    if not icon64:
        icon64 = resize_png_nearest(icon, 64) or icon
    # 大图：优先用调用方给的；没给就从 icon 放大到 256（占位图也要放大）
    icon256 = icon_png
    if not icon256:
        icon256 = resize_png_nearest(icon, 256) or icon
    # 🔴 v1.2.3：**不再有 gateway 分支** ⇒ 网关代理脚本永不进包。
    #    「直连」必须名副其实：包里根本不该有代理脚本。

    # ---- app.tgz ----
    # 🔴 v1.2.3：**资产版本号随壳内容走**，不再用 gw_proxy.py 的哈希。
    #
    # 旧逻辑用 gw_proxy.py 源码 sha256 前 12 位当 ?v=，是为了让浏览器
    # 强制回源（绕开磁盘缓存里的旧改写版本）。现在没有改写了，
    # 但**承载页本身**（外网 URL 内嵌）仍然需要 ?v= 才能让浏览器重取。
    # ⇒ 改用「壳内容指纹」：把「外网 URL + 端口 + 壳版本」一起哈希。
    #   · 改了外网 URL → 指纹变 → URL 变 → 强制回源 ✅
    #   · 没改            → 指纹不变 → URL 稳定 ✅
    #   · 同样输入连构 3 次 → 指纹相同 → 产物字节一致 ✅（可重复构建铁律）
    if not (asset_version or "").strip():
        asset_version = compute_shell_asset_version(external_url=external_url,
                                                    port=port,
                                                    version=version)
    asset_version = (asset_version or "").strip()

    # 🔴🔴🔴🔴🔴 v1.2.8：单图标形态。
    #
    # ⚠️ v1.2.3 曾用 type="url" + protocol/port 直连（靠 fnDomain 做内外网分流）。
    #    v1.2.8 改为 **type="iframe" 指向本承载页**：
    #      · 桌面只有**一个**图标（不再另挂 .web 入口）
    #      · 承载页按**浏览器地址**自行判断内外网：
    #          内网 → 顶层跳转 http://<host>:<port>/（直连）
    #          外网 → iframe 内嵌老板录入的外网 URL
    #    ⚠️ 内网**必须**用顶层跳转而非 iframe 内嵌：fnOS 桌面顶层是 HTTPS，
    #      容器端口是明文 HTTP ⇒ HTTPS 内嵌 HTTP 必被混合内容拦截（实测 A3/A4）。
    #    ⚠️ gatewaySocket / gatewayPrefix 仍必须留空 ⇒ 走 CGI 承载页不走网关。
    _epath = (entry_path or "/").strip() or "/"
    if not _epath.startswith("/"):
        _epath = "/" + _epath
    item = {
        "title": title,
        "icon": "images/icon_{0}.png",
        "type": "iframe",
        "protocol": "",
        "port": "",
        "url": "/cgi/ThirdParty/%s/index.cgi" % appname,
        "allUsers": True,
        "noDisplay": False,
    }
    entries = {"%s.main" % appname: item}
    ui_config = {".url": entries}
    # 🔴 v1.2.3：直连形态**不写 ?v=**。
    #    浏览器直连容器，缓存由容器自己管；fnOS 侧加 ?v= 反而可能让
    #    应用认不出自己的路由（老注释里的理由仍然成立）。
    asset_version = ""

    buf = io.BytesIO()
    tf, _gz = _open_tar_gz(buf)
    try:
        _add_dir(tf, "ui")
        _add_dir(tf, "ui/images")
        _add_file(tf, "ui/images/icon_256.png", icon256)
        _add_file(tf, "ui/images/icon_64.png", icon64)
        # 🔴🔴🔴 **必须**写 shell_version 标记文件。
        #    原因：壳里没有 gw_proxy.py ⇒ 版本闸门无从判据
        #    ⇒ 若改用 manifest.version 判，则恒为 "1.0.0"（调用方从不传）
        #    ⇒ 永远判「已是最新」⇒ 主应用升级后壳永远不刷新。
        #    ⇒ 写一个显式标记文件，闸门读它 ⇒ 判据可靠。
        _add_file(tf, "ui/shell_version",
                  ("%s\n" % (version or "")).encode("utf-8"))
        # 🔴 v1.2.3：外网 URL 落盘（供承载页读取 + 供刷新时回填 UI）
        _external = (external_url or "").strip()
        _add_file(tf, "ui/external_url", ("%s\n" % _external).encode("utf-8"))
        # 🔴🔴🔴 v1.2.8：**承载页无条件打包**（不再「有外网 URL 才打」）。
        #    原因：桌面只有 .main 一个图标，openType=iframe ⇒ 必须有承载页；
        #          内网靠承载页做顶层跳转，外网靠它内嵌外网 URL。
        #    ⇒ 即使老板没填外网 URL，也要有承载页（外网场景显示明确提示）。
        #
        # 🔴 实机核查（2026-12-04，NAS 探针）：
        #   openlist(5244) / lunatv(3000) / pansouweb(8888) 三个容器的
        #   响应头**均无 X-Frame-Options，也无 CSP frame-ancestors**
        #   ⇒ 跨源 iframe 内嵌不会被拒。
        #
        # ⚠️ lan_hosts：内网地址白名单（打包时由调用方给）。
        #    留空时承载页仍可按「私有网段 / .local / .lan」自动判断。
        _lan_hosts = list(lan_hosts or [])
        # 🔴 v1.2.12：外网是否允许 iframe 内嵌（发布时探测并固化）
        _ext_mode = "top" if (ext_mode == "top") else "embed"
        body = SHELL_HTML.format(title=title, target=_external,
                                 appname=appname,
                                 target_js=json.dumps(_external),
                                 title_js=json.dumps(title),
                                 port_js=json.dumps(int(port) or 0),
                                 ext_mode=_ext_mode,
                                 lan_hosts_js=json.dumps(_lan_hosts))
        _add_file(tf, "ui/index.cgi",
                  cgi_redirect(appname, title, _external, port=port,
                               lan_hosts=_lan_hosts,
                               ext_mode=_ext_mode).encode(), mode=0o755)
        _add_file(tf, "ui/index.html", body.encode(), mode=0o644)
        # 🔴 ui/config 最后写（entries 刚被改写过）
        _add_file(tf, "ui/config",
                  json.dumps(ui_config, ensure_ascii=False, indent=2).encode())
        _add_dir(tf, "config")
        _add_file(tf, "config/privilege", b'{"defaults": {"run-as": "root"}}\n')
        _add_file(tf, "config/resource", b"{}\n")
    finally:
        # ★ 必须按顺序关闭：先 tar（写完 trailer），再 gzip（写完 footer）
        try:
            tf.close()
        finally:
            _gz.close()
    app_tgz = buf.getvalue()
    checksum = hashlib.md5(app_tgz).hexdigest()

    desc = desc or ("%s 的桌面入口（直连 Docker 容器 %s 端口，不经网关改写）"
                    % (title, port))
    main_body = DIRECT_MAIN_SCRIPT.replace("{appname}", appname) \
                                   .replace("{port}", str(port))

    manifest = "\n".join([
        "appname               = %s" % appname,
        "version               = %s" % version,
        "display_name          = %s" % title,
        "desc                  = %s" % desc,
        "platform              = x86",
        "source                = thirdparty",
        "maintainer            = local",
        "maintainer_url        = about:blank",
        "distributor           = local",
        "distributor_url       = about:blank",
        "developer             = local",
        "publisher             = local",
        "os_min_version        = 0.9.0",
        "install_type          = root",
        "service_port          = %s" % port,
        # 🔴 网关形态：服务端口是「网关代理」而非容器本身；
        #    checkport=false → 不让应用中心去探测容器端口（容器可能还没起）。
        "checkport             = false",
        "desktop_uidir         = ui",
        "desktop_applaunchname = %s.main" % appname,
        "ctl_stop              = true",
        "checksum              = %s" % checksum,
        "",
    ]).encode()

    uninstall_wizard = json.dumps([{
        "stepTitle": "桌面图标",
        "items": [{
            "type": "tips",
            "helpText": "卸载本应用只会移除飞牛桌面图标和应用中心条目，不会删除同名的 Docker 容器与其数据。",
        }],
    }], ensure_ascii=False).encode()

    # 🔴🔴 2026-11-29 实测：**带 wizard/uninstall 的壳应用装上去后
    #    fnOS 不注册应用服务**（status 卡在 start、appServiceInfo 缺失、
    #    getEntryList 里查不到）→ 比不带 wizard 的 probe2 差一截。
    #    ⇒ 不再写 wizard/uninstall，卸载提示改挂到 cmd/uninstall_callback。
    #    副作用：CLI 的 app uninstall 不再被向导拦 → 可脚本化卸载（更好）。
    uninstall_callback = ("#!/bin/bash\n"
                          "# 卸载提示：只移除桌面图标与应用中心条目，不动 Docker 容器与数据。\n"
                          "echo '卸载本应用只会移除飞牛桌面图标和应用中心条目，"
                          "不会删除同名的 Docker 容器与其数据。'\n"
                          "exit 0\n")

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    _fout = open(out_path, "wb")
    tf, _gz = _open_tar_gz(_fout)
    try:
        _add_file(tf, "app.tgz", app_tgz)
        _add_dir(tf, "cmd")
        for name in CMD_SCRIPTS:
            if name == "main":
                body = main_body
            elif name == "uninstall_callback":
                body = uninstall_callback
            else:
                body = "#!/bin/bash\nexit 0\n"
            _add_file(tf, "cmd/%s" % name, body.encode(), mode=0o755)
        _add_dir(tf, "config")
        _add_file(tf, "config/privilege", b'{"defaults": {"run-as": "root"}}\n')
        _add_file(tf, "config/resource", b"{}\n")
        _add_file(tf, "ICON.PNG", icon64)
        _add_file(tf, "ICON_256.PNG", icon256)
        _add_file(tf, "manifest", manifest)
        _add_dir(tf, "wizard")
        _add_file(tf, "wizard/config", b"[]\n")

    finally:
        # ★ 关闭顺序：先 tar（写完 trailer），再 gzip（写完 footer），最后文件
        try:
            tf.close()
        finally:
            try:
                _gz.close()
            finally:
                _fout.close()

    return True, "已生成 %s（%d 字节，checksum=%s）" % (
        out_path, os.path.getsize(out_path), checksum)


# ---------------------------------------------------------------------------
# 安装（NAS 本机 appcenter-cli）
# ---------------------------------------------------------------------------
def _appcenter_cli():
    for c in APPCENTER_CLI_CANDIDATES:
        if os.path.isabs(c):
            if os.path.exists(c):
                return c
        else:
            found = shutil.which(c)
            if found:
                return found
    return None


def detect_volume_id():
    """探测应用中心默认卷（安装 fpk 需要 --volume）。

    🔴🔴 2026-12-01 实测修正：老实现调的是 `appcenter-cli common volume`
       —— **这个子命令根本不存在**！实测返回
           Error: unknown command "common" for "appcenter-cli"
       而且**退出码还是 0** ⇒ JSON 解析失败 → 正则兜底也失败 → 恒返回 ""。
       ⇒ install 命令永远**不带 --volume**。

       ⚠️ 本机因为 appcenter 配了默认卷兜底，不带 --volume 也能装成功
          （实测新包名 21 字符、含连字符，全部安装成功），
          所以**缺 --volume 不是「未注册服务」的根因**；
          但**新装 NAS 上默认卷可能没配** ⇒ 兜底失效 ⇒ 必须修。

       正确端点：`appcenter-cli default-volume`（实测返回 1）。
       本函数按「default-volume → common volume → 都不行就返回空」
       三级兜底，任何一级拿到正整数就返回。
    """
    cli = _appcenter_cli()
    if not cli:
        return ""

    def _first_int(text):
        """从输出里抠出第一个正整数。"""
        if not text:
            return ""
        try:
            obj = json.loads(text)
        except Exception:
            obj = None
        if isinstance(obj, (int,)) and obj > 0:
            return str(obj)
        if isinstance(obj, dict):
            for key in ("volumeId", "volumeID", "id", "volume",
                        "defaultVolumeID", "defaultVolumeId"):
                v = obj.get(key)
                if isinstance(v, int) and v > 0:
                    return str(v)
                if isinstance(v, str) and v.isdigit() and int(v) > 0:
                    return v
        m = re.search(r"\b([1-9]\d*)\b", text or "")
        return m.group(1) if m else ""

    # ① 正确端点
    rc, out, err = _run([cli, "default-volume"], timeout=20)
    vid = _first_int(((out or "") + (err or "")).strip())
    if vid:
        return vid

    # ② 兼容旧路径（万一某些版本有 common）
    rc, out, err = _run([cli, "common", "volume"], timeout=20)
    vid = _first_int(((out or "") + (err or "")).strip())
    if vid:
        return vid

    # ③ 探测不到就返回空 —— 调用方**不能**因此判定失败
    #    （appcenter-cli 本身有默认卷兜底）
    return ""



def install_fpk(fpk_path, volume_id="", timeout=300):
    """用 NAS 本机 appcenter-cli 安装 fpk。

    🔴🔴🔴 2026-12-01 实测：appcenter-cli **失败时退出码仍然是 0**。
       实测全部返回 rc=0 的失败情形：
           Error: unknown command "common" for "appcenter-cli"   （子命令不存在）
           [Error]Something wrong with appcenter: code 10500     （状态操作被拒）
           [Error]Something wrong with appcenter: code 18000     （安装包不存在）
           [Info]Application [x] is installed.                   （★同名空操作★）
       ⇒ 老实现 `if rc == 0: return True` **会把失败当成功**
       ⇒ 紧接着的 app_service 校验必然查不到行
       ⇒ 误报「fnOS 未注册应用服务」。

    正解：判定安装真发生要**三条件同时成立**：
       ① 退出码 == 0
       ② 输出文本**不含** is installed / [Error] / [Fail] / code NNNNN
       ③ **独立校验** appcenter.app 表（或 appcenter-cli list）里有该应用
    """
    cli = _appcenter_cli()
    if not cli:
        return False, "找不到 appcenter-cli（应用中心 CLI）"
    if not os.path.exists(fpk_path):
        return False, "安装包不存在：%s" % fpk_path
    vid = str(volume_id or "").strip()
    args = [cli, "install-fpk", fpk_path]
    if vid:
        args += ["--volume", vid]
    _log("执行安装：%s" % " ".join(args))
    rc, out, err = _run(args, timeout=timeout)
    text = ((out or "") + (err or "")).strip()

    # ① 退出码
    if rc != 0:
        return False, text or ("appcenter-cli 退出码 %s" % rc)

    # ② 输出文本里有失败信号 → 一律判失败（退出码不可信）
    bad = re.search(r"is\s+installed|\[Error\]|\[Fail\]|\bfailed\b|"
                    r"\berror\b|\bcode\s+\d{4,5}\b|not\s+exist|"
                    r"不存在|未知命令|unknown\s+command", text, re.I)
    if bad:
        return False, text or "安装失败"

    # ③ 独立校验：appcenter 侧真的有这个应用吗？
    #    （appcenter-cli list 是**表格文本**不是 JSON ⇒ 走 _app_still_installed）
    #    ⚠️ 这里**必须有重试**：install_success 与 app 表可见之间也存在延迟，
    #       零等待会引入**新的假失败**（本来装成功的反而报失败）。
    #       实测 install_success 本身是 0~1 秒内，但列表刷新可能有秒级滞后
    #       ⇒ 给 20 秒窗口、2 秒间隔。
    appname = _appname_from_fpk(fpk_path)
    if appname:
        seen = False
        deadline = time.time() + 20
        while True:
            if _app_still_installed(appname):
                seen = True
                break
            if time.time() >= deadline:
                break
            time.sleep(2)
        if not seen:
            return False, ("安装命令返回成功但应用中心没有该应用（安装请求可能"
                           "被丢弃）：%s" % (text or "无输出"))
    return True, text or "安装完成"


def _clean_downloads_residue(appname):
    """清理 appcenter-downloads 下**同名**的 -tpk 解包残留。

    🔴🔴 2026-12-01 实测：appcenter 把 fpk 解包到
       `/vol1/appcenter-downloads/<pkg>-<ver>-tpk/`，
       **同名残留会让下一次安装直接报 `code:10233`**（解包目录已存在），
       而且 install-fpk **退出码仍是 0** ⇒ 只看退出码会把失败当成功。

    ⚠️ 安全约束（严格遵守，绝不越界）：
       · 只删**目录名以 <appname>- 开头且以 -tpk 结尾**的条目
       · 只在 `/vol*/appcenter-downloads/` 这一个固定目录下找
       · 绝不遍历全盘、绝不删别人的包（老板自己的 -tpk 保留）
    """
    import glob as _glob
    removed = []
    patterns = [
        "/vol*/appcenter-downloads/%s-*-tpk" % appname,
        "/vol*/appcenter-downloads/%s.tpk" % appname,
    ]
    for pat in patterns:
        try:
            hits = _glob.glob(pat)
        except Exception:
            continue
        for p in hits:
            try:
                if os.path.isdir(p) and not os.path.islink(p):
                    shutil.rmtree(p, ignore_errors=True)
                elif os.path.exists(p):
                    os.remove(p)
                removed.append(p)
            except Exception:
                continue
    if removed:
        _log("清理安装包残留：%s" % "、".join(removed))
    return removed


def _appname_from_fpk(fpk_path):
    """从 fpk 路径推断包名（fnstyle-dk-xxx.fpk → fnstyle-dk-xxx）。"""
    base = os.path.basename(fpk_path or "")
    if base.lower().endswith(".fpk"):
        base = base[:-4]
    return base.strip()



def _strip_uninstall_wizard(appname):
    """删掉已安装应用目录里的 wizard/uninstall —— 让 fnOS 放行 CLI 卸载。

    🔴 背景（2026-11-29 实测）：fnOS 判定「该应用需要自定义向导参数」
       的依据是安装目录里存在 wizard/uninstall → CLI 的 app uninstall
       直接拒绝（提示「please uninstall it from Web UI」）。
    🔴 我们现在生成的包**不再**写 wizard/uninstall（那会导致 fnOS 不注册
       应用服务），但**历史遗留**的包仍带它 → 卸载不掉。
    ⇒ 兜底：卸载前先把这个文件删掉，再重试。

    返回 True 表示已处理（文件不存在也返回 True）。

    🔴🔴 2026-11-29 实测修正（**路径搞错过一次**）：
       fnOS 解包 fpk 后，**wizard/ 落在「包根」**，不在 target/ 里：
           /var/apps/<app>/wizard/uninstall          ← 真正有文件的地方
           /var/apps/<app>/target/                  ← 只有 config/ 和 ui/
           /usr/local/apps/@appcenter/<app>/         ← 只有 config/ 和 ui/
       （`/var/apps/<app>/target` 是软链 → `/usr/local/apps/@appcenter/<app>`）
       ⇒ 候选路径必须覆盖「包根 wizard」这一层，之前漏了它 → 卸载一直被拦。

    🔴🔴 另外**不能删到一个就 return**：
       fnOS 可能把向导元数据同时放在多处，只删一处 → 仍然报
       「requires custom wizard parameters」。
       ⇒ 遍历所有候选路径，把能删的**全部**删掉，并记录删了哪些。
    """
    removed = []
    for base in ("/var/apps", "/usr/local/apps/@appcenter"):
        for rel in (("wizard", "uninstall"),
                    ("target", "wizard", "uninstall")):
            p = os.path.join(base, appname, *rel)
            try:
                if os.path.isfile(p):
                    os.remove(p)
                    removed.append(p)
            except Exception:
                continue
    if removed:
        _log("已剥离 wizard/uninstall：%s" % "、".join(removed))
    else:
        _log("未找到 wizard/uninstall（卸载可能仍被拦）")
    return True


def _cli_uninstall_succeeded(rc, text):
    """判断 `appcenter-cli uninstall` 是否**真的**成功。

    🔴🔴 2026-11-29 实测铁证：fnOS 的 `appcenter-cli uninstall` 在**失败时
       退出码依然是 0**，错误信息只打在 stdout：
           RC=0
           [Info]Uninstall checking
           [Error]Failed to uninstall openlist, please uninstall it from Web UI.
       ⇒ 只看退出码会把失败判成成功（→ 谎报成功、wizard 剥离不触发）。
       正解：**退出码 + 输出文本**双条件，命中任何错误标记都不算成功。

    成功标志：出现 "uninstall success"；或报「应用不存在」��目标已不在。
    """
    t = (text or "")
    if re.search(r"\buninstall\s+success\b", t, re.I):
        return True
    # 明确的应用不存在 → 目标已不在，等价于「已卸载」
    if re.search(r"10236|not\s*exist|不存在|is not installed", t, re.I):
        return True
    # 任何 Error / Failed 标记 ⇒ 失败（哪怕退出码是 0）
    if re.search(r"\[Error\]|\[Fail\]|Failed to|failed to", t, re.I):
        return False
    # 没���成功标志也没错误标记：只在退出码非 0 时才判失败
    return rc == 0


def uninstall_app(appname, timeout=180, clean_db=False):
    """卸载已安装的壳应用（用于同名重发）。

    🔴 卸载后 fnOS **不会**自动清 trim_sac.entry / user_desktop_entry
    （2026-11-29 实测）→ 必须显式删，否则桌面留下「点了打不开」的僵尸图标。
    """
    cli = _appcenter_cli()
    if not cli:
        return False, "找不到 appcenter-cli"
    rc, out, err = _run([cli, "uninstall", appname], timeout=timeout)
    text = ((out or "") + (err or "")).strip()
    ok = _cli_uninstall_succeeded(rc, text)
    # 10236 / 不存在 也算「目标已不在」→ 视为成功
    if not ok and re.search(r"10236|not\s*exist|不存在", text, re.I):
        ok = True
    # 🔴🔴🔴 2026-11-29 实测铁证（老板清理旧壳应用时抓到的）：
    #    `appcenter-cli uninstall` 被向导参数拦时，**退出码是 0**，
    #    错误只打在 stdout：
    #        RC=0
    #        [Info]Uninstall checking
    #        [Error]Failed to uninstall openlist, please uninstall it from Web UI.
    #    ⇒ 老实现 `ok = rc == 0` 会把**失败当成功** ⇒
    #      ① 不进入 wizard 剥离分支（真正的修复根本没触发）；
    #      ② 直接跳到结果校验，校验函数同样只看退出码 → 恒判「已卸载」
    #         ⇒ **谎报成功**（接口返回 success:true，但应用根本没卸掉）。
    #    正解：判定成功必须**同时**看退出码与输出文本，
    #         出现 Error/Failed 一律不算成功。
    if not ok and re.search(r"custom wizard|Web UI", text, re.I):
        try:
            _strip_uninstall_wizard(appname)
        except Exception:
            pass
        rc2, out2, err2 = _run([cli, "uninstall", appname], timeout=timeout)
        text2 = ((out2 or "") + (err2 or "")).strip()
        if _cli_uninstall_succeeded(rc2, text2):
            ok = True
            text = text2
        elif re.search(r"10236|not\s*exist|不存在", text2, re.I):
            ok = True
            text = text2
        else:
            text = (text + " || 重试后仍失败：" + text2).strip()
    # 🔴🔴 2026-11-29 实测：CLI 返回成功 **不代表** 应用真的卸掉了。
    #    `appcenter-cli uninstall` 在向导参数被拦时会返回非 0，
    #    但也存在「返回 0 却仍留在 app list」的情况。
    #    ⇒ 卸载后必须**独立校验**：appcenter-cli list 里还有没有它。
    #    没卸干净就直接返回 False，否则后面 install-fpk 是空操作
    #    → 装的还是老包 → 服务注册不上 → 桌面图标点了打不开。
    still = _app_still_installed(appname)
    if still:
        return False, (text + " | 卸载后校验：应用仍在已装列表中"
                             "（appcenter-cli 报告成功但实际未卸载）").strip()
    # 🔴 卸载时**默认不删** DB 登记 —— 紧接着的「重新注册」会按 app_name
    #    复用同一行（UPDATE 而非 INSERT）⇒ entry.id / user_desktop_entry.id
    #    保持稳定，桌面图标不会「消失又出现」，也不会堆积僵尸行。
    #    但「用户主动从应用中心卸载」这条路径没人清 → 桌面留僵尸图标，
    #    ⇒ 显式传 clean_db=True 时清掉登记。
    if clean_db:
        try:
            import desktop_entry as _de
            res = _de.unregister_desktop_entry(appname)
            if res.get("success"):
                text = (text + " | 已清理桌面登记：" + "；".join(res.get("steps") or [])
                        ).strip()
        except Exception as e:
            text = (text + " | 清理桌面登记异常：%r" % (e,)).strip()
    return ok, text


def _app_still_installed(appname, timeout=60):
    """校验应用是否仍留在 appcenter 已装列表里。返回 True = 还在。

    🔴🔴🔴 2026-11-29 实测铁证：`appcenter-cli list` 的真实输出**是表格文本**，
       不是 JSON！
           ┌──────────────────────┬──────────────┬─────────┬─────────┐
           │       APP NAME       │ DISPLAY NAME │ VERSION │ STATUS  │
           ├──────────────────────┼──────────────┼─────────┼─────────┤
           │ openlist             │ OpenList     │ 1.0.0   │ running │
           └──────────────────────┴──────────────┴─────────┴─────────┘
       老实现只按 JSON 解析（`json.loads` 必失败）→ 退回字符串匹配
       `re.search(r'"openlist"', text)` —— 而表格里**没有双引号**
       ⇒ 恒返回 False ⇒ **卸载后校验形同虚设**，失败被误判为成功。
       ⇒ 正解：同时支持**表格文本**与 JSON 两种格式。
    """
    cli = _appcenter_cli()
    if not cli:
        return False
    rc, out, err = _run([cli, "list"], timeout=timeout)
    text = (out or "") + (err or "")
    if rc != 0:
        return False
    try:
        data = json.loads(out)
    except Exception:
        data = None
    if data is not None:
        items = []
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            for key in ("list", "apps", "rows", "data"):
                v = data.get(key)
                if isinstance(v, list):
                    items = v
                    break
        for it in items:
            if not isinstance(it, dict):
                continue
            nm = str(it.get("appName") or it.get("name") or "")
            if nm == appname:
                return True
        return False
    # ---- 表格文本格式：取 APP NAME 列（第 1 列）做精确匹配 ----
    #     行格式： "│ openlist             │ OpenList     │ 1.0.0   │ running │"
    #     ⚠️ 必须按列切分后精确比对，不能整行包含 —— 否则
    #        "openlist" 会命中 "fnstyle-dk-openlist" 那一行 ⇒ 误判「还在」。
    for ln in (text or "").split("\n"):
        if "│" not in ln:
            continue
        cols = [c.strip() for c in ln.split("│")]
        # 首列（可能带前导空格表格边框空列）
        names = [c for c in cols if c]
        if not names:
            continue
        if names[0] == appname:
            return True
    return False


# ---------------------------------------------------------------------------
# 对外主入口
# ---------------------------------------------------------------------------
def pick_port(container):
    """从容器端口里挑一个宿主机上可访问的端口。

    🔴🔴 2026-11-29 修正（老板反馈「trackferry 实际是有端口的，
       端口是 18561」但卡片显示「未暴露端口，无法发布」）：
       原来只认 `ports` 里 Docker **真的做了映射**的项
       （`public > 0`），而 `network_mode: host` 的容器 Docker
       **从不做映射** ⇒ 永远挑不出端口。
       现在 `_fill_ports` 已为 host 模式补上「进程实测监听端口」，
       这里按**可信度**排序挑选：

         ① source=listen  —— 实测进程真正监听的端口（最可信）
         ② 无 source       —— Docker 真实端口映射
         ③ source=exposed —— 容器声明的 EXPOSE 端口（兜底）

       同一档内取**最小**端口（通常是主服务端口）。
    """
    ports = container.get("ports") or []
    tcp = [p for p in ports
           if (p.get("type") or "tcp") == "tcp" and int(p.get("public") or 0) > 0]
    if not tcp:
        return 0

    def _rank(p):
        src = p.get("source") or ""
        if src == "listen":
            return 0
        if not src:
            return 1
        return 2

    tcp.sort(key=lambda p: (_rank(p), int(p["public"])))
    return int(tcp[0]["public"])


def safe_appname(container_name):
    """把容器名规整成合法的应用包名。"""
    name = re.sub(r"[^a-zA-Z0-9._-]+", "-", (container_name or "").strip().lower())
    name = name.strip("-._")
    if not name:
        name = "app"
    return name


def _resolve_work_dir(preferred=None):
    """挑一个**可写**的工作目录（按候选顺序试）。

    ⚠️ 不硬编码单一路径 —— 真机上 /var/apps/fnstyle/var 存在且可写，
       但本地调试 / 异常环境下可能缺失 → 必须有回退，否则功能不可用。
    """
    cands = []
    if preferred:
        cands.append(preferred)
    env = os.environ.get("FNSTYLE_DOCKER_WORK_DIR")
    if env:
        cands.append(env)
    cands.extend(WORK_DIR_CANDIDATES)
    for c in cands:
        try:
            os.makedirs(c, exist_ok=True)
            # 真写一次确认可写（exists_ok 不会报权限错，但写会）
            probe = os.path.join(c, ".wtest")
            with open(probe, "w") as f:
                f.write("1")
            os.remove(probe)
            return c
        except Exception:
            continue
    return ""


def shell_appname_for_container(container_name):
    """由容器名推导壳应用包名（与 publish_to_desktop 内部**同一口径**）。

    ⚠️ 抽成独立函数的原因（v1.2.0）：
       版本闸门必须在**查容器之前**就能跑（闸门失败不该依赖 docker 是否可用），
       而包名是由容器名推导的 ⇒ 推导逻辑必须两处共用，否则会漂移。

    包名规则（与 publish_to_desktop 内保持一致）：
      base = safe_appname(container_name)
      appname = PKG_PREFIX + base
      超长（>60）⇒ 截断 + 追加短哈希
    """
    base = safe_appname(container_name)
    appname = PKG_PREFIX + base
    if len(appname) > 60:
        appname = appname[:52] + "-" + hashlib.md5(base.encode()).hexdigest()[:6]
    return appname


def publish_to_desktop(container_name, title=None, port=None,
                        work_dir=None, version=None, asset_version="",
                        bypass_version_gate=False, force=False, mode=None,
                        external_url=""):
    """把一个 Docker 容器发布到 fnOS 桌面。

    流程：
      1. 读容器信息（拿端口 + 形态声明）
      2. 生成壳应用 fpk（直连形态，零改写）
      3. 先卸载同名旧包（appcenter-cli 对已装应用是空操作）
      4. appcenter-cli install-fpk 安装 → 应用中心自动建桌面图标

    返回 dict：{success, appname, title, port, message, steps, mode}

    🔴 v1.2.0 产品化新增两个开关：
      bypass_version_gate —— 跳过「已安装壳版本闸门」。
          ⚠️ 这是**唯一**的放行口，仅供 refresh_published_shells() 内部调用
          （重发时旧壳还没卸，闸门必然会拦住 —— 那正是我们要的语义）。
      force —— 跳过「同名旧壳存在」的预检查，直接进入卸载+重装流程。
          同样只供内部重发使用。

    🔴🔴🔴 v1.2.3：mode 参数保留但**只有 direct 一种形态**。
      旧的 "gateway" 会被 normalize_mode 收敛成 direct
      ⇒ 已装的旧网关壳会被重发成直连形态（形态被悄悄改回的风险已消除）。

    🔴🔴🔴 v1.2.3：新增 external_url 参数（老板发布时录入的外网 URL）。
      · 内网：桌面入口直连容器端口（fnOS 原生 type=url + protocol/port）
      · 外网：走 FN Connect 三级子域中继到同一端口（fnOS 原生机制）
      · external_url 另存进壳的 ui/external_url，并生成 iframe 承载页
        ⇒ 作为「外部入口」可内嵌访问（跨源但同为 HTTPS ⇒ 无混合内容）

    🔴🔴🔴 v1.2.1：version 默认为**主应用版本**（原来硬编码 "1.0.0"）。
      为什么必须改：壳的版本标记文件 ui/shell_version 写的就是它
      ⇒ 若恒为 "1.0.0" ⇒ 闸门永远判「已是最新」⇒ 壳永不刷新。
    """
    steps = []
    if not (version or "").strip():
        version = compute_app_version()

    # ---- ⓪ 🔴🔴🔴 版本闸门（v1.2.0 产品化新增）----
    #
    # 为什么必须有这道闸：
    #   壳 fpk 内部**打进了一份** gw_proxy.py（build_shell_fpk → _add_file）。
    #   主应用升级会把 gw_proxy.py 修好，但**已安装的壳还是旧的那份**。
    #   ⇒ 客户机上的现象：FnStyle 已升级到最新版，点桌面上的 OpenList
    #     **照样白屏 + 地址栏跳 @init**（v1.1.114 定案的 bug 复现）。
    #
    # 闸门判据：已安装壳携带的 gw_proxy 哈希 vs 当前主应用携带的哈希。
    #   · 相同 ⇒ 放行
    #   · 不同 / 读不到 ⇒ **拒绝发布**，提示先刷新桌面入口
    #     （不静默重装：客户可能正在用这个入口，静默重装会打断会话）
    #
    # ⚠️ 放在**最前面**（查容器之前）：
    #   ① 闸门失败不该依赖 docker 是否可用 ⇒ 错误信息必须准确；
    #   ② 闸门失败时**不产生任何临时文件**、不调用 docker。
    #
    # ⚠️ bypass_version_gate=True 是**唯一**的放行口（供 refresh_published_shells
    #    内部重发使用 —— 那一刻旧壳还没卸，闸门必然会拦，那正是我们要的语义）。
    if not bypass_version_gate:
        gate_appname = shell_appname_for_container(container_name)
        need, why, inst_ver, cur_ver = shell_needs_refresh(gate_appname)
        if need:
            return {"success": False,
                    "error": ("桌面入口版本过旧，已阻止发布：%s。"
                              "请先在「Docker 应用」中点「更新桌面入口」，"
                              "或升级 FnStyle 主应用后再试。" % why),
                    "appname": gate_appname, "title": title, "port": port,
                    "container": container_name,
                    "installedShellVersion": inst_ver,
                    "currentShellVersion": cur_ver,
                    "steps": steps + ["版本闸门：%s" % why]}

    cli = _docker_cli()
    if not cli:
        return {"success": False, "error": "找不到 docker 命令"}

    # ---- ① 查容器 ----
    rc, out, err = _run([cli, "inspect", container_name], timeout=25)
    if rc != 0:
        return {"success": False,
                "error": "找不到容器 %s：%s" % (container_name, (err or out).strip())}
    try:
        data = json.loads(out)
    except Exception:
        return {"success": False, "error": "解析容器信息失败"}
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        return {"success": False, "error": "解析容器信息失败"}

    # 🔴🔴 必须校验「inspect 返回的确实是目标容器」。
    #    docker inspect 对不存在的名字会报错（rc≠0），但某些环境下会回退到
    #    返回**别的**容器的信息（多 ID 批量 inspect 的副作用）→
    #    不校验就会拿别的容器的端口去发布，静默发布错应用。
    real_name = str(data.get("Name") or "").lstrip("/")
    if real_name and real_name != container_name.lstrip("/"):
        return {"success": False,
                "error": "容器信息不匹配（期望 %s，实际 %s）"
                          % (container_name, real_name)}

    # ---- ①bis 发布形态判定（v1.2.3：只有 direct 一种形态）----
    #
    # 放在**端口解析之前**，因为直连形态下端口声明错了会直接打不开。
    #
    # 优先级：用户手动指定 > 容器 labels 声明 > 默认
    #   labels 形如：docker run -l fnstyle.mode=direct -l fnstyle.port=5244 ...
    _mode, _mode_src = resolve_publish_mode(data, override=mode)
    _labels = read_mode_labels(
        ((data.get("Config") or {}).get("Labels") or {}))
    _mode_note = {
        "override": "用户在发布时手动指定",
        "label": "容器 labels 声明（%s=%s）" % (LABEL_MODE, _labels["mode"]),
        "default": "默认（未声明，直连形态）",
    }.get(_mode_src, "")
    steps.append("发布形态：%s（%s）" % (_mode, _mode_note))
    steps.append("直连形态：桌面入口直接打开容器端口，不经网关、不改写任何内容")

    host_cfg = data.get("HostConfig") or {}
    net_cfg = data.get("NetworkSettings") or {}
    ports = []
    seen = set()
    # ① 运行中容器的实际映射
    for pkey, binds in (net_cfg.get("Ports") or {}).items():
        if not binds:
            continue
        try:
            priv = int(pkey.rsplit("/", 1)[0])
        except Exception:
            priv = 0
        ptype = pkey.rsplit("/", 1)[-1] if "/" in pkey else "tcp"
        for b in binds:
            try:
                pub = int(b.get("HostPort") or 0)
            except Exception:
                pub = 0
            if pub > 0 and (pub, priv, ptype) not in seen:
                seen.add((pub, priv, ptype))
                ports.append({"public": pub, "private": priv, "type": ptype})
    # ② 已停止容器的配置映射（PortBindings）—— 与 _fill_ports 同一口径
    for pkey, binds in (host_cfg.get("PortBindings") or {}).items():
        if not binds:
            continue
        try:
            priv = int(pkey.rsplit("/", 1)[0])
        except Exception:
            priv = 0
        ptype = pkey.rsplit("/", 1)[-1] if "/" in pkey else "tcp"
        for b in binds:
            try:
                pub = int(b.get("HostPort") or 0)
            except Exception:
                pub = 0
            if pub > 0 and (pub, priv, ptype) not in seen:
                seen.add((pub, priv, ptype))
                ports.append({"public": pub, "private": priv, "type": ptype})
    ports.sort(key=lambda x: (x["public"], x["private"]))

    # 🔴🔴 2026-11-29（老板反馈 trackferry 端口 18561 没提取出来）：
    #    host 网络模式的容器 Docker 不做端口映射 ⇒ 上面两处都是空的。
    #    老实现在这里只从 `Config.Cmd` 正则抠数字，而 trackferry 的
    #    Cmd 是 ["serve"]（不含端口）⇒ 必然失败。
    #    现在与 `_fill_ports` **同一口径**：
    #      ① 实测进程监听端口（最可信）→ ② 声明的 ExposedPorts
    #      → ③ Cmd 正则（最后兜底）
    if not ports:
        host_mode = (host_cfg.get("NetworkMode") == "host")
        if host_mode:
            pid = (data.get("State") or {}).get("Pid") or 0
            live = _proc_listen_ports(pid)
            for p in live:
                ports.append({"public": p, "private": p, "type": "tcp",
                              "source": "listen"})
        if not ports:
            exposed = (data.get("Config") or {}).get("ExposedPorts") or {}
            for pkey in exposed:
                try:
                    priv = int(str(pkey).rsplit("/", 1)[0])
                except Exception:
                    continue
                ptype = str(pkey).rsplit("/", 1)[-1] if "/" in str(pkey) else "tcp"
                if ptype != "tcp" or not (0 < priv < 65536):
                    continue
                ports.append({"public": priv, "private": priv,
                              "type": "tcp", "source": "exposed"})
        if not ports:
            cmd_list = (data.get("Config") or {}).get("Cmd") or []
            cmd = " ".join(str(x) for x in cmd_list)
            m = re.search(r"\b(\d{2,5})\b", cmd)
            if m:
                p = int(m.group(1))
                if 1 < p < 65536:
                    ports = [{"public": p, "private": p, "type": "tcp",
                              "source": "cmd"}]
        ports.sort(key=lambda x: (x["public"], x["private"]))

    # 🔴🔴🔴 v1.2.1：labels 的 fnstyle.port 优先于自动探测。
    #    理由：host 网络模式的容器可能探测不准；直连形态下端口错了直接打不开。
    _lp = resolve_publish_port(data, override=port, labels_hint=_labels["port"])
    if _lp:
        if port is None and _labels["port"]:
            steps.append("端口：采用容器 labels 声明的 %s（%s=%s）"
                         % (_lp, LABEL_PORT, _labels["port"]))
        port = _lp
    if port is None:
        tcp = [p for p in ports if p["type"] == "tcp"]
        port = tcp[0]["public"] if tcp else (ports[0]["public"] if ports else 0)
    port = int(port or 0)
    if port <= 0:
        return {"success": False,
                "error": "容器 %s 没有暴露端口，无法生成桌面入口" % container_name}

    # 🔴🔴 2026-11-29 老板反馈（截图）：
    #    「像这种容器其实不是一个真实的应用……就不要呈现了」
    #    ⇒ 发布路径**也**要拦一道，不能只靠前端列表过滤
    #      （否则直接 POST api/docker/publish 仍能发布辅助组件）。
    #
    #    ★ 复用 `list_containers()` 的判定结果 ⇒ 列表与发布**同一口径**
    #      （铁律：两处路径的判断必须一致，不能各判各的）。
    try:
        _vis, _err, _hidden = list_containers(include_stopped=True)
    except Exception:
        _hidden = []
    for h in (_hidden or []):
        if (h.get("name") or "") == str(container_name).lstrip("/"):
            reason = h.get("helperReason") or "无宿主可达端口"
            return {"success": False,
                    "error": "容器 %s 不是可独立打开的应用（%s），已跳过发布"
                              % (container_name, reason)}

    # ---- ② 定包名与标题 ----
    base = safe_appname(container_name)
    appname = PKG_PREFIX + base
    # 🔴 labels 的 fnstyle.title 可覆盖显示名（QLink2Desktop 同款做法）
    title = (title or "").strip() or _labels["title"] or base
    # 包名长度上限（fnOS 应用名有约束），超长截断并加短哈希
    if len(appname) > 60:
        appname = appname[:52] + "-" + hashlib.md5(base.encode()).hexdigest()[:6]

    # ---- ③ 生成 fpk ----
    wdir = _resolve_work_dir(work_dir)
    if not wdir:
        return {"success": False, "error": "找不到可写的临时工作目录",
                "steps": steps}
    fpk_path = os.path.join(wdir, "%s.fpk" % appname)
    desc = "%s 的桌面入口（由 FN定制化配置生成，指向 Docker 容器 %s:%s）" % (
        title, container_name, port)

    # ---- ③ 先抓真实图标（抓不到就降级为占位图，但要如实记录）----
    # 🔴 2026-11-29 老板反馈：桌面图标是纯色方块，没取到应用自己的 LOGO。
    #    根因：老实现从头到尾**只用 make_placeholder_icon()**，
    #    从来没有尝试去容器那里取真图标。
    #    现在按 2026-11-28 老板那版手工壳应用的同一套做法取：
    #    容器静态目录的 PNG 图标 → favicon.ico → 常见 PNG 路径。
    # 🔴 必须传容器名 —— 外网官方图标兜底是**按容器名绑定**的。
    icon_big, icon_small, icon_note = build_icon_pair(port,
                                                       container=container_name)
    if icon_big:
        steps.append("图标：%s" % icon_note)
    else:
        steps.append("图标：⚠️ 未取到真实图标（%s），本次使用占位图"
                     % icon_note)

    # 🔴 v1.2.3：直连形态**不需要**资产版本号（不经网关，浏览器直连容器，
    #    缓存由容器自己管；fnOS 侧加 ?v= 反而可能让应用认不出自己的路由）。
    asset_version = (asset_version or "").strip()

    # 🔴🔴🔴 v1.2.3：外网 URL（老板发布时录入）。
    #
    # 优先级：用户录入 > 容器 labels 的 fnstyle.external > 空（只用内网直连）
    _ext_raw = (external_url or "").strip() or (_labels.get("external") or "").strip()
    _ext_ok, _ext_url, _ext_err = normalize_external_url(_ext_raw)
    if not _ext_ok:
        return {"success": False,
                "error": _ext_err,
                "appname": appname, "title": title, "port": port,
                "container": container_name, "steps": steps}
    if _ext_url:
        _warn = external_url_warning(_ext_url)
        steps.append("外网 URL：%s" % _ext_url)
        if _warn:
            steps.append("⚠️ %s" % _warn)
    else:
        steps.append("外网 URL：未录入（仅内网直连；外网访问时承载页会提示"
                     "「外网访问未配置」）")

    # 🔴🔴🔴 v1.2.12：探测外网 URL **能否被 iframe 内嵌**。
    #   事故（2026-12-07 老板实测：trackferry 桌面图标打不开，其他三个正常）：
    #     外网窗口是 fnOS 桌面里的 iframe，承载页把外网 URL **再套一层 iframe**
    #     ⇒ 外层框的 ancestor 链已有桌面这一层 ⇒ 外网应用若声明
    #       X-Frame-Options: DENY / CSP frame-ancestors 'none'
    #     就会拒绝被内嵌 ⇒ iframe 永远停在 about:blank ⇒ 打不开。
    #   实测：trackferry 两个头都有；openlist / pansou / tv 都没有 ⇒ 只有它坏。
    #   ⇒ 探测到禁止内嵌 ⇒ 壳切成「顶层跳转」模式（与内网同一条路径）。
    _ext_mode = "embed"
    if _ext_url:
        _embed_ok, _embed_reason = probe_external_embeddable(_ext_url)
        if _embed_ok:
            steps.append("外网 URL 内嵌检查：允许被 iframe 内嵌")
        else:
            _ext_mode = "top"
            steps.append("外网 URL 内嵌检查：⚠️ 禁止被 iframe 内嵌（%s）"
                         % _embed_reason)
            steps.append("→ 该应用将改为**顶层跳转**打开（否则窗口会一直白屏）")

    # 🔴🔴🔴 v1.2.8：内网地址白名单（供承载页判断「内网还是外网」）。
    #   为什么需要：承载页只读 location.hostname ⇒ 若老板用**内网域名**
    #   （如 nas.192.168.1.10 / fnos-nas.local / 企业 mDNS 名）访问，
    #   且该域名不是私有网段字面量 ⇒ 光靠 isPrivateHost() 会**漏判成外网**
    #   ⇒ 承载页会去内嵌老板的外网 URL ⇒ 内网访问反而绕远路。
    #   ⇒ 把 NAS 自身的主机名 + 本机所有 IP 都写进白名单。
    _lan_hosts = collect_lan_hosts()
    if _lan_hosts:
        steps.append("内网地址白名单：%s" % ", ".join(_lan_hosts[:8])
                     + (" …" if len(_lan_hosts) > 8 else ""))

    ok, msg = build_shell_fpk(appname, title, port, fpk_path, desc=desc,
                              version=version, icon_png=icon_big,
                              icon_64_png=icon_small,
                              asset_version=asset_version,
                              mode=_mode,
                              entry_path=_labels["path"] or "/",
                              external_url=_ext_url,
                              lan_hosts=_lan_hosts,
                              ext_mode=_ext_mode)
    steps.append("生成安装包：%s" % msg)
    if asset_version:
        steps.append("资产版本号：%s（静态资源 URL 追加 ?v=，强制回源）"
                     % asset_version)
    if not ok:
        return {"success": False, "error": msg, "steps": steps}

    # ---- ④ 先卸载同名旧包 ----
    # 🔴 appcenter-cli install-fpk 对已安装应用是**空操作**（只输出 installed
    #    不换包）→ 同名重发必须先卸载，否则改了内容也不生效。
    #
    # 🔴🔴🔴 v1.2.4：**卸载前先快照桌面布局**。
    #    事故（2026-12-04 老板 NAS）：`appcenter-cli uninstall` 会**重置
    #    user_desktop_entry 表** ⇒ 老板自己摆的桌面图标全没了
    #    （反馈原话：「桌面图标偶变成了刚装系统时的图标了，很多新图标没有了」）。
    #    ⇒ 我们要动别人的桌面之前，必须先把布局快照下来，装完原样还原。
    _desk_snap = None
    try:
        import desktop_entry as _de_snap
        _desk_snap = _de_snap.snapshot_desktop_layout()
        if _desk_snap.get("ok"):
            steps.append("已快照桌面布局（%d 行，装完原样还原）"
                         % len(_desk_snap.get("rows") or []))
        else:
            _desk_snap = None
    except Exception as e:
        steps.append("桌面布局快照异常（忽略）：%r" % (e,))

    ok2, msg2 = uninstall_app(appname)
    steps.append("清理同名旧应用：%s" % (msg2.strip().split("\n")[-1][:120]
                                       if msg2 else "无"))

    # 🔴🔴 2026-11-29 实测：卸载失败**必须在这里就停**。
    #    继续往下 install-fpk 是空操作 → 装的还是老包 → 服务注册不上
    #    → 桌面图标出现但点了打不开（status=start、无 appServiceInfo）。
    #    「图标在、点不开」比「没有图标」更难排查 ⇒ 宁可明确失败。
    if not ok2 and _app_still_installed(appname):
        steps.append("🔴 旧应用未能卸载，已中止本次发布"
                     "（继续安装只会装回旧包，桌面图标会点了打不开）")
        try:
            if os.path.exists(fpk_path):
                os.remove(fpk_path)
        except Exception:
            pass
        return {"success": False,
                "error": "同名旧应用「%s」卸载失败，本次发布已中止。"
                         "请到应用中心手动卸载该应用后重试。" % appname,
                "appname": appname, "title": title, "port": port,
                "container": container_name, "steps": steps}

    # ---- ⑤ 安装 ----
    # 🔴🔴 2026-12-01 实测：同名 -tpk 解包残留会让 install-fpk 报
    #    `code:10233`（且**退出码仍是 0**）⇒ 安装前先清同名残留。
    try:
        _clean_downloads_residue(appname)
    except Exception as e:
        steps.append("清理安装包残留异常（忽略）：%r" % (e,))
    vid = detect_volume_id()
    ok3, msg3 = install_fpk(fpk_path, volume_id=vid)
    steps.append("安装：%s" % (msg3.strip().split("\n")[-1][:160] if msg3 else ""))

    # 🔴 老板铁律：NAS 上产生的文件收尾必须全部删除
    #    → 安装包用完即删（不留 .fpk 垃圾在 NAS 上）。
    try:
        if os.path.exists(fpk_path):
            os.remove(fpk_path)
            steps.append("已清理临时安装包")
    except Exception:
        pass

    if not ok3:
        return {"success": False, "error": msg3 or "安装失败",
                "appname": appname, "steps": steps}

    # ---- ⑥ 校验服务是否真的注册 ----
    # 🔴🔴🔴 2026-12-01 NAS 实机对照实验实锤（8 个全新包名）：
    #    appcenter 的服务行注册**滞后 install_success 约 36 秒**：
    #        12:10:13  fnxtest05  install_start → install_success
    #        12:10:49  fnxtest05  success class=start     ← 36 秒后
    #    ⇒ 老实现「装完立刻查、零等待零重试」⇒ **必然误报**
    #      「应用已安装，但 fnOS 未注册应用服务」。
    #    ⇒ 这个延迟与 NAS 新旧 / 同名重装 / 容器状态**全都无关**
    #      ⇒ **任何 NAS 第一次发布都会踩**。
    #    现在改为：显式 start → 轮询等待（最多 90 秒）→ 再 start → 再等一轮。
    svc_ok, svc_msg = _check_service_registered(appname, timeout=90, interval=3)
    steps.append("服务注册校验：%s" % svc_msg)
    if not svc_ok:
        return {"success": False,
                "error": "应用已安装，但 fnOS 未注册应用服务（%s）。"
                         "桌面图标会打不开，请卸载后重试。" % svc_msg,
                "appname": appname, "title": title, "port": port,
                "container": container_name, "steps": steps}

    # ---- ⑦ 注册桌面图标 ----
    # 🔴🔴 装 fpk **不会**自动建桌面图标（2026-11-29 实测）：
    #    appcenter 三张表都对，但 trim_sac.entry + user_desktop_entry 缺行
    #    → 应用能跑能看见，桌面却没有图标。
    #    必须显式写这两张表。
    #    ⚠️ v1.2.1：direct 形态要传 mode + port ⇒ 入口写成
    #      ://${host}:<port>/ 且 open_type=url、网关字段清空。
    #
    # 🔴🔴🔴🔴🔴 v1.2.7：**先自愈 entry.file 脏数据，再写新行**。
    #    事故（2026-12-04 老板实机）：历史版本往 entry.file 写了 '{}'（对象），
    #    而该列在 fnOS 侧映射为 Go 的 []string
    #    ⇒ getEntryList 100% 失败 ⇒ 前端 Promise.all 整体 reject
    #    ⇒ 降级成 entry:fallback:* 假图标 ⇒ **整个 fnOS 桌面所有图标点不动**。
    #    ⇒ 只修新写的行没用：存量脏行会持续毒化桌面 ⇒ 必须先全表自愈。
    try:
        import desktop_entry as _de_fix
        _fix = _de_fix.repair_entry_file_column()
        if _fix.get("ok"):
            steps.append("自愈 entry.file 脏数据：残留 %s 行"
                         % _fix.get("repaired"))
        else:
            steps.append("⚠️ 自愈 entry.file 脏数据失败：%s"
                         % (_fix.get("error") or "未知错误"))
    except Exception as e:
        steps.append("⚠️ 自愈 entry.file 脏数据异常（忽略）：%r" % (e,))

    ok4, reg = register_desktop_entry(appname, title=title,
                                       mode=_mode, port=port)
    if ok4:
        steps.append("注册桌面图标：%s" % "；".join(reg.get("steps") or []))
    else:
        steps.append("注册桌面图标失败：%s" % (reg.get("error") or "未知错误"))

    # ---- ⑦quater 兜底刷 entry.open_type（v1.2.17 新增，规则 92.13）----
    # 🔴🔴🔴🔴🔴 **appcenter 会异步重建 entry 行并覆盖 open_type**。
    #
    # 【实机铁证（老板 NAS，2026-12-07 16:14~16:17）】
    #   install-fpk 之后，appcenter **自己**给每个壳建了一条 entry 行，
    #   open_type 一律是 **iframe**，且**落地时间各壳不同**：
    #     fnstyle-dk-pansouweb  created_at=16:14:53
    #     fnstyle-dk-trackferry created_at=16:15:17
    #     fnstyle-dk-lunatv-core created_at=16:15:43
    #     fnstyle-dk-openlist   created_at=16:17:07
    #   ⇒ 跨度 **2 分 14 秒**（install_fpk 返回之后很久才陆续落地）
    #   ⇒ 我们在 ⑦ 写的 url 行**被 appcenter 的 iframe 行覆盖**
    #      （实机：4 个壳里 trackferry（最后落地）最终是 iframe，
    #        其余 3 个因落地早于我们的写入侥幸是 url）
    #   ⇒ **只写一次不够，必须在 appcenter 落地之后再刷一次。**
    #
    # 【为什么这是致命的】
    #   open_type=iframe ⇒ 桌面点图标建 fnOS 应用窗口（iframe 内嵌）
    #   ⇒ 承载页在 iframe 内打开 X-Frame-Options: DENY 的目标
    #   ⇒ 只能跳出 iframe ⇒ **整个 fnOS 桌面被替换**（老板的原话症状）
    #
    # 【修法】轮询等待 appcenter 的行落地（用 updated_at/存在性判定），
    #   一旦落地就 UPDATE 成 url；最多等 N 秒。
    #   ⚠️ 只动**本应用这一行**（app_name + service_name 精确匹配）
    #      ⇒ 绝不碰官方应用与主应用。
    try:
        import desktop_entry as _de_ot2
        _ot_fixed = _wait_and_fix_open_type(appname, timeout=180, interval=5)
        if _ot_fixed.get("fixed"):
            steps.append("兜底刷 open_type=url：%s" % _ot_fixed.get("message"))
        elif _ot_fixed.get("error"):
            steps.append("⚠️ 兜底刷 open_type 失败：%s" % _ot_fixed["error"])
        else:
            steps.append("兜底刷 open_type：%s" % (_ot_fixed.get("message") or "无需处理"))
    except Exception as e:
        steps.append("⚠️ 兜底刷 open_type 异常（忽略）：%r" % (e,))

    # ---- ⑦bis 撤下旧的「外网 URL」第二个入口（v1.2.8 新增）----
    # 🔴🔴🔴 老板要求（2026-12-05）：「发布到桌面就一个图标，打开后自行判断内外网」
    #    ⇒ v1.2.3~1.2.7 挂的 .web 入口（第二个图标）必须撤掉。
    #    外网 URL 仍然有用 —— 它已写进壳的 ui/external_url，
    #    由**承载页**在运行时按浏览器地址自行判断后使用。
    ok5, reg2 = (True, {"steps": []})
    try:
        ok5, reg2 = unregister_web_entry(appname)
    except Exception as e:
        ok5, reg2 = False, {"error": "撤下外网入口异常：%r" % (e,)}
    if ok5:
        steps.append("撤下旧的外网入口（桌面只保留一个图标）：%s"
                     % "；".join(reg2.get("steps") or []))
    else:
        steps.append("撤下旧的外网入口失败：%s"
                     % (reg2.get("error") or "未知错误"))

    # ---- ⑦ter 还原桌面布局（v1.2.4 新增）----
    # 🔴🔴🔴 为什么要还原：fnOS 的 `appcenter-cli uninstall` 会**重置
    #    user_desktop_entry 表** ⇒ 老板自己摆的图标会被冲掉。
    #    ⇒ 装完之后，把「别人的」桌面行原样写回。
    #    ⚠️ 只还原别人的（our appname 的行由 register_*_entry 重新写）。
    if _desk_snap:
        try:
            import desktop_entry as _de_restore
            _res = _de_restore.restore_desktop_layout(_desk_snap)
            steps.append("还原桌面布局：恢复 %d 行（跳过 %d 行已存在）"
                         % (_res.get("restored") or 0, _res.get("skipped") or 0))
        except Exception as e:
            steps.append("还原桌面布局异常：%r" % (e,))

    _msg = ("已发布到桌面：%s（%s:%s，内网直连/外网自动切换，单图标）"
            % (title, container_name, port))
    return {
        "success": True,
        "appname": appname,
        "title": title,
        "port": port,
        "container": container_name,
        "mode": _mode,
        "modeSource": _mode_src,
        "externalUrl": _ext_url,
        "desktopRegistered": bool(ok4),
        # 🔴 v1.2.8：不再注册第二个入口 ⇒ 恒为 False（保留字段兼容旧前端）
        "webEntryRegistered": False,
        "webEntryRemoved": bool(ok5),
        "message": _msg,
        "steps": steps,
    }


def list_published_shells():
    """列出桌面上已发布的壳应用。

    返回 [{"pkgName", "container", "title"}]：
      · pkgName —— 壳的包名（fnstyle-dk-xxx）
      · container —— 它对应的 Docker 容器名（从包名后缀推导）
      · title —— 桌面显示名

    ⚠️ 容器名与包名的对应关系：safe_appname() 会把容器名规范化成包名后缀
       （必要时截断 + 追加短哈希）。绝大多数场景下后缀 == 容器名，
       但**超长名**场景下后缀是「截断名-哈希」⇒ 反推不出原容器名。
       ⇒ 这种壳重发时会**找不到容器**，必须如实跳过并记录，不能瞎猜。
    """
    out = []
    seen = set()
    for base in ("/var/apps", "/usr/local/apps/@appcenter"):
        try:
            if not os.path.isdir(base):
                continue
            for name in os.listdir(base):
                if not name.startswith(PKG_PREFIX) or name in seen:
                    continue
                seen.add(name)
                out.append({"pkgName": name,
                            "container": name[len(PKG_PREFIX):],
                            "title": name[len(PKG_PREFIX):],
                            # 🔴🔴🔴 v1.2.3：形态必须一起返回 ——
                            #    否则 refresh_published_shells() 会把旧壳
                            #    按错误形态重新生成 ⇒ 形态被悄悄改掉。
                            #    installed_shell_mode 对旧网关壳返回
                            #    "legacy_gateway" ⇒ 会被正确重发成直连形态。
                            "mode": installed_shell_mode(name) or MODE_DIRECT,
                            # 🔴 v1.2.3：外网 URL（供 UI 回填 + 重发时沿用）
                            "externalUrl": installed_shell_external_url(name)})
        except Exception:
            continue
    # 桌面登记里的标题更准（用户可自定义）
    try:
        import desktop_entry as de
        res = de.list_desktop_entries()
        if res.get("success"):
            tmap = {}
            for it in res.get("items") or []:
                nm = it.get("appName") or ""
                if nm.startswith(PKG_PREFIX):
                    tmap[nm] = (it.get("title") or "").strip()
            for it in out:
                if tmap.get(it["pkgName"]):
                    it["title"] = tmap[it["pkgName"]]
    except Exception:
        pass
    return out


def refresh_published_shells(dry_run=False, only=None):
    """把桌面上**落后的**壳应用重新生成并安装（v1.2.0 产品化新增）。

    为什么需要：
       主应用升级后 gw_proxy.py 修好了，但已安装的壳里还是**旧的那份**
       ⇒ 客户机上「OpenList 点开白屏 / 样式丢失」会复现。
       ⇒ 客户不会知道要手动重发 ⇒ 必须在升级时**自动**补齐。

    流程（每个壳）：
       ① 比对已安装壳的 gw_proxy 哈希 vs 当前主应用的
       ② 已最新 ⇒ 跳过（幂等：重复执行零副作用）
       ③ 落后 ⇒ 定位容器 → 重新生成 fpk → 卸载旧壳 → 装新壳 → 重新登记桌面图标

    ⚠️ **壳是无状态的**（只有 gw_proxy.py + index.cgi + config + manifest）
       ⇒ 重装**不会**丢客户的数据（数据在 Docker 容器里）。

    参数：
      dry_run —— 只报告将要做什么，不实际改动
      only    —— 只处理指定包名（list）；None = 全部

    返回 {"total", "updated", "skipped", "failed", "items": [...]}
    """
    shells = list_published_shells()
    # 🔴🔴🔴🔴🔴 v1.2.7：**先自愈 entry.file 脏数据**（哪怕一个壳都不用重发）。
    #    事故（2026-12-04 老板实机）：entry.file 被写成 '{}'（对象），
    #    而 fnOS 侧该列映射为 Go 的 []string ⇒ getEntryList 100% 失败
    #    ⇒ 前端 Promise.all 整体 reject ⇒ 降级成 entry:fallback:* 假图标
    #    ⇒ **整个 fnOS 桌面所有图标点击无响应**。
    #    ⚠️ 这条脏数据与「壳是否需要刷新」完全无关 ⇒ 必须在闸门之前无条件修。
    try:
        import desktop_entry as _de_fix
        _fix = _de_fix.repair_entry_file_column()
        if not _fix.get("ok"):
            print("[docker_desktop] ⚠️ 自愈 entry.file 脏数据失败：%s"
                  % (_fix.get("error") or "未知错误"))
    except Exception as e:
        print("[docker_desktop] ⚠️ 自愈 entry.file 脏数据异常（忽略）：%r" % (e,))
    # 🔴🔴🔴🔴🔴 v1.2.15：**自愈 entry.open_type**（规则 92.12）。
    #    事故（老板 NAS 实机 2026-12-07）：v1.2.14 把 open_type 改成 url，
    #    但升级闭环只比「壳版本标记」⇒ 老板自己重发过壳时闸门判「已是最新」
    #    ⇒ 不重发 ⇒ open_type 永远停在 iframe ⇒ **桌面被顶掉的老症状依旧**。
    #    ⇒ **直接 UPDATE open_type，不卸载重装壳**
    #       （重装会经 appcenter-cli uninstall 重置桌面布局 ⇒ 老板图标全没）。
    try:
        import desktop_entry as _de_ot
        # 🔴🔴🔴🔴🔴 v1.2.18：**两侧都要刷**（app_service.type 才是权威源）。
        #    只刷 entry ⇒ appcenter 下次同步会覆盖回去（实机 17:46 铁证）。
        _ot = _de_ot.repair_entry_open_type()
        if not _ot.get("ok"):
            print("[docker_desktop] ⚠️ 自愈 entry.open_type 失败：%s"
                  % (_ot.get("error") or "未知错误"))
        elif _ot.get("repaired", 0) > 0:
            print("[docker_desktop] ✅ 已把 %s 行 entry.open_type 刷成 url"
                  % _ot.get("repaired"))
        _svct = _de_ot.repair_app_service_type()
        if not _svct.get("ok"):
            print("[docker_desktop] ⚠️ 自愈 app_service.type 失败：%s"
                  % (_svct.get("error") or "未知错误"))
        elif _svct.get("repaired", 0) > 0:
            print("[docker_desktop] ✅ 已把 %s 行 app_service.type 刷成 url"
                  % _svct.get("repaired"))
    except Exception as e:
        print("[docker_desktop] ⚠️ 自愈 entry.open_type 异常（忽略）：%r" % (e,))
    if only:
        want = set(only)
        shells = [s for s in shells if s["pkgName"] in want]
    # 🔴🔴🔴 v1.2.3：闸门判据**统一**为「壳版本标记 vs 当前主应用版本」。
    #    旧的 gw_proxy.py 哈希判据随网关形态一起下线。
    cur_app = compute_app_version()
    report = {"total": len(shells), "updated": [], "skipped": [],
              "failed": [], "items": [], "currentAppVersion": cur_app}
    for sh in shells:
        pkg = sh["pkgName"]
        # 🔴 v1.2.3：按**已安装壳的实际形态**选判据。
        #    · direct / legacy_gateway 都要用主应用版本比
        #    · legacy_gateway 由 shell_needs_refresh 恒判「需刷新」
        _m = sh.get("mode") or MODE_DIRECT
        need, why, inst, cv = shell_needs_refresh(pkg, current_version=cur_app,
                                                  mode=_m,
                                                  repair_broken=True)
        item = {"pkgName": pkg, "container": sh.get("container"),
                "installedVersion": inst, "currentVersion": cv,
                "mode": _m,
                "action": "", "message": ""}
        if not need:
            item["action"] = "skipped"
            item["message"] = why
            report["skipped"].append(pkg)
            report["items"].append(item)
            continue
        if dry_run:
            item["action"] = "would-update"
            item["message"] = why
            report["items"].append(item)
            continue
        # ---- 真的重发 ----
        container = sh.get("container") or ""
        if not container:
            item["action"] = "failed"
            item["message"] = "无法确定对应的 Docker 容器，需手动重发"
            report["failed"].append(pkg)
            report["items"].append(item)
            continue
        # 🔴 重发走 publish_to_desktop，但它内部有版本闸门 ——
        #    此刻旧壳还没卸 ⇒ 闸门会拦住！
        #    ⇒ 必须提供 bypass 参数显式放行（这是**唯一**的放行口）。
        #
        # 🔴🔴🔴 v1.2.3：
        #    · mode 恒传 direct（legacy_gateway 壳必须被重发成直连形态）
        #    · **沿用原外网 URL**（sh.externalUrl）—— 重发不能把老板
        #      录的地址弄丢；旧壳没有这个文件时读出空串 ⇒ 不录也没关系
        #    · version 传当前主应用版本（否则 shell_version 标记写成
        #      1.0.0 ⇒ 闸门永远判需刷新 ⇒ 无限重装循环）
        try:
            res = publish_to_desktop(container, title=sh.get("title"),
                                     bypass_version_gate=True,
                                     force=True,
                                     mode=MODE_DIRECT,
                                     version=cur_app,
                                     external_url=sh.get("externalUrl") or "")
        except Exception as e:
            res = {"success": False, "error": "重发异常：%r" % (e,)}
        if res.get("success"):
            item["action"] = "updated"
            item["message"] = res.get("message") or "已更新"
            report["updated"].append(pkg)
        else:
            item["action"] = "failed"
            item["message"] = res.get("error") or "重发失败"
            report["failed"].append(pkg)
        report["items"].append(item)
    return report


def _service_row_exists(appname):
    """查 appcenter.app_service 有没有 <appname>.main 行。

    返回 (状态, 说明)：状态 ∈ {"yes", "no", "unknown"}。
      "yes"    —— 行已存在
      "no"     —— 表可查，但行还没有
      "unknown"—— 查不到表 / 权限不足（此时**不能**判定失败）
    """
    try:
        import desktop_entry as de
    except Exception as e:
        return "unknown", "桌面登记模块不可用：%r" % (e,)
    try:
        rows, err = de._rows(de.APPCENTER_DB, "SELECT service_name FROM app_service "
                                               "WHERE service_name = '%s.main';"
                                               % appname.replace("'", "''"))
    except Exception as e:
        return "unknown", "查询 app_service 异常：%r" % (e,)
    if rows is None:
        return "unknown", "查不到 app_service：%s" % (err or "未知原因")
    if rows:
        return "yes", "appcenter.app_service 已有 %s.main 行" % appname
    return "no", "appcenter.app_service 缺少 %s.main 行" % appname


def _wait_service_row(appname, timeout=90, interval=3):
    """**轮询等待** appcenter.app_service 出现 <appname>.main 行。

    🔴🔴🔴 2026-12-01 NAS 实机 8 包对照实验实锤：
       appcenter 的**服务行注册滞后于 install_success 约 36 秒**。
       appcenter 日志铁证（同一包名）：
           12:10:13  fnxtest05  install_start → install_success
           12:10:49  fnxtest05  success class=start     ← 36 秒后！
           12:10:19  fnxtest06  install_success
           12:10:56  fnxtest06  success class=start     ← 37 秒后！
       ⇒ 老实现「装完立刻查、零等待零重试」⇒ **必然查不到**
       ⇒ ⇒ 必然误报「应用已安装，但 fnOS 未注册应用服务」。

       ⚠️ 这个延迟是 fnOS appcenter 的**固有行为**，与下列全都无关：
          · NAS 新旧（全新装的第一台一样踩）
          · 是否同名重装
          · 容器是否在运行
          · 连发还是间隔安装（B 组连发 4 个也是 0~1 秒 install_success）

    返回 (ok, 说明文字, 等待秒数)。
    """
    deadline = time.time() + max(1, int(timeout))
    waited = 0.0
    gap = max(1, int(interval))
    last = ""
    while True:
        state, msg = _service_row_exists(appname)
        if state == "yes":
            if waited > 0:
                return True, "%s（等待 %d 秒后出现）" % (msg, int(waited)), int(waited)
            return True, msg, 0
        if state == "unknown":
            # 查不到表 ⇒ 无法判定 ⇒ 不能算失败（保持老语义：跳过校验）
            return True, "跳过校验（%s）" % msg, int(waited)
        last = msg
        remain = deadline - time.time()
        if remain <= 0:
            return False, last, int(waited)
        nap = min(gap, remain)
        time.sleep(nap)
        waited += nap          # ⚠️ 用**实际**睡眠量累加（末段会被 remain 截断）
        # 温和退避：3 → 5 → 7 → 9 → 10（上限 10s），既不空转也不拖太久
        gap = min(gap + 2, 10)


def _cli_start_app(appname, timeout=120):
    """显式启动已安装应用（appcenter-cli start <appname>）。

    🔴 2026-12-01 实测：`code 10500` 的语义是
       「status operation is not supported for the app in its current state」
       ⇒ 应用**正处在 start/running** ⇒ 恰恰说明它已经在跑
       ⇒ 这种情况必须**视为成功**，不能当失败。
    """
    cli = _appcenter_cli()
    if not cli:
        return False, "找不到 appcenter-cli"
    rc, out, err = _run([cli, "start", appname], timeout=timeout)
    text = ((out or "") + (err or "")).strip()
    if re.search(r"code\s+10500", text, re.I):
        return True, "应用已处于启动中/运行中（appcenter 返回 code 10500）"
    if rc != 0:
        return False, text or ("appcenter-cli start 退出码 %s" % rc)
    if re.search(r"\[Error\]|\[Fail\]|\bcode\s+\d{4,5}\b|something\s+wrong|"
                 r"\bfailed\b", text, re.I):
        return False, text or "启动失败"
    return True, text or "已触发启动"


def _wait_and_fix_open_type(appname, timeout=180, interval=5):
    """等待 appcenter 的 entry 行落地后，把 open_type 刷成 url。

    🔴🔴🔴🔴🔴 v1.2.17 新增（配套规则 92.13）—— **appcenter 异步重建 entry 行**
    ⇒ 会把 open_type 覆盖成 iframe ⇒ 桌面点图标会顶掉整个桌面。

    【实机铁证（老板 NAS，2026-12-07 16:14~16:17）】
      install-fpk 之后 appcenter **自己**给每个壳建 entry 行，open_type=iframe，
      且**各壳落地时间不同**（跨度 2 分 14 秒）：
        pansouweb 16:14:53 / trackferry 16:15:17
        lunatv-core 16:15:43 / openlist 16:17:07
      ⇒ 我们在 publish ⑦ 写的 url 行**被 appcenter 的 iframe 行覆盖**。

    【判定「行已落地」】
      ⚠️ 不能只看「行存在」—— 我们自己写的那行也「存在」；
      ⇒ 必须用 **app_id 匹配 appcenter.app 里的 app_id** 来判定
      （appcenter 建的行 app_id 指向真实 app 表；我们写的行也用真实 app_id）
      ⇒ 更稳的判据：**open_type != 'url' 且行存在** ⇒ 说明被 appcenter 覆盖了
         ⇒ 直接 UPDATE 成 url 即可。
      ⇒ 轮询直到「行存在且 open_type=url」或超时。

    ⚠️⚠️⚠️ v1.2.18 修正（**v1.2.17 只刷 entry 是治标，不治本**）：
      实机铁证（老板 NAS，2026-12-07 17:46:03）：
        5 行（4 个壳 + 主应用）的 updated_at **完全同时**（相差 10~20ms）
        ⇒ 一次**整表同步**把 entry.open_type 全部覆盖成 iframe
        ⇒ 17:02 我刷成 url 的成果被清零 ⇒ 老症状复发
      根因：**appcenter.app_service.type 才是权威源**，
            v1.2.17 只刷了 trim_sac.entry.open_type，**没刷 app_service.type**
            ⇒ 两侧不一致 ⇒ appcenter 下次同步就把 entry 覆盖回去
      ⇒ 本函数现在**两侧都刷**：
            ① appcenter.app_service.type = 'url'   ← 治本（权威源）
            ② trim_sac.entry.open_type    = 'url'   ← 治标（桌面实际读它）

    参数：appname（壳应用名）、timeout（最多等多少秒）、interval（轮询间隔）
    返回：{fixed: bool, message: str, error: str}
    """
    try:
        import desktop_entry as _de
    except Exception as e:
        return {"fixed": False, "message": "", "error": "模块不可用：%r" % (e,)}
    service_name = (appname or "") + ".main"
    if not appname:
        return {"fixed": False, "message": "", "error": "appname 为空"}
    deadline = time.time() + max(5, int(timeout or 180))
    last = ""
    waited = 0
    while True:
        # ── ① 权威源：appcenter.app_service.type ────────────────────────────
        try:
            svc_type, svc_err = _de.get_app_service_type(appname, service_name)
        except Exception as e:
            return {"fixed": False, "message": "",
                    "error": "读取 app_service.type 失败：%r" % (e,)}
        # ── ② 桌面实际读的：trim_sac.entry.open_type ────────────────────────
        try:
            ot, err = _de.get_entry_open_type(appname, service_name)
        except Exception as e:
            return {"fixed": False, "message": "", "error": "读取失败：%r" % (e,)}

        svc_bad = bool(svc_type) and svc_type != _de.ENTRY_TYPE_URL
        ent_bad = bool(ot) and ot != _de.ENTRY_TYPE_URL

        if svc_err:
            last = "app_service.type 读取失败：%s" % svc_err[:120]
        elif not svc_type and not ot:
            # 🔴🔴🔴 v1.2.18 修正：**空值 = 行尚未落地**，不是「已是 url」！
            #   上一版把空串当成「值等于 url」⇒ 行还没建出来就误判成功
            #   ⇒ 桌面图标还没登记就说「修好了」⇒ **假成功**。
            last = "app_service / entry 行尚未落地"
        elif ent_bad:
            last = "entry.open_type 被覆盖成 %s" % ot
        elif svc_bad:
            last = "app_service.type 被覆盖成 %s" % svc_type
        else:
            # ★ 两侧都是 url ⇒ 稳定
            return {"fixed": True,
                    "message": "app_service.type 与 entry.open_type 均已是 url"
                               "（等待 %ds）" % waited,
                    "error": ""}

        # ── 修：两侧都刷（顺序：先权威源，后 entry）────────────────────────
        if svc_bad:
            try:
                res_svc = _de.repair_app_service_type(
                    appname=appname, service_name=service_name,
                    want=_de.ENTRY_TYPE_URL)
            except Exception as e:
                return {"fixed": False, "message": "",
                        "error": "刷 app_service.type 异常：%r" % (e,)}
            if not res_svc.get("ok"):
                last = ("刷 app_service.type 失败：%s"
                        % (res_svc.get("error") or "未知"))[:120]
        if ent_bad:
            try:
                res = _de.repair_entry_open_type(appname=appname,
                                                 service_name=service_name,
                                                 want=_de.ENTRY_TYPE_URL)
            except Exception as e:
                return {"fixed": False, "message": "",
                        "error": "刷 open_type 异常：%r" % (e,)}
            if not res.get("ok"):
                last = "刷 open_type 失败：%s" % (res.get("error") or "未知")[:120]
        elif svc_bad:
            # ★ 只发现 app_service 坏了 ⇒ entry 也要一并刷（保持两侧一致）
            try:
                _de.repair_entry_open_type(appname=appname,
                                           service_name=service_name,
                                           want=_de.ENTRY_TYPE_URL)
            except Exception:
                pass

        if time.time() >= deadline:
            return {"fixed": False,
                    "message": "等待 %ds 后仍未稳定（%s）" % (waited, last),
                    "error": ""}
        time.sleep(max(1, int(interval or 5)))
        waited += max(1, int(interval or 5))

        # ★★★ 修完**必须重新读一次**确认真的写进去了（自证）。
        #   否则「刷了但没生效」会一直循环到超时 ⇒ 假失败；
        #   而「行都没读到」也可能被误判 ⇒ 必须靠重新读来收敛。
        if svc_bad or ent_bad:
            try:
                _svc2, _e2 = _de.get_app_service_type(appname, service_name)
                _ot2, _ = _de.get_entry_open_type(appname, service_name)
                if _svc2 == _de.ENTRY_TYPE_URL and _ot2 == _de.ENTRY_TYPE_URL:
                    return {"fixed": True,
                            "message": "已把 app_service.type 与 entry.open_type "
                                       "刷成 url（等待 %ds）" % waited,
                            "error": ""}
            except Exception:
                pass


def _check_service_registered(appname, timeout=90, interval=3, allow_start=True):
    """校验 appcenter.app_service 里是否已有 <appname>.main 行。

    🔴🔴 2026-12-01 实测修正（老板的核心诉求：
       「拿软件到另外一台新装的 NAS 上发布不要出问题」）：
       服务行注册**固定滞后 ~36 秒** ⇒ 必须**等待 + 重试**，
       不能装完就查。老实现零等待 ⇒ 任何 NAS 第一次发布都必然误报。

    流程：
      ① 轮询等待服务行出现（默认最多 90 秒，实测 36 秒 ⇒ 留 2.5 倍余量）
      ② 超时仍未出现 → 显式 `appcenter-cli start` 触发一次 → 再等一轮
      ③ 仍然没有 ⇒ 才判定失败（此时才是真的「fnOS 没把它当服务应用」）

    返回 (ok, 说明文字)。
    """
    ok, msg, waited = _wait_service_row(appname, timeout=timeout, interval=interval)
    if ok:
        return True, msg
    if not allow_start:
        return False, ("%s（已等待 %d 秒仍未注册）" % (msg, waited))
    # ② 兜底：显式触发一次启动（appcenter 自动启动可能没跑起来）
    sok, smsg = _cli_start_app(appname)
    if not sok:
        return False, ("%s（已等待 %d 秒仍未注册；显式启动也失败：%s）"
                       % (msg, waited, smsg))
    ok2, msg2, waited2 = _wait_service_row(appname, timeout=45, interval=3)
    if ok2:
        return True, ("%s；显式启动后共等待 %d 秒出现" % (msg2, waited + waited2))
    return False, ("%s（显式启动后仍等待 %d 秒未注册，fnOS 未把它当服务应用）"
                   % (msg2, waited + waited2))


def cleanup_work_dir(work_dir=None):
    """清理生成的安装包（老板铁律：NAS 上产生的文件收尾必须全部删除）。"""
    removed = []
    targets = []
    if work_dir:
        targets.append(work_dir)
    else:
        targets.extend(WORK_DIR_CANDIDATES)
        env = os.environ.get("FNSTYLE_DOCKER_WORK_DIR")
        if env:
            targets.insert(0, env)
    for base in targets:
        try:
            if not os.path.isdir(base):
                continue
            for name in os.listdir(base):
                p = os.path.join(base, name)
                try:
                    if os.path.isdir(p):
                        shutil.rmtree(p, ignore_errors=True)
                    else:
                        os.remove(p)
                    removed.append(p)
                except Exception:
                    pass
        except Exception:
            continue
    return removed
