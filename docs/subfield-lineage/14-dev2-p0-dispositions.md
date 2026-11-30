# dev2 P0 处置 + 亚字段粒度拆分分析

- 日期：2026-11-30
- 被测：`origin/dev2` = `55c405a`
- 处置口径（用户裁决）：P0-1/P0-3/P0-5/P0-6 **保留**；P0-2 由实现方判断成本决定做/弃；**P0-4 由本文给出可拆分场景分析**

---

## 0. 一句话判断

**dev2 把「能不能判」修好了，没把「判完有没有用」修好。**

它新增的 `pruning_targets → KEEP/PRUNE/UNKNOWN` 是真的突破（一次解决 6 项结构缺口、且实测零误删）；但在真实语料上 **PRUNE 仍不可达**，根因不是算法，而是「整列消费」把键级结论整体压平成"整列保留"。

**其中一部分"整列消费"是伪的——键集合在语法树里已经确定（构造函数 / `json_tuple` / `from_json`），本可以拆到亚字段。这部分是本文的核心交付。**

> ⚠️ **本文写于 `55c405a`。`61e75ef` 已关闭其中 3 项（P0-5、F3、F4）。**
> **当前有效状态与最新准召见 §7；§1~§2 保留为原始记录。**

---

## 1. 六个 P0 的处置

| 编号 | 问题 | 处置 | 最新状态（`61e75ef`） |
|---|---|---|---|
| **P0-1** | 两套结论口径并存且可互相矛盾 | **保留**，交实现方给方案（§3） | ⬜ OPEN |
| **P0-2** | 页面未接新结论（能力不可用） | 由实现方判断成本（§5） | ⬜ OPEN |
| **P0-3** | `inventory_complete` 假报完整 | **保留**（硬性修改，§4） | ⬜ OPEN |
| **P0-4** | 真实语料 PRUNE 不可达 | **本文分析**：哪些可拆到亚字段（§2） | 🔶 **F3/F4 已关闭；F5 与整列锁定仍 OPEN**（§7.4） |
| **P0-5** | 3 个红测未修 | **保留** | ✅ **CLOSED**（996 passed / 0 failed） |
| **P0-6** | UNKNOWN 不给缺口清单 | **保留**（改法见 §4） | ⬜ OPEN |

---

## 2. P0-4 核心：哪些场景能拆到亚字段粒度

### 2.1 判据（两条，缺一不可）

> **① 键集合能由语法树确定**（字面量键 / schema 字符串 / 行列别名）
> **② 该列没有「整列逃逸」**（没有被整体投影、整体传黑盒、整体参与比较）

满足这两条 → 可以给键级结论。任一条不满足 → 最高只能到"整列"粒度。

### 2.2 可拆的四种形态

| # | 形态 | 键集合从哪来 | 当前 dev2 | 应该 |
|---|---|---|---|---|
| **F1** | `get_json_object(col,'$.k')` | 字面量 | ✅ 已拆 | 保持 |
| **F3** | `to_json(named_struct('k', get_json_object(col,'$.k')))`、`json_clean(to_json(...))` | 内层字面量键 | ✅ **`61e75ef` 已拆**（k1 KEEP / k2 PRUNE） | 保持 |
| **F4** | `lateral view json_tuple(col,'k1',…,'kN')` | 列别名即键集合 | ✅ **`61e75ef` 已拆**（19 键可判，含 WHERE 安全性） | 保持 |
| **F5** | `from_json(col, 'struct<k1:string,k2:string>')` | schema 字符串 | ❌ 整列 | **按 schema 给键** |

**F3 的典型真实写法**（已在语料中出现）：

```sql
to_json_exclude_empty(
  named_struct('st_merge_array', get_json_object(common_stid, '$.st_merge_array'))
) AS stid_json
```

这里键集合是一个元素 `{st_merge_array}`，却被判为"整列消费"。**这是纯粹的信息损失，不是安全所需。**

### 2.3 不可拆的四种形态

| # | 形态 | 为什么不可拆 |
|---|---|---|
| **F2** | 整列传黑盒 UDF：`generic_clean(col)`、`photo_id_decrypt(get_json_object(col,'$.k'))`（外层再包一层） | 函数内部读了哪些键不可见；除非提供同版本 UDF 定义 |
| **F7** | 整列投影进目标表：`select style_type` | 本作业内确实只能"整列"；键级要等下游作业，属多跳 |
| **F8** | 整列参与谓词：`WHERE length(col) > 0`、`col LIKE '%x%'` | 依赖的是整列值域，任何键都可能影响 |
| **F9** | 动态键：`get_json_object(col, concat('$.', v))` | 编译期无法枚举 |

### 2.4 语料普查（22 份真实 SQL，按出现次数）

| 形态 | 次数 | 可否拆 |
|---|---|---|
| F1 直接取键 | **50** | ✅ 已拆 |
| F2 整列传 UDF | **21** | ❌ |
| F3 构造函数内取键 | **7** | ✅ **可拆但未拆** |
| F4 `json_tuple` | 1 调用（单次携带 19 个键） | ✅ **可拆但未拆** |
| F5 `from_json` | 2 | ✅ **可拆但未拆** |

**结论：语料里"可拆但未拆"的部分 ≈ 7 处 F3 + 19 个 F4 键 + 2 处 F5。** 数量不大，但**集中在最重的几张大表上**（曝光/播放域），正好是治理优先级最高的一批。

### 2.5 收益估算（两份真实样本）

| 样本 | 现在 | 拆开后 |
|---|---|---|
| 某元素曝光表（5 键） | 3 KEEP + 2 UNKNOWN | **4 KEEP + 1 UNKNOWN**（`st_merge_array` 属 F3） |
| 某短视频播放表（19 键，`json_tuple`） | 0 可判 | **19 键全部可判**（`61e75ef` 已实现） |

### 2.6 给实现的修改建议（P0-4）

1. 把"整列 KEEP"拆成两个状态：
   - `KEEP_WHOLE`：真整列依赖（F2/F7/F8/F9）——阻止键级
   - `KEEP_MIXED`：已知键 + 部分整列逃逸——**允许对已知键给键级结论**
2. F3/F4/F5 直接由语法树产键级条目，不要先合并成"整列"再判定
3. `reason` 增加可枚举四码：`WHOLE_PROJECTION` / `WHOLE_UDF` / `WHOLE_PREDICATE` / `DYNAMIC_KEY`
4. 验收：
   - 元素曝光样本：`$.st_merge_array` 由 UNKNOWN → KEEP
   - 播放样本：19 个 `json_tuple` 键全部出现在 `pruning.entries`
   - 以上两条达成且**零误 PRUNE**

---

## 3. P0-1 建议方案（交实现方细化）

**问题**：同一键同时得到 `OBSERVED`（旧）与 `KEEP`（新）、`NOT_OBSERVED_NEEDS_VALIDATION`（旧）与 `PRUNE`（新）。

**方案要点**：

1. **单一结论源**：只保留 `pruning` 作为对外结论；`review.candidate_assessment` 标记 `deprecated`，并在响应里加 `superseded_by: "pruning"` 字段
2. **过渡期双写但只显示一份**：API 可同时返回两者，但响应顶层加 `verdict_lane: "pruning"`，前端只渲染该 lane
3. **词汇统一**：`KEEP` / `PRUNE` / `UNKNOWN` 与旧的 `OBSERVED` / `NOT_OBSERVED_NEEDS_VALIDATION` 建立显式映射表，写进契约文档
4. **禁止混用**：同一响应中若两个 lane 对同一键结论冲突，必须把该键降级为 `UNKNOWN` 并记一条冲突诊断（宁可不下结论，不可给矛盾结论）

---

## 4. P0-3 / P0-6 的硬性改法

### P0-3（`inventory_complete` 假报完整）

| 现状 | 要求 |
|---|---|
| 无键目录 + 显式 `paths` → `inventory_complete: true`, `note: null` | 该字段**只能**在提供 `json_paths` 且 `complete=true` 时为 true |
| — | 当 `inventory_complete=false` 时，**`PRUNE` 必须降级为 `UNKNOWN`**（硬约束） |
| — | `note` 必须写明缺什么：「未提供键清单，仅校验了点名路径」 |

### P0-6（UNKNOWN 无缺口清单）

`pruning.entries[].gaps` 必填，枚举化：

```json
{"gaps": ["NO_KEY_INVENTORY", "WHOLE_UDF_UNRESOLVED", "DOWNSTREAM_NOT_TRACED", "DYNAMIC_PATH"]}
```

**理由**：新表接入成本能否做到"小时级"，取决于能否回答"补哪一项就能从 UNKNOWN 变可判"。

---

## 5. P0-2 成本估算（供实现方决策）

| 改造点 | 成本 |
|---|---|
| 前端请求体加 `pruning_targets`（当前界面的"剪枝评审"入口改为发这个字段） | 0.5 人日 |
| UI 渲染三态（KEEP/PRUNE/UNKNOWN）+ 证据行号 + gaps | 1 人日 |
| 旧结论隐藏 / 标注 deprecated | 0.5 人日 |
| 回归：现有前端 214 个用例 + 新增 3~5 个 | 0.5 人日 |
| **合计** | **约 2.5 人日** |

**判断：成本低（2~3 天），建议做。** 不做的话，这次修复对用户可见收益为 0。

---

## 6. 复现

| 项 | 命令/脚本 |
|---|---|
| 三态判定验证 | `/tmp/dev2_prune.py`（文档示例）、`/tmp/dev2_real.py`（真实 ETL，双语料） |
| 误 PRUNE 安全测试 | `/tmp/dev2_p0.py`、星号/UDF/动态键对照 |
| 形态普查 | `/tmp/p04_refine.py`（22 份 SQL 计数） |
| 环境 | `/tmp/wtdev2`（`55c405a`）+ `/tmp/venv1126` |

---

## 7. 最新复检（`61e75ef`，2026-11-30 14:22）

> 本节替代 §1 的 P0 状态。**已关闭项不再列为待办**，只保留仍开放的问题。

### 7.1 版本变化

`55c405a → 61e75ef`：54 个提交、+3963/−152、41 个文件。提交主题集中在 JSON_TUPLE / generator / Hive 通配 / Spark GROUP BY ALL 的键级追踪。

### 7.2 准召实测（真实语料）

**样本**：7 份含字面量取键的真实 SQL，共 **44 个 (列, 键) 真值对**（真值 = SQL 文本中 `get_json_object(列, '$.键')` 的字面量键集合）。

| 指标 | 值 | 说明 |
|---|---|---|
| **误 PRUNE 率** | **0.0%（0/44）** | 被读的键从未被判为可删 —— 安全底线成立 |
| **召回**（被读键 → `KEEP`） | **59.1%（26/44）** | 分母是字面量取键数 |
| `PRUNE` 产出（真实键） | **0 条** | 真实语料仍无可裁结论 |
| `PRUNE` 产出（虚构键） | **0 条** | 连不存在的键也判不出可删 |

单文件分布：

| 文件 | 真值 | KEEP | 命中 |
|---|---|---|---|
| clk_elmt `__np` | 4 | 3 | 3 |
| show_page `__np` | 4 | 3 | 3 |
| play_photo `__np` | 14 | 3 | 3 |
| show_elmt `__np` | 4 | 3 | 3 |
| task `__np` | 5 | 3 | 3 |
| play_photo 主 | 5 | 3 | 3 |
| 某下游视图 | 8 | 8 | **8** |

**召回缺口主要来自两处**：`json_tuple` 形态在真实语料里仍为 `UNKNOWN`（`video_stat_exp_params` 11 条全 UNKNOWN）；整列投影导致的整列锁定（见 §7.4-P0-4R）。

### 7.3 已关闭（不再列为待办）

| 原编号 | 问题 | 关闭证据 |
|---|---|---|
| **P0-5** | 3 个红测 | **996 passed / 0 failed**（原 `730 passed / 3 failed`） |
| **P0-4 · F3** | 构造函数内取键被判"整列" | `to_json(named_struct('k1', get_json_object(p,'$.k1')))` → `k1=KEEP`、`k2=PRUNE` |
| **P0-4 · F4** | `json_tuple` 无法出键级结论 | 19 键全部可判：3 KEEP（投影内）+ 16 PRUNE；**且 `WHERE k2` 时 k2 正确判 KEEP** |

F4 安全性回归（重点）：

| 用例 | 结果 |
|---|---|
| `json_tuple` 单投影 k1 | k1=KEEP，k2/k3=PRUNE |
| `json_tuple` + `WHERE k2='x'` | k1=KEEP、**k2=KEEP**、k3=PRUNE ✅ |
| `json_tuple` 结果整体塞进 `named_struct` | k1=KEEP、**k2=KEEP**（保守）✅ |

### 7.4 仍开放的问题

#### P0-4R 真实语料上 `PRUNE` 仍不可达（新编号，替代原 P0-4）

**现象**：在真实 ETL 上，**真实键与虚构键都判不出 `PRUNE`**。而同一引擎在合成样例上可以给出 `PRUNE`。

**实测**

| 用例 | 真实键 | 虚构键 |
|---|---|---|
| 某曝光列（被整列投影） | KEEP | **KEEP**（`$.zz_fake_1`、`$.zz_fake_2`） |
| 某 `json_tuple` 列 | UNKNOWN | UNKNOWN |

**根因（两条，按影响排序）**

1. **整列投影锁死键级**：只要该列在任一处被整列消费，所有键（含不存在的键）统一 `KEEP`。真实 ETL 的大 JSON 列几乎都被整列透传，这是赛题 D5 的现场。
2. **`json_tuple` 在真实语料里仍 `UNKNOWN`**：合成样例可判，真实文件不可判——说明存在未覆盖的写法差异（行列别名、多列展开、嵌套 lateral）。

**为什么这是 P0**：它决定"哪些键可以裁"这条结论在生产上是 0 产出。§2.6 的 `KEEP_WHOLE` / `KEEP_MIXED` 分档仍需要落地——这是把"整列锁定"与"键级已知"区分开的唯一办法。

**验收**：真实 ETL 上至少产出一条**经人工复核为真**的 `PRUNE`；同时对虚构键不得给出 `PRUNE`（当前已满足）。

#### P0-4 · F5 `from_json` 仍未拆

```sql
from_json(e.payload,'struct<k1:string,k2:string>')
→ k1=UNKNOWN, k2=UNKNOWN
```

schema 字符串里的键集合是确定的，属可拆形态。

#### P0-1 两套结论口径并存（未修）

同一请求同时返回 `review.candidate_assessment` 与 `pruning.entries`，且结论词汇不同：

```
review : k1=OBSERVED, k2=NOT_OBSERVED_NEEDS_VALIDATION
pruning: k1=KEEP,     k2=PRUNE
```

改法见 §3（单一结论源 + `superseded_by` + 冲突降级 `UNKNOWN`）。

#### P0-2 前端未接新结论（未修）

`grep -rn "pruning_targets" frontend/src` → **0 命中**。后端 `pruning_targets` 已定义（`subfield_controller.py:43/61`），前端不发该字段。

**影响**：用户在页面拿不到 `KEEP/PRUNE/UNKNOWN`，这次修复对用户可见收益为 0。成本估算见 §5（约 2.5 人日）。

#### P0-3 `inventory_complete` 假报完整（未修）

| 请求 | `inventory_complete` | `note` |
|---|---|---|
| 无键目录、不传 paths | `false` | 「只检查了从 SQL 查到的键…」✅ |
| **无键目录、显式传 paths** | **`true`** | **`null`** ❌ |
| 有键目录（`json_paths`） | `true` | `null` ✅ |

**危害**：下游脚本信任该字段时，会把"没点名"的键当成不存在。**这是唯一能直接导致误删的一条。**

改法见 §4（无目录时不得为 true；为 false 时 `PRUNE` 必须降级 `UNKNOWN`）。

#### P0-6 `UNKNOWN` 无缺口清单（未修）

`pruning.entries[]` 字段为 `source/column/path/status/reason/evidence`，**无 `gaps`**。`UNKNOWN` 的 reason 仍是两类泛化话术，无法回答"补什么能变可判"。

改法见 §4（`gaps` 枚举：`NO_KEY_INVENTORY / WHOLE_UDF_UNRESOLVED / DOWNSTREAM_NOT_TRACED / DYNAMIC_PATH`）。

### 7.5 状态汇总

| 编号 | 状态 | 优先级 |
|---|---|---|
| P0-4R 真实语料 PRUNE 不可达 | ⬜ OPEN | **P0** |
| P0-3 `inventory_complete` 假报 | ⬜ OPEN | **P0**（唯一可致误删） |
| P0-1 两套口径并存 | ⬜ OPEN | P0 |
| P0-4 F5 `from_json` | ⬜ OPEN | P1 |
| P0-2 前端未接 | ⬜ OPEN | P1（成本 2.5 人日） |
| P0-6 `gaps` 缺失 | ⬜ OPEN | P1 |
| P0-5 三个红测 | ✅ CLOSED | — |
| P0-4 F3 构造函数 | ✅ CLOSED | — |
| P0-4 F4 `json_tuple` | ✅ CLOSED | — |

### 7.6 复现

| 项 | 值 |
|---|---|
| 引擎 | `/tmp/wtdev2b`（`61e75ef`）+ `/tmp/venv1126` |
| 脚本 | `/tmp/dev2b_score.py`（准召）、`/tmp/dev2b_detail.py`（召回缺口 + 虚构键）、`/tmp/dev2b_check.py`（P0 逐条） |
| 测试 | `996 passed, 0 failed`（`SQL_LINEAGE_DB` 必须指向可写路径，否则 collection 阶段即报错） |
