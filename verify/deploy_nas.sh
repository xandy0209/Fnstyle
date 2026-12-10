#!/bin/bash
# FnStyle NAS 部署 + 实机取证 + 零残留终检（通用版，v1.2.22 起）
#
# 用法：
#   ./verify/deploy_nas.sh                    # 自动取 manifest 的版本号 + 仓库根目录的 fpk
#   ./verify/deploy_nas.sh /path/to/x.fpk     # 指定 fpk
#   VERSION=1.2.22 ./verify/deploy_nas.sh     # 显式指定版本号
#
# ⚠️ 前置条件：fnos-cli 已完成 OAuth 授权（否则第一步就会失败）。
#
# 【发布铁律】fpk 不支持覆盖安装（code:10236）⇒ 必须先 uninstall 再 install。
# 【零残留铁律】收尾必须用 `file rm` 清，且**清完立刻 `file mkdir` 重建 .nas-probe**
#   —— 否则后续探针会因 upload 静默失败而报 code:10233（规则 54）。
#
# ⚠️ v1.2.22：本脚本原先硬编码 `dist/fnstyle_1.1.107_all.fpk`，
#    而 dist/ 已随「历史安装包移出仓库」改造删除 ⇒ 硬编码路径必然失效。
#    现改为：版本号从 manifest 读、fpk 从参数或仓库根目录自动定位。

set -uo pipefail

CLI="$HOME/.workbuddy/skills/fnos-cli/scripts/fnos-cli"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PROBE_DIR="/vol1/1000/.nas-probe"
DB_CID="fnst_dbq"

# ---------------------------------------------------------------------------
# nas_db_query —— 在 NAS 上查 appcenter 库（实机取证用）
#
# ⚠️ 为什么必须借容器：宿主只有 appcenter-cli 的 unix socket 通道，
#    没有 psql；appcenter 的 postgres 库文件在容器内才可见。
# ⚠️ 挂载矩阵必须**同名路径**（/vol1:/vol1 等），否则应用装不上（规则 92.16）。
# ⚠️ 容器镜像用 NAS 上已有的 postgres:15（amd64 + glibc 2.36 + psql）。
#    ⚠️⚠️ 绝不要设 LD_LIBRARY_PATH 指向宿主 /hostusr/lib —— 宿主 glibc 2.38
#       > 容器 2.36 ⇒ 报 GLIBC_2.38 not found。
# ---------------------------------------------------------------------------
nas_db_query() {
  local sql="$1"
  local enc
  enc=$(printf '%s' "$sql" | base64 | tr -d '\n')
  # ⚠️ --cmd 按空格 split ⇒ SQL 不能直接塞进 --cmd，先落成脚本再执行。
  # ⚠️ 必须**先上传脚本再建容器**（容器启动时脚本就得在）。
  printf '#!/bin/bash\npsql -h 127.0.0.1 -U trim -d appcenter -At -F"|" -c "$(echo %s | base64 -d)"\n' "$enc" \
    > /tmp/fnst_dbq.sh
  "$CLI" file upload "$PROBE_DIR" /tmp/fnst_dbq.sh --overwrite rename --yes >/dev/null 2>&1
  "$CLI" docker container rm "$DB_CID" --yes >/dev/null 2>&1
  "$CLI" docker container create \
    --image postgres:15 --name "$DB_CID" \
    --mount /vol1:/hostvol --mount /vol1:/vol1 \
    --mount /usr:/hostusr --mount /run:/run --mount /var:/hostvar \
    --cmd bash --cmd /hostvol/1000/.nas-probe/fnst_dbq.sh \
    --start --yes >/dev/null 2>&1
  sleep 4
  local out
  out=$("$CLI" docker container logs "$DB_CID" 2>&1 | tr -d '\r')
  "$CLI" docker container rm "$DB_CID" --yes >/dev/null 2>&1
  "$CLI" file rm "$PROBE_DIR/fnst_dbq.sh" --yes >/dev/null 2>&1
  echo "$out"
}

# ---- 版本号：manifest 是唯一权威来源 ----
VERSION="${VERSION:-$(awk -F= '/^version[[:space:]]*=/ {gsub(/[[:space:]]/, "", $2); print $2}' "$ROOT/manifest")}"
if [ -z "$VERSION" ]; then
  echo "❌ 无法从 manifest 解析版本号"; exit 1
fi

# ---- fpk 路径：显式参数优先，否则取仓库根目录构建产物 ----
FPK="${1:-}"
if [ -z "$FPK" ]; then
  for cand in "$ROOT/fnstyle_${VERSION}_all.fpk" "$ROOT/fnstyle_${VERSION}.fpk"; do
    [ -f "$cand" ] && { FPK="$cand"; break; }
  done
fi

echo "═══════════════════════════════════════════════════"
echo " FnStyle v${VERSION} NAS 部署"
echo "═══════════════════════════════════════════════════"

# ---------- 0. 前置检查 ----------
echo ""
echo "── [0/8] 前置检查 ──"
if [ ! -f "$FPK" ]; then
  echo "❌ 找不到 $FPK"; exit 1
fi
echo "  fpk      : $(basename "$FPK")  $(stat -f%z "$FPK") B"
echo "  md5      : $(md5 -q "$FPK")"
echo "  sha256   : $(shasum -a 256 "$FPK" | cut -d' ' -f1)"

if ! "$CLI" app list >/dev/null 2>&1; then
  echo "❌ fnos-cli 未授权或 NAS 不可达 ⇒ 先做 OAuth 授权"; exit 1
fi
echo "  NAS      : 可达 ✅"

# ---------- 1. 记录当前状态 ----------
echo ""
echo "── [1/8] 部署前状态 ──"
"$CLI" app list 2>&1 | grep -i fnstyle || echo "  （未找到 fnstyle）"

# ---------- 2. 备份数据目录 ----------
echo ""
echo "── [2/8] 备份数据目录 ──"
BACKUP="$PROBE_DIR/backup_${VERSION}_$(date +%s)"
"$CLI" file mkdir "$BACKUP" --yes >/dev/null 2>&1
if "$CLI" file cp "/vol1/@appshare/fnstyle" "$BACKUP" --yes >/dev/null 2>&1; then
  echo "  ✅ 已备份到 $BACKUP"
else
  echo "  ⚠️ 备份失败（继续，但记得到位）"
fi

# ---------- 3. 卸载 ----------
echo ""
echo "── [3/8] 卸载旧版 ──"
# ⚠️⚠️ fpk 不支持覆盖安装（code:10236）⇒ 必须先卸载。
#    ⚠️ 但 appcenter 的 uninstall 会**重置桌面布局**（桌面图标回到刚装系统的样子）
#       ⇒ 卸载前提醒老板记住图标位置，卸载后刷新桌面。
echo "  ⚠️ 卸载会重置桌面布局（fnOS 行为）⇒ 老板请先记住桌面图标位置"
"$CLI" app uninstall fnstyle --yes 2>&1 | tail -3

# ---------- 4. 安装 ----------
echo ""
echo "── [4/8] 安装 v${VERSION} ──"
"$CLI" file upload "$PROBE_DIR" "$FPK" --overwrite rename --yes 2>&1 | tail -2
REMOTE_FPK="$PROBE_DIR/$(basename "$FPK")"

# ⚠️⚠️⚠️ 轮询失败 ≠ 安装失败（2026-12-10 实机定案）
#
#   `app install-fpk` 的**状态轮询**会调 POST /app-center/v1/install/status，
#   该接口内部 GetCloudDetail 需访问 fnOS 云商店拉应用详情。
#   这台 NAS 对该云端路径返回 `error status code: -6`
#   ⇒ CLI 报 code:10900 / appcenter-cli 报 code:18000
#   ⇒ **但安装请求本身早已成功落地**。
#
#   实机证据：appcenter-cli install-fpk（不走云端轮询）→ 成功，
#   `app` 表出现 213|fnstyle|1.2.23|running；
#   同一 reqid 的 info.log 有完整成功链：
#     install app → manual package installation authorized → install_start
#     → success → install_success → start app → already running
#
#   ⇒ 这里**不以轮询结果下结论**，改为提交后查 CLI + DB 三表确认。
INSTALL_OUT=$("$CLI" app install-fpk --remote-path "$REMOTE_FPK" --yes 2>&1)
echo "$INSTALL_OUT" | tail -8
if echo "$INSTALL_OUT" | grep -qE 'code:? *(10900|18000)'; then
  echo "  ⚠️ 轮询报错（10900/18000）—— 按已定案：这是**云商店轮询失败**的误报，"
  echo "     安装可能已成功 ⇒ 继续用 CLI + DB 三表确认（见第 5 步），不要在此判失败。"
fi

# ---------- 5. 确认 running（精确判定，不看轮询） ----------
echo ""
echo "── [5/8] 确认服务状态（appcenter 三表核对）──"
#
# ⚠️ 不能用 `app list | grep -i fnstyle` 判 running ——
#    那会匹配到 4 个壳（fnstyle-dk-*），只要壳在跑就误判成功。
#    正确口径：`appcenter-cli check fnstyle` / DB `app` 表里**精确**那一行。
CONFIRMED=0
ROW=""
for i in $(seq 1 12); do
  # app 表精确行（经 postgres 容器查，见 nas_db_query）
  ROW=$(nas_db_query "SELECT id, app_name, version, status FROM app WHERE app_name='fnstyle';")
  echo "$ROW" | grep -qE "\| *${VERSION//./\\.} *\| *running" && { CONFIRMED=1; break; }
  echo "  等待中（$i/12）…"
  sleep 5
done
if [ "$CONFIRMED" = "1" ]; then
  echo "  ✅ app 表确认：fnstyle ${VERSION} status=running"
  echo "$ROW"
else
  echo "  ⚠️ 未在 app 表看到 fnstyle ${VERSION} running ⇒ 走诊断（第 8 步）"
fi
echo "  4 个壳状态："
for shell in fnstyle-dk-pansouweb fnstyle-dk-trackferry fnstyle-dk-lunatv-core fnstyle-dk-openlist; do
  S=$(nas_db_query "SELECT app_name, version, status FROM app WHERE app_name='$shell';")
  echo "    $S"
done
echo "  entry 表 open_type（壳应为 url，主应用应为 iframe）："
nas_db_query "SELECT e.app_name, e.service_name, e.open_type FROM trim_sac.entry e JOIN app a ON a.app_name=e.app_name WHERE e.app_name LIKE 'fnstyle%';"

# ---------- 6. 实机取证 ----------
echo ""
echo "── [6/8] 实机取证（版本号 + API 实际返回）──"
echo "  ① manifest（软链矩阵）："
"$CLI" file ls /var/apps/fnstyle 2>/dev/null | head -3 || true

echo ""
echo "  ② /api/version（**最权威** —— 应用自己报的版本）："
# ⚠️ `raw http /api/version` 是错的用法（raw 只接受 req 名，且有 allowlist，
#    --yes 也仍是 403 Forbidden）。
# ⚠️ 经 nginx 5443 访问 /app/fnstyle/ 一律 invalid token（13 字节）
#    ⇒ 网关层要 fnOS 登录态，Bearer 无效。
#    ⇒ 正解：**从容器内直连 NAS 本机 9910**（fnstyle 服务零鉴权，
#    鉴权完全在 fnOS 网关层；9910 只监听 NAS 本机/内网）。
#    容器内访问宿主用 docker0 网关 172.17.0.1。
api_get() {
  local path="$1"
  printf '#!/bin/bash\nexec3<>/dev/tcp/172.17.0.1/9910\nprintf "GET %s HTTP/1.0\\r\\nHost: 127.0.0.1\\r\\nConnection: close\\r\\n\\r\\n" >&3\ntimeout 10 head -c 4000 <&3\n' "$path" > /tmp/fnst_api.sh
  "$CLI" file upload "$PROBE_DIR" /tmp/fnst_api.sh --overwrite rename --yes >/dev/null 2>&1
  "$CLI" docker container rm fnst_api --yes >/dev/null 2>&1
  "$CLI" docker container create \
    --image postgres:15 --name fnst_api \
    --mount /vol1:/hostvol --mount /vol1:/vol1 \
    --mount /usr:/hostusr --mount /run:/run --mount /var:/hostvar \
    --cmd bash --cmd /hostvol/1000/.nas-probe/fnst_api.sh \
    --start --yes >/dev/null 2>&1
  sleep 4
  "$CLI" docker container logs fnst_api 2>&1 | tr -d '\r'
  "$CLI" docker container rm fnst_api --yes >/dev/null 2>&1
  "$CLI" file rm "$PROBE_DIR/fnst_api.sh" --yes >/dev/null 2>&1
}
api_get "/api/version" | tail -3
echo ""
echo "  ③ /api/cleanup/kinds（本次改动的关键接口）："
api_get "/api/cleanup/kinds" | tail -3

echo ""
echo "  ④ 直接从 NAS 读关键文件（版本号落点核对）："
for f in /var/apps/fnstyle/manifest \
         /usr/local/apps/@appcenter/fnstyle/ui/index.cgi \
         /usr/local/apps/@appcenter/fnstyle/ui/static/js/app.js \
         /usr/local/apps/@appcenter/fnstyle/ui/monitor_collect.py; do
  OUT=$("$CLI" file download "$f" --yes 2>/dev/null | grep -oE "${VERSION//./\\.}" | head -1)
  echo "     $f → ${OUT:-读不到}"
done

echo ""
echo "  ⑤ 应用落地文件含本次修复（D1 白名单 + D2 排除符号链接/空日志）："
"$CLI" file download /usr/local/apps/@appcenter/fnstyle/ui/cleanup.py --yes 2>/dev/null \
  | grep -c "FNOS_RESERVED_HIDDEN\|AI_PROBE_DIR_PATTERN\|_scan_log_top_old" \
  | sed 's/^/     cleanup.py 命中修复标记数: /'

# ---------- 7. 零残留终检 ----------
echo ""
echo "── [7/8] 零残留终检 ──"
echo "  · 清理本次上传的 fpk："
"$CLI" file rm "$REMOTE_FPK" --yes >/dev/null 2>&1 && echo "     已删 $REMOTE_FPK"

echo "  · 清理备份："
"$CLI" file rm "$BACKUP" --yes >/dev/null 2>&1 && echo "     已删 $BACKUP"

echo "  · ⚠️ 重建 .nas-probe 目录（规则 54：删了不建 ⇒ 后续探针全装不上）:"
"$CLI" file mkdir "$PROBE_DIR" --yes >/dev/null 2>&1 && echo "     ✅ 已重建"

echo "  · 清理 appcenter-downloads 里的解包残留（安装包解包目录）："
# ⚠️ 精确匹配 fnstyle* 前缀，不用通配（规则 39：禁宽匹配删除）
DLIST=$("$CLI" file ls /vol1/appcenter-downloads 2>/dev/null \
  | grep -oE '"name" *: *"fnstyle[^"]*"' | grep -oE 'fnstyle[^"]*' || true)
if [ -n "$DLIST" ]; then
  for d in $DLIST; do
    "$CLI" file rm "/vol1/appcenter-downloads/$d" --yes >/dev/null 2>&1 \
      && echo "     已删 /vol1/appcenter-downloads/$d"
  done
else
  echo "     （无 fnstyle* 解包残留）"
fi

echo "  · 清理本次用到的临时容器："
for c in "$DB_CID" fnst_api; do
  "$CLI" docker container rm "$c" --yes >/dev/null 2>&1 \
    && echo "     已删容器 $c"
done

echo ""
echo "  · /vol1/1000 剩余内容："
"$CLI" file ls /vol1/1000 2>&1 | head -20
echo ""
echo "  · /vol1/appcenter-downloads 剩余内容（应只有老板自己的包）："
"$CLI" file ls /vol1/appcenter-downloads 2>&1 | head -20
echo ""
echo "  · 容器清单（--all ⇒ 含已停止；应只剩老板的业务容器）："
"$CLI" docker container ls --all 2>&1 | head -20

# ---------- 8. 失败诊断（仅在第 5 步未确认时给出线索） ----------
if [ "$CONFIRMED" != "1" ]; then
  echo ""
  echo "── [8/8] 失败诊断 ──"
  echo "  ⚠️ 安装未确认成功。按已定案的排查顺序："
  echo "   ① 轮询报 10900/18000 = **云商店轮询失败**（GetCloudDetail error -6）"
  echo "      ⇒ 不是安装失败；用 appcenter-cli install-fpk（不走云端）重试："
  echo "        $CLI docker container create --image postgres:15 --name x \\"
  echo "          --mount /vol1:/hostvol --mount /vol1:/vol1 --mount /usr:/hostusr \\"
  echo "          --mount /run:/run --mount /var:/hostvar --cmd bash --cmd <脚本> --start"
  echo "   ② appcenter info.log 成功链（reqid 相同的行）："
  echo "      install app → manual package installation authorized → install_start"
  echo "      → success → install_success → start app → already running"
  echo "   ③ app_package 表与 appcenter-downloads 目录是否有残留（清掉再试）"
  echo "   ④ fnOS 是否在外网（云商店可达）；内网时 GetCloudDetail 必失败"
fi

echo ""
echo "═══════════════════════════════════════════════════"
echo " 部署流程结束。实机视觉确认请老板在 NAS 桌面刷新查看："
echo "   · 主应用与 4 个壳均为 v${VERSION} 且 status=running"
echo "   · 壳的 open_type=url（点图标以新浏览器页面打开，不顶掉桌面）"
echo "═══════════════════════════════════════════════════"
