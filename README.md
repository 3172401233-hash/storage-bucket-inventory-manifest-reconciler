# storage-bucket-inventory-manifest-reconciler

版本感知的 Bucket Inventory 对账器（Python 3.8+，仅标准库，完全离线）。

每日 inventory manifest 会为同一个对象 key 输出多行：多个历史 `version` 以及
`delete marker`。旧对账器“只按 key 去重”，会保留任意一行（通常是旧版本或
delete marker），把已删除/已取代的版本误当成当前对象。本工具按
`(key, version_id)` 维护完整版本谱系，合并多日清单快照与对象事件，计算
**对账时点实际可见的对象**、**陈旧条目**、**缺失对象/清单缺口**，并输出
**有序修复计划**；同时显式处理清单延迟、完全重复记录和跨天版本变化。

> **不访问真实 bucket**：本项目只读取本地 manifest/event 文件或内存中的
> dict 列表，不发起任何网络请求、不读取云凭据、不调用 S3/Bucket API，也不
> 执行任何删除/写入。`repair_plan` 中的命令仅为人工修复建议，不会被执行。

## 环境与测试

- 要求 Python 3.8.2+（代码在 Python 3.8.18 与 3.14 下均验证通过；未使用
  3.9+ 语法/标准库特性），无第三方依赖。
- 运行测试：

```bash
./run_tests.sh                       # 自动优先选择 python3.8
# 或显式：
python3.8 -m unittest discover -s tests -v
```

当前套件共 28 个用例，覆盖 version 跨天选新、delete marker 隐藏 key、
延迟清单事件推进、重复记录折叠、marker 被删除后旧版本恢复、修复顺序与
CLI 端到端流程。

## 快速开始

仓库自带一组覆盖全部场景的示例数据（`examples/`：3 天清单 + 事件流）：

```bash
python -m inventory_reconciler demo            # 中文文本报告
python -m inventory_reconciler demo --format json
```

示例在 `as_of=2026-12-05T08:00:00Z` 下的结论（也是 CLI 测试断言的基线）：

| 结果 | 数量 | 说明 |
| --- | --- | --- |
| 实际可见对象 | 5 | 含事件驱动的 `logs/app.log@v-l2`、纯事件的 `brand/new.txt@v-n1`、marker 被删后恢复的 `tmp/scratch.log@v-t1` |
| delete marker 隐藏 key | 1 | `docs/readme.txt` 当前为事件产生的 `dm-d2` |
| 陈旧条目 | 4 | 旧版本被取代 ×2、被 marker 取代 ×1、marker 被永久删除 ×1 |
| 缺失对象 | 2 | 延迟清单缺口 `inventory_lag` ×1、清单完全无 key `absent_from_manifest` ×1 |
| 重复折叠 | 额外 1 行 | `dup/demo.bin@v-dup1` 完全重复；事件重投 1 条按 `event_id` 去重 |
| 修复步骤 | 7 | P0→P5 全链路 |

## 对账本地文件

```bash
python -m inventory_reconciler reconcile \
  --manifest examples/inventory-2026-12-01.json \
  --manifest examples/inventory-2026-12-02.json \
  --manifest examples/inventory-2026-12-03.json \
  --events examples/events.json \
  --as-of 2026-12-05T08:00:00Z \
  --format text

# 机器可读结果落盘：
python -m inventory_reconciler reconcile \
  --manifest examples/inventory-2026-12-03.json \
  --events examples/events.json --format json --output /tmp/report.json
```

- `--manifest` / `--events` 均可重复传入，用于加载多日清单与多个事件文件。
- 支持格式：`.json`（顶层数组，或 `{"records|objects|entries|events": [...]}`）、
  `.jsonl`/`.ndjson`、`.csv`（表头），以及 gzip 压缩的上述格式
  （如 S3 Inventory 常见的 `inventory.csv.gz`）。
- `--as-of` 支持 ISO-8601（`Z`、`+08:00` 偏移）、`YYYY-MM-DD`、epoch
  秒/毫秒；缺省取所有输入时间的最大值（即“数据最新时刻”）。
- 也可 `pip install -e .` 后使用 `inventory-reconciler` 命令。

## 输入字段

字段名匹配大小写、下划线、连字符与驼峰（例如 `version_id`、`VersionId`、
`versionId` 等价）：

| 概念 | 接受的键名（节选） |
| --- | --- |
| 对象 key | `key`, `object_key`, `Key`, `ObjectName`, `object` |
| 版本 | `version_id`, `versionId`, `VersionId`, `VersionID`, `version` |
| ETag | `etag`, `ETag`, `Etag`, `e_tag` |
| delete marker | `is_delete_marker`, `IsDeleteMarker`, `DeleteMarker`, `delete_marker`（`true/1/yes/TRUE` 均可） |
| IsLatest 提示 | `is_latest`, `IsLatest`, `latest`, `is_current` |
| 库存时间 | `inventory_time`, `inventory_timestamp`, `inventory_date`, `snapshot_time`, `generated_at` |
| 事件时间/名称 | `event_time`/`EventTime`/`timestamp`；`event_name`/`EventName`/`type` |
| 事件操作/ID | `operation`/`op`；`event_id`/`id`/`notification_id` |

事件名按 S3 风格识别：`ObjectCreated:Put/Post/Copy/CompleteMultipartUpload`
→ 创建对象版本；`ObjectRemoved:DeleteMarkerCreated` → 创建 delete marker；
`ObjectRemoved:Delete`（带 `versionId`）→ 永久删除该版本。也支持显式
`operation`（`create_object` / `create_delete_marker` / `delete_version`）。

## 对账语义

1. **去重只针对完全相同的行**：按
   `(bucket, key, version_id, etag, delete_marker, is_latest, inventory_time)`
   指纹折叠重复记录并统计 `duplicates`；同一 `(key, version_id)` 在不同
   库存日重复出现是正常的每日快照观测，会合并为同一版本的多条 observation，
   不会被误删。事件优先按 `event_id`、否则按内容指纹去重（兼容至少一次投递）。
2. **版本谱系合并**：清单提供版本基线与 `IsLatest` 提示，事件提供精确的
   诞生/删除时间；事件按时间排序回放，更新版本类型、ETag 与 `removed_at`。
3. **当前版本判定（as-of 时点）**：候选版本须在 `as_of` 时已诞生且未被
   永久删除；排序键为 `(诞生时间[事件时间优先，否则首次清单观测时间],
   IsLatest 提示, version_id)`。`version_id` 是不透明字符串，绝不按字典序
   判断新旧。
4. **可见性**：当前版本是真实对象 → 进入 `visible_objects`；当前版本是
   delete marker → key 进入 `hidden_keys`，不可读；当前 marker 后来被
   `ObjectRemoved:Delete` 永久删除 → 前一个对象版本自动恢复为当前。
5. **清单延迟与缺口**：key 的最新清单时间早于最新事件时间时标记
   `manifest_lagged`；当前可见版本不在任何清单中时产出 `missing_objects`：
   - `inventory_lag`：清单中有该 key 的历史数据，但最新快照早于当前版本；
   - `absent_from_manifest`：清单中完全没有该 key（例如事件先于清单到达）。
6. **陈旧条目分类**（`stale_entries`，均为清单派生行）：
   - `superseded_version`：旧对象版本被更新的对象版本取代；
   - `superseded_by_delete_marker`：当前为 delete marker，旧对象不再可见；
   - `delete_marker_current`：该行本身就是当前 marker，不能当作对象返回；
   - `version_permanently_deleted`：事件确认该版本已被永久删除。
7. **旧逻辑对照**：报告用“输入顺序中每个 key 的第一行”复刻仅按 key 去重
   的旧行为，输出 `naive_dedup_errors`（`stale_version_chosen` /
   `deleted_key_reported_as_object` / `delete_marker_row_selected_as_object`），
   可直接量化修复收益。
8. **修复顺序**（`repair_plan`，按优先级并按 key 稳定排序、编号连续）：
   P0 标记 marker/无活跃 key 已删除 → P1 把当前指针重指到正确版本 →
   P2 回填延迟/缺失清单（重新 inventory 或 `ListObjectVersions`）→
   P3 清理已永久删除版本的派生索引 → P4 修复入库去重键
   `(bucket, key, version_id, inventory_time)`、禁止仅按 key 去重 →
   P5 用 `visible_objects` 重建索引并复跑对账校验。

## 输出契约

`ReconciliationReport.to_dict()` / `to_json()` 的顶层字段：

- `as_of` / `generated_at`：UTC ISO-8601 时间。
- `stats`：原始行数、去重数、key/版本数、重复计数、可见/隐藏计数、
  陈旧/缺失/误判/修复步骤计数等。
- `visible_objects[]`：`key, version_id, etag, creation_time, inventory_time,
  sources, manifest_covered, manifest_lagged, bucket`。
- `stale_entries[]`：`key, version_id, reason, detail, etag,
  inventory_time, is_delete_marker, record_count, suggested_action`。
- `missing_objects[]`：`key, version_id, etag, reason, detail,
  event_time, latest_manifest_time`。
- `repair_plan[]`：`order, code, priority, target_key, title, detail,
  related_versions`。
- `duplicates[]`、`naive_dedup_errors[]`、`hidden_keys[]`、`warnings[]`。

## 作为库使用

```python
from inventory_reconciler import reconcile_dicts, load_manifest, load_events, reconcile

# 1) 直接喂 dict（测试 / Notebook 最方便）
report = reconcile_dicts(manifest_rows, event_rows, as_of="2026-12-05T08:00:00Z")
print(report.to_json(indent=2))

# 2) 从本地文件加载（支持多文件、CSV/JSONL/gz）
from datetime import datetime, timezone

records = load_manifest(["examples/inventory-2026-12-01.json", "examples/inventory-2026-12-02.json"])
events = load_events("examples/events.json")
report = reconcile(records, events, as_of=datetime(2026, 12, 5, 8, 0, tzinfo=timezone.utc))

for obj in report.visible_objects:
    print(obj.key, obj.version_id, obj.etag)
for step in report.repair_plan:
    print(step.order, step.code, step.target_key)
```

## 目录结构

```
inventory_reconciler/
  models.py      # 数据模型、原因码、报告结构
  timeutil.py    # 多格式时间解析与 UTC 归一化（Python 3.8 兼容）
  loaders.py     # JSON/JSONL/CSV/gz 加载与字段别名归一化
  reconciler.py  # 版本谱系合并、当前版本判定、陈旧/缺失/旧逻辑对照
  repair.py      # 确定性修复顺序规划
  cli.py         # `reconcile` / `demo` 子命令与中文文本报告
  __main__.py    # python -m inventory_reconciler
tests/
  test_reconciler.py      # version / delete marker / 延迟清单等核心用例
  test_loaders_cli.py     # 格式加载与 CLI 端到端用例
examples/       # 三天清单 + 事件流（可直接 demo）
run_tests.sh
pyproject.toml
```

## 非目标与说明

- 本工具是**离线对账与修复规划器**，不连接真实 bucket，也不自动执行修复；
  实际回填/重建由人工或外部流水线按 `repair_plan` 执行。
- 暂不解析 Parquet 格式的 S3 Inventory（CSV/JSON/JSONL/gzip 已覆盖常见
  导出）；字段别名层可轻松扩展。
- 所有时间内部统一为 aware UTC；`version_id` 顺序仅依据时间与 `IsLatest`
  提示，避免对不透明版本 ID 做错误的字符串排序。
