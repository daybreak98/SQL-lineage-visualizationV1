# 全量语料准召 + 5 项新 P0 复核（分支 `origin/dev2` @ `61e75ef`）

> ## 版本声明（本文件所有结论的唯一基准）
>
> | 项 | 值 |
> |---|---|
> | **被测分支** | **`origin/dev2`** |
> | **被测提交** | **`61e75ef`**（`Document the standalone lateral pruning safety fix for DS`，2026-11-30 10:43） |
> | 对照基线 | `55c405a`（本文 16 号文档的基准）与 `origin/master` = `9d135e4` |
> | sqlglot | 30.31.0 锁定 |
> | 语料 | 三个生产包，**1188 份 SQL、44.3 万行**（未做内容去重；同内容多任务版本各自计一） |
> | 方言 | 全部 `hive` |
> | 环境 | `/tmp/wtdev2b`（`61e75ef`）+ `/tmp/venv1126` |
> | 复现 | `/tmp/b_prec_recall.py`（准召）、`/tmp/b_final.py`（条件召回 + 精度）、`/tmp/b_reverify.py`（5 项 P0）、`/tmp/b_fixed.py`（已修复项）、`/tmp/b_jt.py`（json_tuple） |
>
> **本文只写 `61e75ef` 上仍然成立的结论。已在 `61e75ef` 关闭的项，列在 §3 供核对，不再作为待办。**

---

## 0. 一句话

**在 `61e75ef` 上：端到端召回 44.0%，解析成功文件的条件召回 83.2%，精确率 100%（零假阳性，5087 条样本）。**

**差距不在识别能力，而在「语料进不来」**：1188 份里有 142 份解析失败 + 40 份超 64KB 上限，这两类合计吞掉 **6404/12518 = 51%** 的键读取。

---

## 1. 准召实测

### 1.1 端到端（全部文件，不做任何预处理）

| 语料 | 文件 | 文本 GJO | 引擎 EXTRACT | 召回 |
|---|---|---|---|---|
| 页面血缘全量 | 452 | 8461 | 3279 | **38.8%** |
| 表 2 下游 | 586 | 3235 | 2117 | **65.4%** |
| 表 1/4/5 下游 | 150 | 822 | 118 | **14.4%** |
| **合计** | **1188** | **12518** | **5514** | **44.0%** |

### 1.2 条件召回（只统计解析成功的文件）

| 语料 | 解析成功 | 这些文件内 GJO | EXTRACT | 条件召回 |
|---|---|---|---|---|
| 页面血缘全量 | 361 / 452 | 3387 | 3026 | **89.3%** |
| 表 2 下游 | 532 / 586 | 2365 | 1943 | **82.2%** |
| 表 1/4/5 下游 | 100 / 150 | 362 | 118 | **32.6%** |
| **合计** | **993 / 1188** | **6114** | **5087** | **83.2%** |

**关键对照**：端到端 44.0% vs 条件 83.2%。**同一套识别能力，中间差了 39 个百分点，全部损失在「能不能进分析」这一层。**

### 1.3 精度：零假阳性

对 **5087 条 `EXTRACT` 使用点**逐条回查原文行号：

| 校验 | 结果 |
|---|---|
| 行号指向的行确实含 `get_json_object` | **5087 / 5087 = 100.0%** |
| 键名字面量出现在同一行 | 4571 / 5087 = 89.9% |
| 假阳性 | **0** |

剩余 10.1% 是「函数与键名跨行书写」或「键名通过变量拼接但在同一表达式内」，不是错误。**精度侧可以认为没有改进空间。**

### 1.4 状态自评（`analysis_status`）

| status | 文件数（1135 份可送分析） |
|---|---|
| `ANALYSIS_INCOMPLETE` | **1121（98.8%）** |
| `NO_JSON_USE_IN_SCOPE` | 8 |
| `JSON_USE_OBSERVED` | **4** |
| `NO_ANALYZABLE_SQL` | 2 |

同一批文件实际产出 5087 条取键 —— 见 §2.5。

---

## 2. 五项新 P0 在 `61e75ef` 上的复核（全部仍开放）

> 五项都在 `55c405a` 记录过（见 `16` 号文档）。本节是**在 `61e75ef` 上的重新测量**，确认没有因 54 个新提交而被间接修复。

### 2.1 P0-C 64KB 硬上限 → 41% 的键读取零分析（**仍开放**）

| 项 | `55c405a` | `61e75ef` |
|---|---|---|
| 超限文件数（页面血缘） | 43 | **43** |
| 超限文件内含 GJO | 4504 | **4431** |
| 提交结果 | 422 `string_too_long` | **422 `string_too_long`**（实测） |

三个包合计：**40 份文件超限，吞掉 5136 次取键**。

### 2.2 P0-D 多任务拼接 → 22 倍丢失（**仍开放**）

同一份 1333 行、6 任务的真实文件：

| 口径 | `55c405a` | `61e75ef` |
|---|---|---|
| 整包一次提交 | EXTRACT = 2 | **EXTRACT = 2** |
| 按任务标记切开逐块 | EXTRACT = 44 | **EXTRACT = 44** |
| 比值 | 22.0× | **22.0×** |

### 2.3 P0-E JSON 读取写在 `create temporary macro` 宏体内 → 整文件归零（**仍开放，且有扩大**）

| 项 | `55c405a` | `61e75ef` |
|---|---|---|
| 含 macro 且 ≤64KB 的文件 | 33 | **39** |
| 其中 GJO | 955 | 974 |
| EXTRACT | 671 | 690 |
| 召回 | 70.3% | **71.0%** |
| **零召回文件数** | **6** | **11** |

单个样例仍为 `parsed=False`，`0 根 / 0 EXTRACT`，未决 `PARSE_ERROR + UNSUPPORTED_MACRO_DEFINITION`。

**零召回从 6 涨到 11**，说明这个形态在语料里不是孤立个例。

### 2.4 P0-F 派生表内 `UNION ALL` → 列绑定失败（**仍开放**）

| 输入 | `61e75ef` |
|---|---|
| `… from (select p from db.a) x` | ✅ EXTRACT = 1，`JSON_USE_OBSERVED`，0 未决 |
| `… from (select p from db.a union all select p from db.b) x` | ❌ **EXTRACT = 0**，`UNION_ALL_TYPE_COERCION_UNVERIFIED` + `UNKNOWN_JSON_INPUT` |

同一列，只加一层 `union all` 子查询就绑不上。**`61e75ef` 的 54 个提交里有多条是 UNION 相关（"Restrict guarded reads to reachable tagged UNION branches"、"guard mixed branch coercion"），但这条最小复现依然失败。**

### 2.5 P0-G `analysis_status` 恒为「未完成」（**仍开放**）

| 项 | `55c405a` | `61e75ef` |
|---|---|---|
| `ANALYSIS_INCOMPLETE` 占比 | 402/409 = 98.3% | **1121/1135 = 98.8%** |
| 同批文件实际产出取键 | 3279 | **5087** |

噪声未决（页面血缘 452 份）：`UNSUPPORTED_STATEMENT` 2024、`POSSIBLE_OUTPUT_ALIAS` 687、`CROSS_STATEMENT_BINDING_UNVERIFIED` 295。

---

## 3. 已在 `61e75ef` 关闭的项（供核对，不再列为待办）

本机实测确认关闭：

| 项 | 验证 |
|---|---|
| **后端 3 个红测** | `996 passed / 0 failed`（`55c405a` 是 `730 passed / 3 failed`）✅ |
| **G-01 `CREATE VIEW` 带列注释** | `CREATE OR REPLACE VIEW v (c1 COMMENT 'a') AS SELECT get_json_object(...)` → **EXTRACT = 1，0 未决** ✅ |
| **hive 方言不可评审** | hive + `pruning_targets` → `k = KEEP`、`z = PRUNE` ✅ |
| **顶层 `UNION ALL`** | `insert … select … union all select …` 两支各自取键 → **EXTRACT = 2** ✅ |
| **`json_tuple` 键级结论（合成样例）** | 未限定列 / 表别名限定 / 带 WHERE 三种写法均 `k1=KEEP, k2=KEEP, k3=PRUNE` ✅ |
| **F3 `to_json(named_struct(...))`** | 由兄弟批次 `14` §7 记录关闭 |

### 3.1 但有一处需备注：`json_tuple` 在真实语料上仍为 `UNKNOWN`

合成样例通过 ≠ 真实文件通过。对一份含 19 键 `lateral view json_tuple` 的真实文件实测：

```
$.ad_item_id        UNKNOWN   这个路径可能被尚未解析清楚的 SQL 或函数使用，不能确认可剪。
$.ad_business_type  UNKNOWN   …（6 个抽查键全部 UNKNOWN）
```

`targets.inventory_complete = true`，说明不是缺键目录的问题，是**周边上下文**（UNION / 派生表 / 宏）把它拖回 `UNKNOWN`。**这与 `14` §7.2 的记录一致。**

---

## 4. 仍开放的 P0 汇总（`61e75ef`，按「召回损失 × 修复成本」排序）

| 优先 | 编号 | 问题 | 本分支实测损失 | 成本 |
|---|---|---|---|---|
| **1** | **P0-C** | 64KB 硬上限，无分片 | **40 份文件 / 5136 次取键零分析**（41%） | 低（批处理层切块） |
| **2** | **P0-D** | 多任务拼接丢失 | 单文件 22×；409 份中 12 份提升，个别 0→20 | 低（同一修法） |
| **3** | **P0-G** | 未决不分级，状态恒未完成 | 98.8% 文件状态失真 | 低（分类表） |
| 4 | P0-E | macro 宏体内 JSON 读取 | 11 份文件零召回 | 中 |
| 5 | P0-F | 派生表内 UNION ALL | 21 份文件召回 <20% | 中 |
| 6 | P0-1 | 两条结论车道并存 | 同键 `OBSERVED` vs `KEEP/PRUNE` | 低（择一） |
| 7 | P0-3 | `inventory_complete` 假报完整 | 无键目录 + 传 paths → `true`，`note: null` | 低（硬约束） |
| 8 | P0-6 | `UNKNOWN` 无缺口清单 | reason 仅泛化话术，无 `gaps` 字段 | 低 |
| 9 | P0-2 | 前端未接 `pruning_targets` | `frontend/src` 零引用 | 中（约 2.5 人日） |
| 10 | P0-4 | 真实语料 `PRUNE` 仍不可达 | 整列投影锁定 | 高 |

**P0-1 / P0-3 补充证据（本节实测）**

```
旧车道 review.candidate_assessment : k1=OBSERVED, k2=OBSERVED, k3=NOT_OBSERVED_NEEDS_VALIDATION
新车道 pruning.entries             : k1=KEEP,     k2=KEEP,     k3=PRUNE

inventory_complete：请求只传 paths["$.k2"]、未提供任何键目录
                  → {"candidate_count": 1, "inventory_complete": true, "note": null}

UNKNOWN 的 entry：{"status":"UNKNOWN","reason":"…不能确认可剪。","evidence":[…]}
                  — 无 gaps 字段，用户不知道补什么能变可判
```

---

## 5. 结论与建议

**`61e75ef` 相对 `55c405a` 的进展是实的**：3 个红测清零、CREATE VIEW 可分析、hive 可评审、顶层 UNION 可分析、`json_tuple` 合成样例可给键级结论。条件召回 83.2% 说明**识别引擎本身已经够用**。

**但端到端只有 44.0%**，因为一半语料进不到识别环节。**这与识别能力无关，全是批处理层的三件事：**

1. 按任务标记切块（`-- ##### 任务 N/M`）→ 同时解决 P0-C 与 P0-D
2. `analysis_status` 的未决分级（`BLOCKING` / `NOISE`）
3. 结论车道择一（推荐 `pruning`），并把 `inventory_complete` 改成硬约束

**这三项都在批处理壳与状态机层，不动解析器，成本远低于继续打磨识别规则。**

---

## 6. 与其它批次的差异声明

| 文档 | 基准分支 | 与本文件的关系 |
|---|---|---|
| `15-production-corpus-recall.md` | `9d135e4`（master） | 语料同源，结论口径一致（46% vs 本文 44%，差异来自去重与超限处理） |
| `16-production-shapes-capability.md` | `55c405a` | 本文为其 5 项 P0 在 `61e75ef` 上的复核 |
| `14` §7 | `61e75ef` | 小样本手标（44 条）召回 59.1%；本文是全量正则代理（12518 条）44.0%，两者分母不同，不矛盾 |
