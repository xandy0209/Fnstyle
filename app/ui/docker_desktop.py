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
import subprocess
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
APPCENTER_CLI_CANDIDATES = ("/usr/local/bin/appcenter-cli", "appcenter-cli")

# Docker CLI
DOCKER_CLI_CANDIDATES = ("/usr/bin/docker", "docker")

# ---------------------------------------------------------------------------
# 🔴🔴🔴 发布形态（v1.2.1 新增）—— 借鉴 QLink2Desktop 的 Kind 三形态模型
# ---------------------------------------------------------------------------
#
# 为什么需要形态（2026-12-03 定案）：
#   现状只有一种落地方式 —— **同源网关**：壳应用内嵌一份 gw_proxy.py，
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
# ⇒ 结论：不是「换一个架构」，而是**给现有架构加一条旁路**：
#   · gateway 形态（默认，现状不变）—— 需要注入 fnOS 原生标题栏、需要同源
#   · direct  形态（新增）—— 桌面入口直连容器端口，**零改写**
#
# ⚠️ direct 形态的代价（老板已确认接受）：
#   ① 放弃 fnOS 原生标题栏注入（那靠 CGI 承载页实现）
#   ② 入口用 type="url"（新标签页）而非 iframe（QLink2Desktop 同款取舍）
#   ③ 容器端口必须对浏览器可达（host 映射端口，非 host 网络模式的容器内端口）

# 形态标识
MODE_GATEWAY = "gateway"   # 同源网关（默认）
MODE_DIRECT = "direct"     # 直连容器端口，零改写

ALL_MODES = (MODE_GATEWAY, MODE_DIRECT)

# 容器 labels 的声明前缀（QLink2Desktop 用 watchcow.port / watchcow.title 这类
#   命名空间；FnStyle 用 fnstyle.*）
LABEL_MODE = "fnstyle.mode"
LABEL_PORT = "fnstyle.port"
LABEL_TITLE = "fnstyle.title"
LABEL_PATH = "fnstyle.path"

# 各形态在 UI 上的说明文案（前端展示用）
MODE_DESCRIPTIONS = {
    MODE_GATEWAY: "同源网关（默认）：经 FnStyle 网关转发，保留 fnOS 原生标题栏，"
                  "自动适配资源路径；个别 SPA 应用可能出现页面空白或地址异常。",
    MODE_DIRECT: "直连端口：桌面入口直接打开容器端口，完全不经网关、不改写任何内容，"
                 "彻底避开 SPA 路由基准被污染的问题；代价是不再注入 fnOS 标题栏，"
                 "且以新标签页方式打开。",
}


def _log(msg):
    print("[docker-desktop] %s" % msg, flush=True)


# ---------------------------------------------------------------------------
# 发布形态判定
# ---------------------------------------------------------------------------
def normalize_mode(mode):
    """把任意输入收敛为合法形态；非法值回落到默认形态。

    ⚠️ 回落而不是报错：形态只是个**发布策略**，
       写错一个字母不该让老板「发布到桌面」整个功能不可用。
       （铁律：错误要收敛，不能把功能整体拖垮。）

    接受的别名（大小写不敏感）：
      gateway / gw / proxy / gateway-sock → gateway
      direct  / raw    / port  / bypass  → direct
    """
    m = (mode or "").strip().lower()
    if not m:
        return MODE_GATEWAY
    if m in ("gateway", "gw", "proxy", "gateway-sock", "sock"):
        return MODE_GATEWAY
    if m in ("direct", "raw", "port", "bypass"):
        return MODE_DIRECT
    return MODE_GATEWAY


def read_mode_labels(labels):
    """从容器 labels 里读出形态相关的声明。

    返回 dict：{mode, port, title, path}（缺失的键值为空串）
    ⚠️ 全部**不抛异常**：labels 可能是 None 或非 dict。
    """
    labels = labels if isinstance(labels, dict) else {}
    return {
        "mode": normalize_mode(labels.get(LABEL_MODE)),
        "port": str(labels.get(LABEL_PORT) or "").strip(),
        "title": str(labels.get(LABEL_TITLE) or "").strip(),
        "path": str(labels.get(LABEL_PATH) or "").strip(),
    }


def resolve_publish_mode(container_data, override=None):
    """决定这次发布用哪种形态。

    优先级（从高到低）：
      ① override —— 发布弹窗里用户手动选的（临时覆盖，最强）
      ② 容器 labels 的 fnstyle.mode —— 容器自己声明（持久生效）
      ③ 默认 gateway —— 保持既有行为，零回归

    参数：
      container_data —— docker inspect 的结果（dict）
      override      —— 用户手动指定的形态（None/空 ⇒ 不覆盖）

    返回 (mode, source)：
      mode   ∈ {gateway, direct}
      source ∈ {override, label, default} —— 用于给用户解释「为什么是这个形态」
    """
    labels = ((container_data or {}).get("Config") or {}).get("Labels") or {}
    lab = read_mode_labels(labels)
    if override:
        m = normalize_mode(override)
        # 手动选「默认」= 明确要 gateway，而不是「不覆盖」
        if (override or "").strip():
            return m, "override"
    if labels.get(LABEL_MODE):
        return lab["mode"], "label"
    return MODE_GATEWAY, "default"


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
        # 🔴🔴🔴 v1.2.1：发布形态（由 _fill_ports 从 inspect 的 labels 补齐；
        #    这里先给默认值，保证字段恒存在 ⇒ 前端不用判 undefined）
        "mode": MODE_GATEWAY,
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

# 🔴 网关形态的 cmd/main：自管 gw_proxy.py 进程（unix socket → 容器端口）
#
# 为什么用「应用自带 cmd/main」而不是 systemd unit：
#   手工 systemd unit = 卸载后定时炸弹（systemd 不会随 fpk 卸载清理）。
#   → 进程挂在应用生命周期里（start 起、stop 杀），卸载即消失。
GW_MAIN_SCRIPT = """#!/bin/bash
# ---------------------------------------------------------------------------
# {title} —— 同源网关代理的运行控制（start / stop / status）
#
# 本应用是「桌面入口壳」：真正的服务由 Docker 容器提供（宿主端口 {port}）。
# 这里额外跑一个**同源网关代理**，把 fnOS 网关的 /app/{appname}/* 请求
# 转发到 127.0.0.1:{port}。
# ---------------------------------------------------------------------------
set -u

APP_NAME="{appname}"
APP_ROOT="/var/apps/${APP_NAME}/target"
UI_DIR="${APP_ROOT}/ui"
DATA_DIR="/var/apps/${APP_NAME}/var"
SOCKET_PATH="${APP_ROOT}/{appname}.sock"
PID_FILE="${DATA_DIR}/gw.pid"
LOG_FILE="${DATA_DIR}/gw.log"
TARGET_PORT="{port}"
PROXY="${UI_DIR}/gw_proxy.py"

# 🔴🔴🔴 资产版本号（**缓存作废**，2026-12-01 实机定案）
#
# 实机证据（NAS /usr/trim/nginx/logs/access.log，老板 IP 182.148.48.134）：
#   · 老板 IP 请求带前缀资产 /app/*/assets/ = 0 条
#   · 老板 IP 请求主 JS / 主 CSS          = 日志里一条都没有
#   · 老板 IP 请求根路径 /assets/         = 40 条（TrackFerry chunk 全 404）
# ⇒ 老板浏览器**完全没回源**，用的是磁盘缓存里的「网关改写前」的旧文件。
#
# 为什么 no-cache 不够：no-cache 只对**下一次真正回源**的响应生效；
# 已缓存的旧条目（当时带 immutable / max-age=31536000）不会因此失效。
#
# 对策：资源 URL 追加 ?v=<版本号> ⇒ URL 变了 ⇒ 必然回源。
# 版本号在**每次发布新 fpk 时**变化，同一次发布内保持稳定。
ASSET_VERSION="{asset_version}"

mkdir -p "${DATA_DIR}" 2>/dev/null

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') - $1" >> "$LOG_FILE" 2>/dev/null; }

alive() { [ -n "${1:-}" ] && kill -0 "${1:-}" 2>/dev/null; }

pid_of() {
  [ -f "$PID_FILE" ] || return 1
  local p
  p="$(head -n 1 "$PID_FILE" | tr -d '[:space:]')"
  if alive "$p"; then
    echo "$p"
    return 0
  fi
  rm -f "$PID_FILE"
  return 1
}

wait_upstream_async() {
  # 🔴🔴🔴 2026-12-01 实测修正：**必须放到后台，不能阻塞 start**。
  #    fnOS 是**同步**调用 `cmd/main start` 的 ⇒ 这里阻塞多久，
  #    appcenter 的 start 阶段就被拖多久。
  #    老实现同步等 30 次 sleep = 31 秒 ⇒ 拖住 appcenter 30 秒
  #    ⇒ appcenter.app_service 的服务行也跟着迟到 ~36 秒
  #    ⇒ 发布流程「装完立刻查」必然查不到 ⇒ 误报「fnOS 未注册应用服务」。
  #
  #    ⚠️ 为什么不需要等：gw_proxy.py 是**每请求现连**（HTTPConnection 在
  #       处理函数内建连），上游没起来就返回 502 —— 代理本身不依赖上游存活。
  #       等上游只是为了打一条「什么时候就绪」的日志，**纯观测用途**。
  #
  #    ⚠️ 启动顺序：本函数在**代理启动之后**才被调用（见 start_app），
  #       所以 PID_FILE 里已经有代理 pid ⇒ 「代理是否还活着」这个判断才有效。
  #       若先启动本函数再启动代理，第一轮就会误判「代理已停」而提前退出。
  local i=0
  while [ $i -lt 120 ]; do
    if (exec 3<>/dev/tcp/127.0.0.1/"$TARGET_PORT") 2>/dev/null; then
      exec 3<&- 2>/dev/null; exec 3>&- 2>/dev/null
      log "upstream 127.0.0.1:$TARGET_PORT ready after ${i}s"
      return 0
    fi
    # 代理已被 stop 掉 ⇒ 没必要继续探（避免留僵尸循环）
    if ! pid_of > /dev/null 2>&1; then
      log "upstream probe cancelled (proxy stopped)"
      return 1
    fi
    sleep 1
    i=$((i + 1))
  done
  log "WARN upstream 127.0.0.1:$TARGET_PORT not ready after 120s"
  log "     (代理是按需连接的，上游起来后桌面入口会自动恢复正常)"
  return 1
}

start_app() {
  if pid_of > /dev/null; then
    log "already running"
    return 0
  fi
  rm -f "$SOCKET_PATH" 2>/dev/null
  if [ ! -f "$PROXY" ]; then
    log "ERROR proxy script missing: $PROXY"
    return 1
  fi
  nohup python3 "$PROXY" \\
      --sock "$SOCKET_PATH" \\
      --target "http://127.0.0.1:$TARGET_PORT" \\
      --prefix "/app/$APP_NAME" \\
      --asset-version "$ASSET_VERSION" \\
      --access-log "$DATA_DIR/gw.access.log" \\
      >> "$LOG_FILE" 2>&1 &
  local pid=$!
  echo "$pid" > "$PID_FILE"
  sleep 1
  if ! alive "$pid"; then
    log "ERROR proxy failed to start, see $LOG_FILE"
    rm -f "$PID_FILE"
    return 1
  fi
  log "started pid=$pid sock=$SOCKET_PATH target=$TARGET_PORT"
  # 上游探测**后台**跑：绝不阻塞 start（见 wait_upstream_async 的说明）
  # ⚠️ 必须放在代理启动**之后** —— 否则 pid_of 读不到 pid，
  #    探测第一轮就会误判「代理已停」而立即退出。
  ( wait_upstream_async & ) > /dev/null 2>&1
  return 0
}

stop_app() {
  local p
  p="$(pid_of 2>/dev/null || true)"
  if [ -n "$p" ]; then
    kill "$p" 2>/dev/null || true
    local i=0
    while [ $i -lt 20 ] && alive "$p"; do sleep 0.2; i=$((i + 1)); done
    kill -9 "$p" 2>/dev/null || true
    log "stopped pid=$p"
  fi
  rm -f "$PID_FILE" "$SOCKET_PATH" 2>/dev/null
  return 0
}

case "${1:-}" in
  start)
    start_app || exit 1
    ;;
  stop)
    stop_app
    ;;
  restart)
    stop_app
    start_app || exit 1
    ;;
  status)
    if pid_of > /dev/null; then
      echo "running (pid=$(cat "$PID_FILE" 2>/dev/null), sock=$SOCKET_PATH)"
      exit 0
    fi
    echo "not running"
    exit 3
    ;;
  *)
    exit 1
    ;;
esac
"""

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
<script>
(function(){{
  var T = {target_js};
  var fw = document.getElementById('fw');
  var bar = document.getElementById('bar');
  var btnReload = document.getElementById('btnReload');
  var btnPop = document.getElementById('btnPop');
  function load() {{ try {{ fw.src = T; }} catch(e) {{}} }}

  // 🔴 直接访问（非 iframe 嵌套）→ 整页跳到应用本体
  if (window.top === window.self) {{ location.replace(T); return; }}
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
  var MY_TITLE = {title_js};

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

  function buildActions() {{
    // 用**顶层文档**建元素 → 样式与 fnOS 原生栏一致，不受本页 CSS 影响
    var d = window.top.document;
    var wrap = d.createElement('div');
    wrap.id = INJECT_ID;
    wrap.className = 'flex items-center shrink-0';
    wrap.setAttribute('data-shell-actions', '{appname}');

    function mkBtn(title, innerHTML) {{
      var b = d.createElement('div');
      b.className = 'flex h-full items-center shrink-0 cursor-pointer px-[10px]';
      b.setAttribute('title', title);
      b.setAttribute('role', 'button');
      b.innerHTML = innerHTML;
      b.addEventListener('click', function(e) {{
        e.preventDefault(); e.stopPropagation();
        if (title === '重新加载') {{ load(); }}
        else {{ window.open(T, '_blank', 'noopener'); }}
      }});
      return b;
    }}

    // 图标 + 文字（fnOS 原生栏是浅色底，文字继承原生颜色）
    var icoReload = '<span style="display:inline-flex;align-items:center;margin-right:4px;font-size:13px;line-height:1">&#8635;</span>';
    var icoPop    = '<span style="display:inline-flex;align-items:center;margin-right:4px;font-size:13px;line-height:1">&#8599;</span>';
    var s1 = '<span style="font-size:13px;line-height:1;white-space:nowrap">刷新</span>';
    var s2 = '<span style="font-size:13px;line-height:1;white-space:nowrap">新标签页</span>';

    wrap.appendChild(mkBtn('重新加载', icoReload + s1));
    wrap.appendChild(mkBtn('在浏览器新标签页打开', icoPop + s2));
    return wrap;
  }}

  function tryInject() {{
    var d = doc();
    if (!d) return false;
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
    //    旧实现取「全文档第一个 header」，会把按钮注入到别的窗口；
    //    修正后本窗口不再有，但历史残留还在别的窗口里 ⇒ 必须主动清掉，
    //    否则老板会看到「FnStyle 窗口里冒出一组 OpenList 的按钮」。
    var strays = d.querySelectorAll('[data-shell-actions]');
    for (var j = 0; j < strays.length; j++) {{
      var st = strays[j];
      if (st.id !== INJECT_ID || st.parentNode !== ctrlZone) {{
        if (st.parentNode) st.parentNode.removeChild(st);
      }}
    }}

    var old = d.getElementById(INJECT_ID);
    if (old && old.parentNode === ctrlZone) return true;
    if (old) old.parentNode.removeChild(old);
    var acts = buildActions();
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
    bar.classList.add('fallback');
    fw.style.top = '36px';
    fw.style.height = 'calc(100% - 36px)';
  }}

  function tick() {{
    tries++;
    if (tryInject()) {{
      bar.classList.remove('fallback');   // 注入成功 → 隐藏兜底工具条，iframe 铺满
      fw.style.top = '0';
      fw.style.height = '100%';
      settled = true;
      return;
    }}
    if (tries < 40) {{
      setTimeout(tick, 150);
    }} else {{
      // 40 × 150ms = 6s 仍未找到标题栏 → 启用兜底工具条
      showFallback();
      // 🔴🔴 2026-11-29 修正：超时后**继续低频重试**。
      //    原实现超时就永久放弃 —— 「首次打开」时 fnOS 窗口还没建好，
      //    标题栏往往 6s 后才出现 ⇒ 首次永远降级、重开却正常，
      //    这正是老板截图里两次打开表现不一致的另一半原因。
      //    改成：超时后降级 + 每 2s 再试一次，成功就把兜底条收回去。
      setTimeout(function() {{ tick(); }}, 2000);
    }}
  }}
  setTimeout(tick, 30);

  btnReload.addEventListener('click', function(e) {{ e.preventDefault(); load(); }});
  btnPop.addEventListener('click', function(e) {{ e.preventDefault(); window.open(T, '_blank', 'noopener'); }});
}})();
</script>
</body>
</html>
"""


def cgi_redirect(appname, title, target):
    """同源 CGI 承载页。

    🔴🔴 2026-11-29 老板纠错：**承载页不许在 NAS 上留任何文件**。
       原实现每次访问都往 /vol1/1000/.nas-probe/ 写 cgi-hit-<app>.log
       （「只写一次不追加」也只是限制体积，文件本身仍是残留）
       ⇒ 直接删掉整个日志机制，承载页**纯输出 HTML**，零落盘。
       老板铁律：我在 NAS 上产生的一切文件/缓存，收尾必须全部删除。
    """
    body = SHELL_HTML.format(title=title, target=target, appname=appname,
                             target_js=json.dumps(target),
                             title_js=json.dumps(title))
    return """#!/bin/bash
# 桌面入口承载页：顶部标题栏（刷新 / 新标签页）+ iframe 内嵌 %s
# 🔴 不写任何日志/标记文件 —— 承载页访问不得在 NAS 上留下残留。
printf 'Content-Type: text/html; charset=utf-8\\r\\n'
printf 'Cache-Control: no-store\\r\\n\\r\\n'
cat <<'HTMLEOF'
%s
HTMLEOF
""" % (target, body)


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

    来源：ui/version.json 的 "version" 字段（与发布产物同源）。
    找不到时回落到 "0.0.0"（宁可判「需刷新」也不要判「已最新」——
    direct 壳是无状态的，多刷一次没有副作用）。
    """
    for rel in ("version.json", os.path.join("..", "..", "version.json")):
        try:
            p = os.path.join(os.path.dirname(os.path.abspath(__file__)), rel)
            rp = os.path.realpath(p)
            if rp and os.path.exists(rp):
                with open(rp, "r", encoding="utf-8") as f:
                    v = (json.load(f) or {}).get("version") or ""
                v = str(v).strip()
                if v:
                    return v
        except Exception:
            continue
    return "0.0.0"


def compute_asset_version(gw_proxy_src=None):
    """计算资产版本号（用于让浏览器强制回源，绕过磁盘缓存里的旧改写版本）。

    ⚠️⚠️ 版本号**不能用时间戳** —— 违反「连构 3 次 sha256 全同」的可重复构建铁律。
    这里用 **gw_proxy.py 的源码 sha256 前 12 位**：
      · 改了网关改写逻辑 → 哈希变 → URL 变 → 强制回源 ✅
      · 没改               → 哈希不变 → URL 稳定 ✅
      · 同样源码连构 3 次   → 哈希相同 → 产物字节一致 ✅

    实机证据（2026-12-01，NAS /usr/trim/nginx/logs/access.log，
    老板 IP 182.148.48.134）：
      · 带前缀资产 /app/*/assets/ = 0 条
      · 主 JS / 主 CSS          = 日志里一条都没有
      · 根路径 /assets/         = 40 条（TrackFerry chunk 全 404）
    ⇒ 老板浏览器完全没回源，用的是磁盘缓存里的「网关改写前」的旧文件。

    返回 12 位小写 hex；取不到源文件时返回 ""（此时不加 ?v=，行为退化为改动前）。
    """
    src = gw_proxy_src
    if not src:
        cand = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "gw_proxy.py")
        if os.path.exists(cand):
            src = cand
    if not src or not os.path.exists(src):
        return ""
    try:
        with open(src, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:12]
    except Exception:
        return ""


def installed_shell_asset_version(appname, bases=None):
    """读取**已安装**的壳应用里 gw_proxy.py 的哈希（前 12 位）。

    🔴🔴🔴 这是「版本闸门」的数据来源（v1.2.0 产品化新增）：
       壳应用 fpk 内部**打进了一份** gw_proxy.py（build_shell_fpk 里 _add_file）。
       主应用升级后 gw_proxy.py 的内容会变（修了 bug），
       但**已安装的壳还是旧的** ⇒ 客户机上白屏/样式丢失会复现。

       ⇒ 发布前必须能回答：「这台机器上的壳，带的是哪一版网关代理？」

    返回 12 位小写 hex；读不到（壳未安装 / 文件缺失 / 权限不足）返回 ""。

    🔴🔴🔴 v1.2.1：**direct 形态的壳里根本没有 gw_proxy.py**
       （直连不需要代理脚本）⇒ 本函数对它恒返回 ""。
       ⇒ 版本闸门必须**先识别形态再选判据**（见 shell_needs_refresh）。

    🔴🔴🔴 v1.2.1 修：**补 bases 参数**（供测试注入临时目录）。
       原实现写死真机路径 ⇒ 探针无法验证本函数 ⇒ 只能靠实机撞运气。
    """
    if not bases:
        bases = ("/var/apps", "/usr/local/apps/@appcenter")
    # fnOS 应用目录是**软链矩阵**（规则 70）⇒ 必须 realpath，不能用 isdir 判断
    for base in bases:
        try:
            p = os.path.join(base, appname, "target", "ui", "gw_proxy.py")
            rp = os.path.realpath(p)
            if rp and os.path.exists(rp):
                with open(rp, "rb") as f:
                    return hashlib.sha256(f.read()).hexdigest()[:12]
        except Exception:
            continue
    return ""


def installed_shell_mode(appname, bases=None):
    """识别**已安装**的壳是哪种形态。

    判据（按可靠性排序）：
      ① 壳里存在 ui/gw_proxy.py ⇒ gateway 形态
      ② 壳的 ui/config 里入口声明了 protocol + port 且**没有** gatewaySocket
         ⇒ direct 形态
      ③ 读不到 ⇒ 返回 ""（未知）

    ⚠️ 为什么必须有这个函数：direct 形态的壳**没有** gw_proxy.py，
       若闸门仍按「gw_proxy 哈希」判 ⇒ 恒判「需要刷新」
       ⇒ 每次刷新都重装 ⇒ **无限重装循环**。
       ⇒ 闸门必须**按形态选判据**。

    参数 bases —— 扫描根目录（None ⇒ 用默认真机路径）。
       供测试注入临时目录用。
    """
    if not bases:
        bases = ("/var/apps", "/usr/local/apps/@appcenter")
    for base in bases:
        try:
            root = os.path.join(base, appname, "target", "ui")
            rp = os.path.realpath(root)
            if not rp or not os.path.isdir(rp):
                continue
            if os.path.exists(os.path.join(rp, "gw_proxy.py")):
                return MODE_GATEWAY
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
                            return MODE_GATEWAY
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


def shell_needs_refresh(appname, current_version=None, mode=None, bases=None):
    """判断某个已发布的壳是否落后于当前主应用。

    返回 (need_refresh: bool, reason: str, installed_ver: str, current_ver: str)

    🔴🔴🔴 v1.2.1：**按形态选判据**（这是本次改造的关键修复）

    · gateway 形态（默认，现状逻辑不变）：
        判据 = 已安装壳的 gw_proxy 哈希 vs 当前主应用的 gw_proxy 哈希
          · 相同 ⇒ 已是最新
          · 读不到 ⇒ 视为需要刷新（宁可多刷一次，壳是无状态的）
          · 两边都读不到 ⇒ 不判定

    · direct 形态（**新增**）：
        判据 = 已安装壳的 shell_version 标记 == 当前主应用版本
          · 因为 direct 壳里**没有** gw_proxy.py，用哈希判必然恒「需刷新」
            ⇒ 无限重装循环。
          · 用 manifest.version 判也不行（恒为 1.0.0）⇒ 必须用标记文件。
          · direct 壳的内容只有「图标 + 入口 URL + 端口」⇒ 版本变了才需要重发。

    mode 参数 = None 时自动识别已安装壳的形态。
    bases 参数 —— 扫描根目录（None ⇒ 用默认真机路径）。供测试注入。

    🔴🔴🔴 v1.2.1 修：**壳【不存在】时直接放行**（首次发布的正确行为）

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
    if mode == MODE_DIRECT:
        cur = (current_version or "").strip() or compute_app_version()
        inst = installed_shell_app_version(appname, bases=bases)
        if not inst:
            return True, "已安装的直连型桌面入口读不到版本标记，需要重新生成", inst, cur
        if inst != cur:
            return True, ("直连型桌面入口版本(%s)落后于当前主应用(%s)"
                          % (inst, cur)), inst, cur
        return False, "直连型桌面入口已是最新", inst, cur

    cur = (current_version or "").strip() or compute_asset_version()
    inst = installed_shell_asset_version(appname, bases=bases)
    if not cur:
        return False, "无法取得当前主应用的网关代理版本，跳过校验", inst, cur
    if not inst:
        return True, "已安装的桌面入口缺少网关代理文件或版本不可读，需要重新生成", inst, cur
    if inst != cur:
        return True, ("桌面入口携带的网关代理版本(%s)落后于当前主应用(%s)"
                      % (inst, cur)), inst, cur
    return False, "桌面入口已是最新", inst, cur


def build_shell_fpk(appname, title, port, out_path, desc=None, version=None,
                    icon_png=None, gw_proxy_src=None, icon_64_png=None,
                    asset_version="", mode=MODE_GATEWAY, entry_path="/"):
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
      gw_proxy_src gw_proxy.py 路径（None → 从 ui 目录找）
      mode     发布形态（MODE_GATEWAY / MODE_DIRECT）
      entry_path  访问路径（direct 形态用；默认 "/"）

    返回 (ok, message)

    🔴🔴🔴 两种形态的**根本区别**（v1.2.1 新增）：
      · gateway（默认，现状不变）：
          入口 → CGI 承载页 → iframe → /app/<name>/ → unix socket → gw_proxy.py
                 → 改写上游 HTML/JS/CSS（加 /app/<name> 前缀）→ 容器端口
      · direct（新增）：
          入口 → ://${host}:<port>/ → 容器端口
          **完全不经网关、不改写一个字** ⇒ SPA 路由基准不会被污染
    """
    if not (version or "").strip():
        version = compute_app_version()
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
    if mode == MODE_GATEWAY:
        # ⚠️ 只有 gateway 形态才需要 gw_proxy.py。
        #    direct 形态**不打进**代理脚本 —— 包里根本不该有它，
        #    否则「直连」名不副实（且平白多几 MB）。
        if gw_proxy_src is None:
            cand = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "gw_proxy.py")
            if os.path.exists(cand):
                gw_proxy_src = cand
        if not gw_proxy_src or not os.path.exists(gw_proxy_src):
            return False, "找不到 gw_proxy.py（同源网关代理脚本）"
    else:
        gw_proxy_src = None

    # ---- app.tgz ----
    # 🔴🔴🔴 资产版本号（缓存作废，2026-12-01 实机定案）
    #
    # 实机证据（NAS nginx access.log，老板 IP 182.148.48.134）：
    #   · 老板 IP 请求带前缀资产 /app/*/assets/ = 0 条
    #   · 老板 IP 请求主 JS / 主 CSS          = 日志里一条都没有
    #   · 老板 IP 请求根路径 /assets/         = 40 条（TrackFerry chunk 全 404）
    #   ⇒ 老板浏览器**完全没回源**，用的是磁盘缓存里的「网关改写前」的旧文件。
    #
    # entry_url 带 ?v=<ver> ⇒ 承载页 iframe 的 URL 变了 ⇒ 浏览器必然回源 HTML；
    # HTML 里的资产 URL 又都带 ?v=<ver> ⇒ 资产也全部回源 ⇒ 整条链路刷新。
    #
    # ⚠️⚠️ 版本号**不能用时间戳** —— 违反「连构 3 次 sha256 全同」的可重复构建铁律。
    #    这里用 **gw_proxy.py 的源码 sha256 前 12 位**：
    #      · 改了网关改写逻辑 → 哈希变 → URL 变 → 强制回源 ✅
    #      · 没改               → 哈希不变 → URL 稳定 ✅
    #      · 同样源码连构 3 次   → 哈希相同 → 产物字节一致 ✅
    if not (asset_version or "").strip():
        asset_version = compute_asset_version(gw_proxy_src)
    asset_version = (asset_version or "").strip()
    if mode == MODE_DIRECT:
        # 🔴🔴🔴 direct 形态：**直连容器端口，零网关、零改写**。
        #
        # 入口形态与 QLink2Desktop 的 routeDirect 完全一致：
        #   protocol + port + url  ⇒ 浏览器拼 `protocol://hostname:port/url`
        #   内网直连本机 IP；外网经 FN Connect 中继时由网关给三级子域名。
        #
        # ⚠️ type 用 "url"（新标签页）而不是 "iframe"：
        #    ① fnOS 原生标题栏是 CGI 承载页注入的，direct 形态没有承载页
        #    ② 很多应用自己会做「全屏/独立窗口」适配，iframe 里反而别扭
        #    （QLink2Desktop 的 local 形态同样默认 url 形态）
        #
        # ⚠️ 不写 gatewaySocket / gatewayPrefix：
        #    写了 fnOS 就会走统一网关把请求转给 unix socket ⇒ 直连名不副实。
        #
        # ⚠️ 不写 asset_version / ?v=：
        #    直连下浏览器直连容器，缓存由容器自己管，fnOS 侧管不着。
        _epath = (entry_path or "/").strip() or "/"
        if not _epath.startswith("/"):
            _epath = "/" + _epath
        item = {
            "title": title,
            "icon": "images/icon_{0}.png",
            "type": "url",
            "protocol": "http",
            "port": str(int(port)),
            "url": _epath,
            "allUsers": True,
            "noDisplay": False,
        }
        entries = {"%s.main" % appname: item}
        ui_config = {".url": entries}
        asset_version = ""
    else:
        entry_url = "/app/%s/" % appname
        if asset_version:
            entry_url = "%s?v=%s" % (entry_url, asset_version)
        cgi_url = "/cgi/ThirdParty/%s/index.cgi" % appname
        item = {
            "title": title,
            "icon": "images/icon_{0}.png",
            "type": "iframe",
            "width": 1280,
            "height": 900,
            "url": entry_url,
            "allUsers": True,
            "noDisplay": False,
            "control": {"showRoute": 1},
            # 🔴 gatewaySocket 是**相对文件名**，fnOS 解析为
            #    /var/apps/<app>/target/<app>.sock
            "gatewaySocket": "%s.sock" % appname,
            "gatewayPrefix": "/app/%s" % appname,
        }
        entries = {"%s.main" % appname: item}
        ui_config = {".url": entries}

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz", format=tarfile.GNU_FORMAT) as tf:
        _add_dir(tf, "ui")
        _add_dir(tf, "ui/images")
        _add_file(tf, "ui/images/icon_256.png", icon256)
        _add_file(tf, "ui/images/icon_64.png", icon64)
        if mode == MODE_DIRECT:
            # direct 形态：**不打包任何网关资产**（gw_proxy.py / index.cgi /
            #   index.html 一个都不进）⇒ 包体极小，且彻底没有改写行为。
            #
            # 🔴🔴🔴 但**必须**写 shell_version 标记文件。
            #    原因：direct 壳里没有 gw_proxy.py ⇒ 版本闸门无从判据
            #    ⇒ 若改用 manifest.version 判，则恒为 "1.0.0"（调用方从不传）
            #    ⇒ 永远判「已是最新」⇒ 主应用升级后 direct 壳永远不刷新。
            #    ⇒ 写一个显式标记文件，闸门读它 ⇒ 判据可靠且两种形态统一。
            _add_file(tf, "ui/shell_version",
                      ("%s\n" % (version or "")).encode("utf-8"))
        else:
            _add_file(tf, "ui/gw_proxy.py",
                      open(gw_proxy_src, "rb").read(), mode=0o755)
            body = SHELL_HTML.format(title=title, target=entry_url, appname=appname,
                                     target_js=json.dumps(entry_url),
                                     title_js=json.dumps(title))
            _add_file(tf, "ui/index.cgi",
                      cgi_redirect(appname, title, entry_url).encode(), mode=0o755)
            _add_file(tf, "ui/index.html", body.encode(), mode=0o644)
            # 🔴 桌面入口改指 CGI 承载页（承载页与桌面同源，才能注入原生标题栏）。
            #    ⚠️ 必须在写 ui/config **之前**改写 entries ——
            #       否则写出去的 config 仍是旧 url（实测踩到）。
            for it in entries.values():
                if it.get("type") == "iframe" and it.get("url", "").startswith("/app/"):
                    it["url"] = cgi_url
        # 🔴 ui/config 最后写（entries 刚被改写过）
        _add_file(tf, "ui/config",
                  json.dumps(ui_config, ensure_ascii=False, indent=2).encode())
        _add_dir(tf, "config")
        _add_file(tf, "config/privilege", b'{"defaults": {"run-as": "root"}}\n')
        _add_file(tf, "config/resource", b"{}\n")
    app_tgz = buf.getvalue()
    checksum = hashlib.md5(app_tgz).hexdigest()

    if mode == MODE_DIRECT:
        desc = desc or ("%s 的桌面入口（直连 Docker 容器 %s 端口，不经网关改写）"
                        % (title, port))
        main_body = DIRECT_MAIN_SCRIPT.replace("{appname}", appname) \
                                       .replace("{port}", str(port))
    else:
        desc = desc or ("%s 的桌面入口（同源网关内嵌，指向本机 Docker 容器 %s 端口）"
                        % (title, port))
        main_body = (GW_MAIN_SCRIPT
                     .replace("{appname}", appname)
                     .replace("{port}", str(port))
                     .replace("{title}", title)
                     .replace("{asset_version}", asset_version))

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
    with tarfile.open(out_path, "w:gz", format=tarfile.GNU_FORMAT) as tf:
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
                        bypass_version_gate=False, force=False, mode=None):
    """把一个 Docker 容器发布到 fnOS 桌面。

    流程：
      1. 读容器信息（拿端口 + 形态声明）
      2. 生成壳应用 fpk（按形态走不同入口结构）
      3. 先卸载同名旧包（appcenter-cli 对已装应用是空操作）
      4. appcenter-cli install-fpk 安装 → 应用中心自动建桌面图标

    返回 dict：{success, appname, title, port, message, steps, mode}

    🔴 v1.2.0 产品化新增两个开关：
      bypass_version_gate —— 跳过「已安装壳版本闸门」。
          ⚠️ 这是**唯一**的放行口，仅供 refresh_published_shells() 内部调用
          （重发时旧壳还没卸，闸门必然会拦住 —— 那正是我们要的语义）。
      force —— 跳过「同名旧壳存在」的预检查，直接进入卸载+重装流程。
          同样只供内部重发使用。

    🔴🔴🔴 v1.2.1 新增 mode 参数 —— 发布形态：
      None  —— 自动判定（labels 声明 > 默认 gateway）
      "gateway" / "direct" —— 强制指定
      形态决定入口结构：**gateway 走同源网关（改写上游）**，
      **direct 直连容器端口（零改写）**。

    🔴🔴🔴 v1.2.1：version 默认为**主应用版本**（原来硬编码 "1.0.0"）。
      为什么必须改：direct 形态的版本标记文件 ui/shell_version 写的就是它
      ⇒ 若恒为 "1.0.0" ⇒ 闸门永远判「已是最新」⇒ direct 壳永不刷新。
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

    # ---- ①bis 🔴🔴🔴 发布形态判定（v1.2.1 新增）----
    #
    # 放在**端口解析之前**，因为 direct 形态下端口声明错了会直接打不开。
    #
    # 优先级：用户手动指定 > 容器 labels 声明 > 默认 gateway
    #   labels 形如：docker run -l fnstyle.mode=direct -l fnstyle.port=5244 ...
    _mode, _mode_src = resolve_publish_mode(data, override=mode)
    _labels = read_mode_labels(
        ((data.get("Config") or {}).get("Labels") or {}))
    _mode_note = {
        "override": "用户在发布时手动指定",
        "label": "容器 labels 声明（%s=%s）" % (LABEL_MODE, _labels["mode"]),
        "default": "默认（未声明，用同源网关形态）",
    }.get(_mode_src, "")
    steps.append("发布形态：%s（%s）" % (_mode, _mode_note))
    if _mode == MODE_DIRECT:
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

    # 🔴 资产版本号（缓存作废）：为空则按 gw_proxy.py 源码哈希自动生成。
    #    见 compute_asset_version() 的说明与实机证据。
    #    ⚠️ direct 形态**不需要**资产版本号（不经网关，浏览器直连容器，
    #      缓存由容器自己管；fnOS 侧加 ?v= 反而可能让应用认不出自己的路由）。
    if _mode == MODE_GATEWAY and not (asset_version or "").strip():
        asset_version = compute_asset_version()
    asset_version = (asset_version or "").strip() if _mode == MODE_GATEWAY else ""

    ok, msg = build_shell_fpk(appname, title, port, fpk_path, desc=desc,
                              version=version, icon_png=icon_big,
                              icon_64_png=icon_small,
                              asset_version=asset_version,
                              mode=_mode,
                              entry_path=_labels["path"] or "/")
    steps.append("生成安装包：%s" % msg)
    if asset_version:
        steps.append("资产版本号：%s（静态资源 URL 追加 ?v=，强制回源）"
                     % asset_version)
    if not ok:
        return {"success": False, "error": msg, "steps": steps}

    # ---- ④ 先卸载同名旧包 ----
    # 🔴 appcenter-cli install-fpk 对已安装应用是**空操作**（只输出 installed
    #    不换包）→ 同名重发必须先卸载，否则改了内容也不生效。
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
    ok4, reg = register_desktop_entry(appname, title=title,
                                       mode=_mode, port=port)
    if ok4:
        steps.append("注册桌面图标：%s" % "；".join(reg.get("steps") or []))
    else:
        steps.append("注册桌面图标失败：%s" % (reg.get("error") or "未知错误"))

    _msg = ("已发布到桌面：%s（%s:%s，%s）"
            % (title, container_name, port,
               "直连端口" if _mode == MODE_DIRECT else "同源网关"))
    return {
        "success": True,
        "appname": appname,
        "title": title,
        "port": port,
        "container": container_name,
        "mode": _mode,
        "modeSource": _mode_src,
        "desktopRegistered": bool(ok4),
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
                            # 🔴🔴🔴 v1.2.1：形态必须一起返回 ——
                            #    否则 refresh_published_shells() 会把 direct 壳
                            #    按 gateway 重新生成 ⇒ 形态被悄悄改掉。
                            "mode": installed_shell_mode(name) or MODE_GATEWAY})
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
    if only:
        want = set(only)
        shells = [s for s in shells if s["pkgName"] in want]
    # 🔴🔴🔴 v1.2.1：两种形态的判据**不同**，必须分别准备当前版本：
    #   gateway → gw_proxy.py 源码哈希（改写逻辑变了才需刷新）
    #   direct  → 主应用版本号（壳内容随版本变）
    cur = compute_asset_version()
    cur_app = compute_app_version()
    report = {"total": len(shells), "updated": [], "skipped": [],
              "failed": [], "items": [], "currentVersion": cur,
              "currentAppVersion": cur_app}
    for sh in shells:
        pkg = sh["pkgName"]
        # 🔴🔴🔴 v1.2.1：按**已安装壳的实际形态**选判据。
        #    direct 壳没有 gw_proxy.py ⇒ 用哈希判会恒判「需刷新」⇒ 无限重装。
        _m = sh.get("mode") or ""
        _cv = cur_app if _m == MODE_DIRECT else cur
        need, why, inst, cv = shell_needs_refresh(pkg, current_version=_cv,
                                                  mode=_m)
        item = {"pkgName": pkg, "container": sh.get("container"),
                "installedVersion": inst, "currentVersion": cv,
                "mode": _m or MODE_GATEWAY,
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
        # 🔴🔴🔴 v1.2.1：**必须保留原形态**。
        #    否则 direct 壳会被重发成 gateway 壳（形态被悄悄改掉，
        #    而且 direct 壳没有 gw_proxy.py ⇒ 新壳的哈希判据也读不到）。
        #    ⇒ 显式传 mode=_m；direct 还要传 version=当前主应用版本
        #      （否则 shell_version 标记会写成 1.0.0 ⇒ 闸门永远判需刷新）。
        try:
            res = publish_to_desktop(container, title=sh.get("title"),
                                     bypass_version_gate=True,
                                     force=True,
                                     mode=_m or MODE_GATEWAY,
                                     version=cur_app)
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
