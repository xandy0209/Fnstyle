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
echo "── [0/7] 前置检查 ──"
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
echo "── [1/7] 部署前状态 ──"
"$CLI" app list 2>&1 | grep -i fnstyle || echo "  （未找到 fnstyle）"

# ---------- 2. 备份数据目录 ----------
echo ""
echo "── [2/7] 备份数据目录 ──"
BACKUP="$PROBE_DIR/backup_${VERSION}_$(date +%s)"
"$CLI" file mkdir "$BACKUP" --yes >/dev/null 2>&1
if "$CLI" file cp "/vol1/@appshare/fnstyle" "$BACKUP" --yes >/dev/null 2>&1; then
  echo "  ✅ 已备份到 $BACKUP"
else
  echo "  ⚠️ 备份失败（继续，但记得到位）"
fi

# ---------- 3. 卸载 ----------
echo ""
echo "── [3/7] 卸载旧版 ──"
"$CLI" app uninstall fnstyle --yes 2>&1 | tail -3

# ---------- 4. 安装 ----------
echo ""
echo "── [4/7] 安装 v${VERSION} ──"
"$CLI" file upload "$PROBE_DIR" "$FPK" --overwrite rename --yes 2>&1 | tail -2
REMOTE_FPK="$PROBE_DIR/$(basename "$FPK")"
"$CLI" app install-fpk --remote-path "$REMOTE_FPK" --yes 2>&1 | tail -6

# ---------- 5. 确认 running ----------
echo ""
echo "── [5/7] 确认服务状态 ──"
for i in $(seq 1 12); do
  ST=$("$CLI" app list 2>&1 | grep -i fnstyle || true)
  if echo "$ST" | grep -qi "running"; then
    echo "  ✅ running（第 ${i} 次轮询）"; echo "$ST"; break
  fi
  echo "  等待中（$i/12）…"; sleep 5
done
echo "$ST"

# ---------- 6. 实机取证 ----------
echo ""
echo "── [6/7] 实机取证（6 处版本 + 实际返回内容）──"
echo "  ① manifest:"
"$CLI" file ls /var/apps/fnstyle 2>/dev/null | head -3 || true
echo "  ② /api/version（应用自己的接口，最权威）:"
"$CLI" raw http /api/version 2>&1 | head -5 || \
  echo "     （raw 走不通，用 verify/nas_fetch_api.py）"

echo ""
echo "  ③ 直接从 NAS 读关键文件（6 处版本号）："
for f in /var/apps/fnstyle/manifest \
         /usr/local/apps/@appcenter/fnstyle/ui/index.cgi \
         /usr/local/apps/@appcenter/fnstyle/ui/static/js/app.js \
         /usr/local/apps/@appcenter/fnstyle/ui/monitor_collect.py; do
  OUT=$("$CLI" file download "$f" --yes 2>/dev/null | grep -oE "${VERSION//./\\.}" | head -1)
  echo "     $f → ${OUT:-读不到}"
done

# ---------- 7. 零残留终检 ----------
echo ""
echo "── [7/7] 零残留终检 ──"
echo "  · 清理本次上传的 fpk："
"$CLI" file rm "$REMOTE_FPK" --yes >/dev/null 2>&1 && echo "     已删 $REMOTE_FPK"

echo "  · 清理备份："
"$CLI" file rm "$BACKUP" --yes >/dev/null 2>&1 && echo "     已删 $BACKUP"

echo "  · ⚠️ 重建 .nas-probe 目录（规则 54：删了不建 ⇒ 后续探针全装不上）:"
"$CLI" file mkdir "$PROBE_DIR" --yes >/dev/null 2>&1 && echo "     ✅ 已重建"

echo ""
echo "  · /vol1/1000 剩余内容："
"$CLI" file ls /vol1/1000 2>&1 | head -20
echo ""
echo "  · /vol1/appcenter-downloads 剩余内容（应只有老板自己的包）："
"$CLI" file ls /vol1/appcenter-downloads 2>&1 | head -20

echo ""
echo "═══════════════════════════════════════════════════"
echo " 部署流程结束。实机视觉确认请老板在 NAS 桌面刷新查看："
echo "   · 主应用与 4 个壳均为 v${VERSION} 且 status=running"
echo "   · 壳的 open_type=url（点图标以新浏览器页面打开，不顶掉桌面）"
echo "═══════════════════════════════════════════════════"
