# verify fixtures —— 回归用实机数据快照

## 铁律：输入类 fixture 必须入库，绝不放 `/tmp`

**背景（2026-12-04 踩坑）**：`verify_real_db_recovery.py` 原先默认读
`/tmp/fnprobe_out.json`。而 **`/tmp` 会被系统清理** —— 隔夜再开工时整个文件
消失 ⇒ 探针红 ⇒ 全量回归失败 ⇒ 误判成「代码坏了」。

`git stash` 对照已确认：这是**既有失败**，与当次改动无关。但它会持续污染回归结果，
所以已修正：

1. 默认路径改为仓库内 `verify/fixtures/real_db_snapshot.json`（随代码入库）
2. 缺件时**明确 SKIP 并打印重建命令**（返回 0），不再报红
3. `verify/nas_fetch_real_db.py --out` 也应指向仓库路径

## 目录清单

| 文件 | 用途 | 生成方式 |
|---|---|---|
| `real_db_snapshot.json` | v1.1.83「归档水位线漂移」复现数据（11/19~11/23 实机用电点） | `python3 verify/nas_fetch_real_db.py --out verify/fixtures/real_db_snapshot.json` |
| `real_snapshot_v11101.json` | v1.1.101 告警维度实机快照 | 已入库 |
| `cpu_stat_samples.json` | CPU 采样序列 | 已入库 |
| `dockermock/` | Docker 桌面发布的假数据 | 已入库 |
| `portmock/` | 端口提取假数据 | 已入库 |

## 区分「输入」与「输出」

- **输入类**（fixture / 基线快照 / 参照物）⇒ **必须入库**。放 `/tmp` 会被清理。
- **输出类**（截图 / 日志 / 临时 fpk）⇒ 运行时生成到 `/tmp` 没问题。

判定标准很简单：**这个文件是不是「跑之前就必须在」**。是 ⇒ 入库。
