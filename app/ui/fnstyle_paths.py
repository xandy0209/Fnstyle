#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# ---------------------------------------------------------------------------
# FnStyle —— 运行时路径解析（单一权威来源）
#
# 背景（v1.2.22 代码清理）
#   此前 **5 个模块各自抄了一份逐字符相同的 `_data_dir()`**：
#     · app/ui/history_collect.py      _data_dir()
#     · app/ui/monitor_thresholds.py   _data_dir()
#     · app/ui/power_tariff.py         _data_dir()
#     · app/ui/monitor_collect.py      _storage_data_dir()
#     · app/ui/monitor_alerts.py       _data_dir()
#
#   5 份实现完全相同（已用脚本逐字符比对确认），每份 13 行 ⇒ 65 行纯重复。
#   问题不是"行数多"，而是**口径会漂**：
#   将来要改解析顺序（比如加一个新环境变量、或调整 var 目录探测路径），
#   必须**同时改 5 处**，漏改任何一处就会出现
#   「阈值配置写进了 A 目录、告警状态写进了 B 目录」的诡异 bug。
#   ⇒ 抽成单一权威来源，本模块是唯一实现，其余模块一律引用。
#
# 解析顺序（与原 5 份实现完全一致，未做任何行为变更）
#   ① 环境变量 FNSTYLE_DATA_DIR → TRIM_PKGVAR（fnOS 应用中心注入）
#   ② 固定候选路径（按顺序取第一个存在且是目录的）
#        /var/apps/fnstyle/var
#        /usr/local/apps/@appcenter/fnstyle/var
#        <本文件所在目录>/../var
#   ③ 兜底 /tmp
#
# ⚠️ 兼容性约定
#   本模块**不改变**任何调用点的函数名与签名 ——
#   各模块仍保留自己的 `_data_dir()` / `_storage_data_dir()` 薄封装，
#   只是把实现委托给这里。
#   原因：`verify/verify_alerts_notify.py` 会 monkeypatch
#   `monitor_alerts._data_dir`（直接替换模块属性）来验证去抖状态持久化，
#   若直接把调用点改成 `fnstyle_paths.data_dir()`，
#   该 monkeypatch 就会**失效** ⇒ 回归变成假绿。
#   ⇒ 保留薄封装 = 保留可替换点，同时消除重复实现。
# ---------------------------------------------------------------------------

import os

# 应用名（fnOS 应用中心里的包名）。写死是为了避免各模块再各自拼路径。
APP_NAME = "fnstyle"

# 候选目录清单（按优先级）。
# ★ 前两个是 fnOS 标准安装位置；第三个是「相对本文件」的开发态兜底，
#   保证本地跑（仓库内 app/ui/）与 NAS 上跑（/usr/local/apps/@appcenter/fnstyle/ui/）
#   都能找到 var 目录。
_CANDIDATE_DIRS = (
    "/var/apps/%s/var" % APP_NAME,
    "/usr/local/apps/@appcenter/%s/var" % APP_NAME,
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "var"),
)

# 环境变量优先级（fnOS 应用中心注入 TRIM_PKGVAR；
# FNSTYLE_DATA_DIR 是本应用自定义的显式覆盖口，优先级更高）。
_ENV_KEYS = ("FNSTYLE_DATA_DIR", "TRIM_PKGVAR")

# 兜底目录：以上全都不存在时用它（保证调用方永远拿得到一个可写路径，
# 至少 /tmp 一定可写 ⇒ 不会因为拿不到目录而整条链路挂掉）。
_FALLBACK_DIR = "/tmp"


def data_dir():
    """返回本应用的运行时数据目录（绝对路径）。

    返回值一定存在且是目录；实在找不到时返回 "/tmp"。
    """
    for key in _ENV_KEYS:
        p = os.environ.get(key)
        if p and os.path.isdir(p):
            return p
    for cand in _CANDIDATE_DIRS:
        try:
            if os.path.isdir(cand):
                return os.path.abspath(cand)
        except Exception:
            continue
    return _FALLBACK_DIR


def data_path(*parts):
    """拼接数据目录下的子路径（parts 可为多个片段，自动用 os.path.join 连接）。

    例：data_path("monitor_alerts.json") → "<数据目录>/monitor_alerts.json"
    """
    return os.path.join(data_dir(), *parts)


if __name__ == "__main__":
    # 手工自检：直接跑本文件可打印当前解析到的数据目录。
    print(data_dir())
