#!/usr/bin/env bash
# =============================================================================
# 标题栏注入 —— 反向验证（v1.1.103）
#
# 目的：证明 probe_titlebar_actions.py 的断言**真的会红**，不是假绿。
#
# ⚠️ 记忆铁律：探针的反向验证必须是「行为断言」，
#    只查源码字符串会假绿（老实现的函数定义一直在，只是不被调用）。
#
# 四重反向验证：
#   R1  撤掉整个注入实现（titlebar-actions.js 变空）   ⇒ 按钮不出现 ⇒ 应 FAIL ≥ 8
#   R2  撤掉「重新加载」按钮                            ⇒ 只有 1 枚 ⇒ 应 FAIL ≥ 3
#   R3  撤掉「刷新后重建」（realm 令牌判定）             ⇒ 刷新后按钮失效 ⇒ 应 FAIL ≥ 2
#   R4  撤掉 ①+② 定位（复现多窗口串位 bug）            ⇒ 跑到私人手册窗口 ⇒ 应 FAIL ≥ 2
#
# 用法：bash verify/verify_titlebar_revert.sh
# =============================================================================
set -u

ROOT="/Volumes/SSD-Data/trae/FnOsApp"
PORT="${FNSTYLE_PORT:-19931}"
JS="$ROOT/app/ui/static/js/titlebar-actions.js"
HTML="$ROOT/app/ui/index.html"

BACKUP=$(mktemp -d)
cp "$JS" "$BACKUP/titlebar-actions.js"
cp "$HTML" "$BACKUP/index.html"

restore() {
  cp "$BACKUP/titlebar-actions.js" "$JS"
  cp "$BACKUP/index.html" "$HTML"
  rm -rf "$BACKUP"
  echo ""
  echo "--- 已还原 ---"
}
trap restore EXIT

run_probe() {
  ( cd "$ROOT" && FNSTYLE_PORT="$PORT" python3 verify/probe_titlebar_actions.py 2>&1 )
}

FAILED=0
expect_fail() {
  local label="$1"; local min="$2"; local out="$3"
  local n
  n=$(printf '%s' "$out" | grep -c '^  ✗' || true)
  if [ "$n" -ge "$min" ]; then
    echo "  ✓ $label → FAIL=${n}（≥ ${min}，断言确实会红）"
  else
    echo "  ✗ $label → 只红 ${n} 项（期望 ≥ ${min}）—— 探针是假绿！"
    FAILED=1
  fi
  printf '%s\n' "$out" | grep '^  ✗' | head -10 | sed 's/^/       /'
}

echo "=============================================="
echo "R1 撤掉整个注入实现（titlebar-actions.js 变空）"
echo "=============================================="
: > "$JS"
OUT=$(run_probe)
expect_fail "撤掉整个实现" 8 "$OUT"

echo ""
echo "=============================================="
echo "R2 撤掉「重新加载」按钮（只剩新标签页）"
echo "=============================================="
cp "$BACKUP/titlebar-actions.js" "$JS"
python3 - "$JS" <<'PY'
import sys
p = sys.argv[1]
s = open(p, encoding='utf-8').read()
old = """    wrap.appendChild(mkBtn('重新加载', PATH_REFRESH, function () {
      location.reload();
    }));
"""
if old not in s:
    print("!! 没找到「重新加载」按钮构造")
    sys.exit(2)
s = s.replace(old, "")
open(p, 'w', encoding='utf-8').write(s)
PY
OUT=$(run_probe)
expect_fail "撤掉刷新按钮" 3 "$OUT"

echo ""
echo "=============================================="
echo "R3 撤掉「跨 realm 重建」（realm 令牌判定）"
echo "=============================================="
cp "$BACKUP/titlebar-actions.js" "$JS"
python3 - "$JS" <<'PY'
import sys
p = sys.argv[1]
s = open(p, encoding='utf-8').read()
# 还原成老实现：只判「同 id 已存在就跳过」⇒ 刷新后按钮属旧 realm ⇒ 点击失效
old = """    var existing = d.getElementById(INJECT_ID);
    var mine = (existing && existing.getAttribute(REALM_ATTR) === REALM_TOKEN);
    if (existing && !mine) {
      if (existing.parentNode) existing.parentNode.removeChild(existing);
      existing = null;
    }
"""
new = """    var existing = d.getElementById(INJECT_ID);
"""
if old not in s:
    print("!! 没找到 realm 令牌判定块")
    sys.exit(2)
s = s.replace(old, new)
open(p, 'w', encoding='utf-8').write(s)
PY
OUT=$(run_probe)
expect_fail "撤掉跨 realm 重建" 2 "$OUT"

echo ""
echo "=============================================="
echo "R4 撤掉 ① 自身窗口定位 + ② 标题匹配 ⇒ 复现多窗口串位"
echo "=============================================="
cp "$BACKUP/titlebar-actions.js" "$JS"
python3 - "$JS" <<'PYEOF'
import sys
p = sys.argv[1]
s = open(p, encoding='utf-8').read()

# ① 撤掉 frameElement 父链定位（等价于「不在 iframe 里」⇒ 只能靠 ②）
anchor1 = "    /* REVERT_POINT:own-window */"
if anchor1 not in s:
    print("!! 没找到 REVERT_POINT:own-window")
    sys.exit(2)
s = s.replace(anchor1, anchor1 + "\n    if (true) return null;   /* REVERTED */")

# ② 撤掉标题文本匹配 ⇒ 只剩「兜底第一个 header」（老 bug）
anchor2 = "    /* REVERT_POINT:title-match */"
if anchor2 not in s:
    print("!! 没找到 REVERT_POINT:title-match")
    sys.exit(2)
s = s.replace(anchor2, anchor2 + "\n    if (all.length) return all[0];   /* REVERTED */")

open(p, 'w', encoding='utf-8').write(s)
PYEOF
OUT=$(run_probe)
expect_fail "撤掉 ①+②（多窗口串位）" 2 "$OUT"

echo ""
echo "=============================================="
echo "R5 撤掉 index.html 里的 <script> 引入"
echo "=============================================="
cp "$BACKUP/titlebar-actions.js" "$JS"
python3 - "$HTML" <<'PY'
import sys
p = sys.argv[1]
s = open(p, encoding='utf-8').read()
old = '<script src="static/js/titlebar-actions.js"></script>'
if old not in s:
    print("!! 没找到 script 引入")
    sys.exit(2)
s = s.replace(old, '<!-- REVERTED -->')
open(p, 'w', encoding='utf-8').write(s)
PY
OUT=$(run_probe)
expect_fail "撤掉 script 引入" 8 "$OUT"

echo ""
echo "=============================================="
if [ "$FAILED" -eq 0 ]; then
  echo "🎉 五重反向验证全部生效（探针不是假绿）"
else
  echo "🚨 有反向验证未生效 —— 探针存在假绿"
fi
echo "=============================================="
exit $FAILED
