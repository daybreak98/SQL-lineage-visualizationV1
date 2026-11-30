# dev2 P0 处置 + 亚字段粒度拆分分析

- 日期：2026-11-30
- 被测：`origin/dev2` = `55c405a`
- 处置口径（用户裁决）：P0-1/P0-3/P0-5/P0-6 **保留**；P0-2 由实现方判断成本决定做/弃；**P0-4 由本文给出可拆分场景分析**

---

## 0. 一句话判断

**dev2 把「能不能判」修好了，没把「判完有没有用」修好。**

它新增的 `pruning_targets → KEEP/PRUNE/UNKNOWN` 是真的突破（一次解决 6 项结构缺口、且实测零误删）；但在真实语料上 **PRUNE 仍不可达**，根因不是算法，而是「整列消费」把键级结论整体压平成"整列保留"。

**其中一部分"整列消费"是伪的——键集合在语法树里已经确定（构造函数 / `json_tuple` / `from_json`），本可以拆到亚字段。这部分是本文的核心交付。**

---

## 1. 六个 P0 的处置

| 编号 | 问题 | 处置 |
|---|---|---|
| **P0-1** | 两套结论口径并存且可互相矛盾 | **保留**，交实现方给方案（方案要点见 §3） |
| **P0-2** | 页面未接新结论（能力不可用） | 由实现方判断成本；本节给成本估算 |
| **P0-3** | `inventory_complete` 假报完整 | **保留**（硬性修改，见 §4） |
| **P0-4** | 真实语料 PRUNE 不可达 | **本文分析**：哪些可拆到亚字段（§2） |
| **P0-5** | 3 个红测未修 | **保留** |
| **P0-6** | UNKNOWN 不给缺口清单 | **保留**（改法见 §4） |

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
| **F3** | `to_json(named_struct('k', get_json_object(col,'$.k')))`、`json_clean(to_json(...))` | 内层字面量键 | ❌ 判"整列读取"→ 整列 KEEP/UNKNOWN | **按键给 KEEP** |
| **F4** | `lateral view json_tuple(col,'k1',…,'kN')` | 列别名即键集合 | ❌ 整列 | **N 个键全部可判** |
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
| 某短视频播放表（19 键，`json_tuple`） | 0 可判 | **19 键全部可判** |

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
