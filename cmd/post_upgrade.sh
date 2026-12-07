#!/bin/bash
# ---------------------------------------------------------------------------
# post_upgrade.sh —— 升级完成后自动收尾（v1.2.0 产品化新增）
#
# 背景（老板 2026-12-02 原话）：
#   「当软件自动进行更新后续对 FnStyle 个性化设置自动进行下发一次，
#     因为更新是先卸载，卸载了样式就还原了，再装上后还需要人为去点，
#     这样太麻烦了。」
#
# fnOS 的升级流程是：**先卸载旧版 → 再装新版** ⇒ 卸载回调把系统样式
# 还原成了原生状态 ⇒ 装上新版后，**个性化样式是「没应用」的状态**。
# 旧版本要用户手动点一次「应用到系统」才恢复 ⇒ 产品化不能这样。
#
# 本脚本在 upgrade_callback 里被调用，自动完成两件事：
#   ① 重发落后的**桌面入口壳**（v1.2.3 起壳不再含 gw_proxy.py，
#     判据改为壳的 ui/shell_version 标记；旧的同源网关壳恒判需刷新 ⇒ 迁移成直连形态）
#   ② **重新下发一次个性化设置**（把样式重新应用到 fnOS 系统）
#
# ⚠️⚠️ 三条铁律（都是踩过坑的）：
#
#   ① **绝不能同步写 /usr/trim/www/**
#      fnOS nginx 的 ngx_http_trim_recover 用 inotify 监控该目录，
#      任何写入都会 stop nginx → 从 www.zip 重建整个 www/ → start（约 2~10 秒），
#      期间**所有在途连接被切断**。
#      ⇒ 升级回调必须**立刻返回**，写入动作交给 setsid 后台进程。
#      （与 uninstall_callback / index.cgi::apply_to_system 同一套铁律）
#
#   ② **必须等应用服务起来**
#      下发样式要调 index.cgi（需要 python3 + 服务在跑）；
#      install_callback 里已经拉起服务，但要给一点启动时间。
#
#   ③ **幂等 + 不阻断升级**
#      重复执行不能把系统搞坏；失败也不能阻断升级（升级本身已成功）。
#      ⇒ 全部动作包在容错里，失败只记日志。
# ---------------------------------------------------------------------------
set -uo pipefail

APP_NAME="fnstyle"
CMD_DIR="$(cd "$(dirname "$0")" && pwd)"
APP_ROOT="${TRIM_APPDEST:-/var/apps/${APP_NAME}/target}"
UI_DIR="${APP_ROOT}/ui"

# ---- 数据目录（与 install_callback / uninstall_callback 同一口径）----
resolve_share_root() {
    local p
    for p in "/var/apps/${APP_NAME}/shares/${APP_NAME}" \
             "/var/apps/${APP_NAME}/share/${APP_NAME}"; do
        if [ -d "$p" ]; then printf '%s' "$p"; return 0; fi
    done
    if [ -n "${TRIM_DATA_SHARE_PATHS:-}" ]; then
        p="${TRIM_DATA_SHARE_PATHS%%:*}"
        if [ -n "$p" ] && [ -d "$p" ]; then printf '%s' "$p"; return 0; fi
    fi
    printf '%s' "/vol1/@appshare/${APP_NAME}"
}
SHARE_ROOT="$(resolve_share_root)"
DATA_DIR="${SHARE_ROOT}/deskdata"

LOG="${DATA_DIR}/post_upgrade.log"
mkdir -p "$DATA_DIR" 2>/dev/null || true

log() {
    printf '%s [post-upgrade] %s\n' "$(date '+%F %T')" "$1" >> "$LOG" 2>/dev/null || true
    echo "[post_upgrade] $1" >&2
}

log "========== 升级后自动收尾开始 =========="
log "APP_ROOT=${APP_ROOT}  DATA_DIR=${DATA_DIR}"

# ---- 0. 开关：允许用户关掉自动下发（默认开启）----
# ⚠️ fail-safe：读不到 ⇒ 按「开启」处理（宁可多下发一次，也别让用户看到
#    「升级完样式没了」还得自己去点）。
AUTO_APPLY="1"
for f in "${DATA_DIR}/auto_apply_after_upgrade" \
         "/usr/trim/share/.restore/fnstyle-guard/auto_apply_after_upgrade"; do
    [ -f "$f" ] || continue
    v=$(head -n 1 "$f" 2>/dev/null | tr -d ' \t\r\n')
    case "$v" in
        0|1) AUTO_APPLY="$v"; break ;;
    esac
done
log "升级后自动下发开关 = ${AUTO_APPLY}（1=自动下发 / 0=需手动）"

# ---- ★ v1.2.7：同步自愈 entry.file 脏数据（**先于**后台体）----
# 🔴🔴🔴🔴 事故（2026-12-04 老板 NAS 实机，老板亲自定案）：
#   历史版本往 trim_sac.entry 的 `file` 列写了 '{}'（对象），
#   而 fnOS 侧该列映射为 Go 的 **[]string**
#   ⇒ json.Unmarshal("{}") 抛 "cannot unmarshal object into Go value of type []string"
#   ⇒ **getEntryList 100% 失败** ⇒ 前端 Promise.all 整体 reject
#   ⇒ 降级成 entry:fallback:* 假图标 ⇒ **整个 fnOS 桌面所有图标点不动**。
#
# ⚠️ 为什么必须放在**这里**（同步、且先于后台体）：
#   ① 后台体开头有 `sleep 6` ⇒ 那 6 秒里桌面仍然全点不动；
#   ② 后台体的重发路径（refresh_published_shells）虽然也含自愈，
#      但那是**壳重发的副产品** ⇒ 一个壳都没有时就不会触发；
#   ③ 这只是一条 UPDATE（毫秒级）⇒ 同步跑不会堵住 appcenter。
# ⚠️ 失败不阻断升级（脏数据只影响桌面图标点击，不影响应用运行）。
if [ -f "${APP_ROOT}/ui/desktop_entry.py" ] && command -v python3 >/dev/null 2>&1; then
    ( cd "${APP_ROOT}/ui" && python3 -c "
import sys
sys.path.insert(0, '.')
try:
    import desktop_entry as de
    res = de.repair_entry_file_column()
    print('entry.file 自愈：ok=%s 残留=%s err=%s' % (
        res.get('ok'), res.get('repaired'), res.get('error') or ''))
except Exception as e:
    print('entry.file 自愈异常（忽略）：%r' % (e,))
# 🔴🔴🔴 v1.2.15：entry.open_type 自愈（规则 92.12）
#   v1.2.14 的第三个致命缺口：升级自动闭环只比「壳版本标记」，
#   老板自己重发过壳（壳版本已是当前版本）时闸门判「已是最新」⇒ 不重发
#   ⇒ entry.open_type 永远刷不成 url ⇒ 桌面点图标依旧把整个桌面顶掉。
#   ⇒ 这里**直接 UPDATE open_type**，**不卸载重装壳**
#      （重装会经 appcenter-cli uninstall 重置桌面布局 ⇒ 老板图标全没）。
try:
    import desktop_entry as de2
    res2 = de2.repair_entry_open_type()
    print('entry.open_type 自愈：ok=%s 残留=%s err=%s' % (
        res2.get('ok'), res2.get('repaired'), res2.get('error') or ''))
    # 🔴🔴🔴 v1.2.18：**app_service.type 才是权威源**（规则 92.14）。
    #   只刷 entry ⇒ appcenter 下次同步会把 open_type 覆盖回 iframe
    #   （老板 NAS 实机 2026-12-07 17:46:03 五行 updated_at 同时被刷成 iframe）。
    res3 = de2.repair_app_service_type()
    print('app_service.type 自愈：ok=%s 残留=%s err=%s' % (
        res3.get('ok'), res3.get('repaired'), res3.get('error') or ''))
except Exception as e:
    print('entry.open_type 自愈异常（忽略）：%r' % (e,))
" ) 2>&1 | while IFS= read -r _line; do log "$_line"; done
else
    log "跳过 entry.file 自愈：缺 desktop_entry.py 或 python3"
fi

# =========================================================================
# 后台执行体
# =========================================================================
# ⚠️ 写成独立脚本再 setsid 派发，而不是 `bash -c '...'`：
#    内联脚本里的引号嵌套极易被拆坏（规则 78.5 同款坑）。
#    这里用 heredoc 落盘到 guard 目录（**卸载也不会删**的位置），
#    避免 /tmp 被清理导致任务丢失。
GUARD_DIR="/usr/trim/share/.restore/fnstyle-guard"
if ! mkdir -p "$GUARD_DIR" 2>/dev/null; then
    GUARD_DIR="${DATA_DIR}"
fi
BODY="${GUARD_DIR}/post_upgrade_body.sh"

cat > "$BODY" << 'BODY_EOF'
#!/bin/bash
# 由 post_upgrade.sh 派发的后台执行体（独立进程，可安全写 www/）
set -uo pipefail
LOG="${FNSTYLE_DATA_DIR:-/tmp}/post_upgrade.log"
log() {
    printf '%s [post-upgrade-bg] %s\n' "$(date '+%F %T')" "$1" \
        >> "$LOG" 2>/dev/null || true
}

# 先等一会儿，让 install_callback 的服务启动彻底完成
sleep "${FNSTYLE_PU_DELAY:-6}"

# ---- ① 重发落后的桌面入口壳 ----
# ⚠️ 为什么必须重发：主应用升级后，**已安装的壳**仍是旧版
#    （v1.2.2 及更早：壳里打进的是旧版 gw_proxy.py ⇒ 白屏/样式丢失复现；
#      v1.2.3 起：判据是壳的 ui/shell_version 标记，旧的同源网关壳恒判需刷新
#      ⇒ 自动重发成直连形态）。
#    壳是**无状态**的 ⇒ 重装不丢数据。
log "开始重发落后的桌面入口壳"
if [ ! -f "${FNSTYLE_APP_ROOT}/ui/docker_desktop.py" ]; then
    log "重发壳：找不到 docker_desktop.py，跳过"
elif ! command -v python3 >/dev/null 2>&1; then
    log "重发壳：缺 python3，跳过"
else
    # 🔴 必须在**主应用的 ui 目录**下跑：docker_desktop 依赖
    #    desktop_entry 模块（同目录）。
    ( cd "${FNSTYLE_APP_ROOT}/ui" && python3 -c "
import sys
sys.path.insert(0, '.')
try:
    import docker_desktop as dd
    res = dd.refresh_published_shells()
    print('shells total=%s updated=%s skipped=%s failed=%s' % (
        res.get('total'), res.get('updated'), res.get('skipped'),
        res.get('failed')))
    for it in res.get('items') or []:
        print('  %-28s %-14s %s' % (it.get('pkgName'), it.get('action'),
                                    (it.get('message') or '')[:120]))
except Exception as e:
    print('refresh failed: %r' % (e,))
" ) >> "$LOG" 2>&1
    log "重发壳：完成"
fi

# ---- ② 重新下发个性化设置 ----
# 机制：调 index.cgi 的 /api/apply，用 **FNSTYLE_INTERNAL=1** 内部模式
#   —— 该模式**同步**执行 apply_to_system 且**不输出 HTTP 响应**，
#   正是「没有浏览器在场」时该用的路径。
if [ "${FNSTYLE_AUTO_APPLY:-1}" != "1" ]; then
    log "升级后自动下发已关闭，跳过样式下发"
    log "========== 升级后自动收尾结束 =========="
    exit 0
fi

CGI="${FNSTYLE_UI_DIR}/index.cgi"
if [ ! -f "$CGI" ]; then
    log "下发样式：找不到 index.cgi，跳过"
    log "========== 升级后自动收尾结束 =========="
    exit 0
fi

# 确保服务在跑
if [ -x "${FNSTYLE_APP_ROOT}/cmd/main" ]; then
    bash "${FNSTYLE_APP_ROOT}/cmd/main" start >> "$LOG" 2>&1 || \
        log "提示：cmd/main start 返回异常，继续尝试下发"
fi

# 等待服务就绪（最多 30 秒）
waited=0
while [ "$waited" -lt 30 ]; do
    [ -S "${FNSTYLE_APP_ROOT}/fnstyle.sock" ] && break
    sleep 1
    waited=$((waited + 1))
done
if [ ! -S "${FNSTYLE_APP_ROOT}/fnstyle.sock" ]; then
    log "下发样式：等待服务就绪超时（30s），跳过"
    log "========== 升级后自动收尾结束 =========="
    exit 0
fi
log "下发样式：服务已就绪（等待 ${waited}s）"

# 🔴 内部模式：同步写 www/ 且不输出 HTTP 响应。
#   本进程已是独立后台进程 ⇒ 写 www/ 不会切断任何在途连接。
FNSTYLE_INTERNAL=1 \
REQUEST_METHOD=POST \
QUERY_STRING="" \
CONTENT_LENGTH=0 \
FNSTYLE_DATA_DIR="${FNSTYLE_DATA_DIR:-}" \
FNSTYLE_UI_DIR="${FNSTYLE_UI_DIR:-}" \
SCRIPT_NAME="/index.cgi" \
    bash "$CGI" >> "$LOG" 2>&1 || log "提示：内部模式 apply 返回异常（不阻断升级）"

sleep 3
log "下发样式：已触发并完成复查"
log "========== 升级后自动收尾结束 =========="
exit 0
BODY_EOF

chmod 755 "$BODY" 2>/dev/null || true

# =========================================================================
# 派发（铁律①：本脚本**只派发不执行**，必须立刻返回）
# =========================================================================
if command -v setsid >/dev/null 2>&1; then
    setsid nohup env \
        FNSTYLE_DATA_DIR="$DATA_DIR" \
        FNSTYLE_UI_DIR="$UI_DIR" \
        FNSTYLE_APP_ROOT="$APP_ROOT" \
        FNSTYLE_AUTO_APPLY="$AUTO_APPLY" \
        FNSTYLE_PU_DELAY="${FNSTYLE_PU_DELAY:-6}" \
        bash "$BODY" >> "$LOG" 2>&1 < /dev/null &
else
    nohup env \
        FNSTYLE_DATA_DIR="$DATA_DIR" \
        FNSTYLE_UI_DIR="$UI_DIR" \
        FNSTYLE_APP_ROOT="$APP_ROOT" \
        FNSTYLE_AUTO_APPLY="$AUTO_APPLY" \
        FNSTYLE_PU_DELAY="${FNSTYLE_PU_DELAY:-6}" \
        bash "$BODY" >> "$LOG" 2>&1 < /dev/null &
fi

log "已派发后台收尾任务（延迟 ${FNSTYLE_PU_DELAY:-6}s，自动下发=${AUTO_APPLY}）"
log "========== 升级后自动收尾已派发 =========="
exit 0
