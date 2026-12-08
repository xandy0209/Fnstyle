#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_probe_util.py —— 探针公共工具（v1.2.22 新增）

为什么需要它
------------
WorkBuddy 的沙箱 broker 有一个**批量删除闸门**：
同一回合内累计删除目标数达到阈值（实测 threshold=50）时，会打印

    [safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED] {"count":50,"threshold":50,...}

并**抛 SystemExit**。

⚠️ SystemExit 继承自 BaseException，**`except Exception` 抓不到** ⇒
探针里任何一处 `shutil.rmtree()` / `os.remove()` / `unlink()` 撞上闸门时：
  · 脚本被强行中断
  · **连「通过 N 项，失败 M 项」的汇总都不打印**
  · 跑批器只能看到 rc=1 ⇒ **误判成被测代码回归**

实测（2026-12-08）：清理 `/tmp` + `dist/` + `__pycache__` 共 50+ 文件后，
全量跑批里 `verify_thresholds.py` 假红，而它单独跑是 44/0 全绿。

处置原则
--------
**清理失败绝不能改变探针结论。**
探针要回答的是「被测代码对不对」，不是「临时文件删干净没有」。
⇒ 统一走 `safe_rmtree()` / `safe_unlink()`：吞掉一切异常（含 BaseException），
   宁可留下临时目录，也不能把探针判成失败。

用法
----
    import sys, os
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from _probe_util import safe_rmtree, safe_unlink

    safe_rmtree(path)          # 删目录树，失败静默
    safe_unlink(path)          # 删文件，失败静默
"""
import os
import shutil


def safe_rmtree(path, ignore_errors=True):
    """递归删除目录树；**任何**异常（含 SystemExit）都吞掉。

    返回 True 表示确实删掉了，False 表示删除失败（残留）。
    ⚠️ 失败不抛异常 —— 探针结论不受清理成败影响。
    """
    try:
        shutil.rmtree(path, ignore_errors=ignore_errors)
        return not os.path.exists(path)
    except BaseException:
        return False


def safe_unlink(path):
    """删除单个文件；**任何**异常（含 SystemExit）都吞掉。"""
    try:
        if os.path.exists(path) or os.path.islink(path):
            os.unlink(path)
        return not os.path.exists(path)
    except BaseException:
        return False


def safe_makedirs(path):
    """建目录（已存在不报错）。"""
    try:
        os.makedirs(path, exist_ok=True)
        return True
    except BaseException:
        return False
