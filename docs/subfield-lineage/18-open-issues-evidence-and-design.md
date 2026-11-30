# 仍开放的 6 项问题：证据与修复思路（`61e75ef`）

- 日期：2026-11-30 14:30
- 被测：`origin/dev2` = `61e75ef`
- 面向：开发团队（gpt）
- 用途：**只列仍开放的问题**；已关闭项（P0-5、F3、F4）不再重复，仅在 §1 状态表标注
- 口径：代码可复现写「证据」，本次跑出写「实测」，方案写「思路」

---

## 0. 一句话

**实测下来，血缘判定能力已经可用，卡住的是三件事：真实语料上 `PRUNE` 仍为 0 条；`inventory_complete` 会假报完整（唯一能直接致误删）；结论有两条口径且彼此矛盾。**

---

## 1. 状态总表

| 编号 | 问题 | 状态 | 优先级 | 阻断什么 |
|---|---|---|---|---|
| **R-1** | 真实语料 `PRUNE` 仍为 0 条 | ⬜ OPEN | **P0** | 「哪些可裁」无产出 |
| **R-2** | `inventory_complete` 假报完整 | ⬜ OPEN | **P0** | **可直接致误删** |
| **R-3** | 两套结论并存且矛盾 | ⬜ OPEN | P0 | 结论不可追责 |
| **R-4** | 前端未接新结论 | ⬜ OPEN | P1 | 用户可见收益为 0 |
| **R-5** | `UNKNOWN` 无缺口清单 | ⬜ OPEN | P1 | 接入成本不可估 |
| **R-6** | `from_json` 键集合未拆 | ⬜ OPEN | P1 | 一类形态判不了 |
| — | 三个红测 | ✅ CLOSED | — | `996 passed / 0 failed` |
| — | 构造函数内取键（F3） | ✅ CLOSED | — | k1 KEEP / k2 PRUNE |
| — | `json_tuple`（F4） | ✅ CLOSED | — | 键级可判，含 WHERE 安全 |

**准召背景**：全量语料的端到端召回 / 条件召回 / 精确率见 **[17-corpus-61e75ef.md](./17-corpus-61e75ef.md)**（1188 份 SQL）。本文 §2.1 的 7 份抽样（44 个 (列,键) 真值对）只用于定位 R-1 的局部现象：误 `PRUNE` **0.0%**、召回 **59.1%**、`PRUNE` 产出 **0 条**。两者不矛盾——全量口径含大量解析失败与超限文件，抽样口径只看含字面量取键的文件。

---

## 2. R-1（P0）真实语料上 `PRUNE` 仍为 0 条

### 2.1 现象（实测）

| 用例 | 真实键 | 虚构键 `$.zz_fake_*` |
|---|---|---|
| 被整列直接投影的列 | `KEEP` | **`KEEP`** |
| 被 `json_tuple` 读取、同时整列塞进构造函数的列 | `UNKNOWN` | `UNKNOWN` |

**两个方向都拿不到 `PRUNE`**：真实键没有一条被判可裁；虚构键（确定未被读、也确实不存在）同样判不出来。

### 2.2 根因 A：整列逃逸把键级结论整体压平

真实写法（已脱敏，形态保留）：

```sql
to_json_exclude_empty(named_struct(
    ...
   ,'exp_params', video_stat_exp_params          -- ← 整列塞进构造函数
))

lateral view json_tuple(video_stat_exp_params,'k1',…,'k19') exp as k1,…,k19
```

同一列同时有「19 个键被读取」与「整列被塞进构造函数并落表」。引擎因此给出 `UNKNOWN`。

**这里有两个可改进点**：

1. **状态错位**：整列逃逸是**确定证据**（整列都传下去了 → 所有键必须保留），应给 `KEEP`，不应给 `UNKNOWN`。现在把「确定的保留」表达成「不知道」，既不可解释，也掩盖了真实原因。
2. **键级信息被丢弃**：19 个键的读取证据已经存在（`json_tuple` 已能键级判），却因为同列存在整列逃逸而整体作废。

### 2.3 根因 B：整列直接投影时，所有键（含虚构键）都 `KEEP`

```sql
select style_type …        -- 整列投影到目标列
```

此时 `$.k` 与 `$.zz_fake` 都判 `KEEP`。**结果正确**（整列都要留），但**信息量为零**：它无法区分「这个键真的被用了」与「这个键压根不存在」。

对裁剪场景，这个区别恰恰是要害：报告若只写「全部 KEEP」，治理方无法判断「是不是漏分析了」。

### 2.4 思路：三态拆分（`KEEP_WHOLE` / `KEEP_MIXED` / `UNKNOWN`）

| 状态 | 含义 | 判定条件 |
|---|---|---|
| `KEEP_WHOLE` | 整列依赖，键级不可判 | 存在整列逃逸，**且该列无任何键级读取证据** |
| `KEEP_MIXED` | 已知键各有结论，未知键必须保留 | 存在整列逃逸，**但同时存在键级读取证据** |
| `KEEP` | 该键被值/行集依赖 | 字面量取键且进入最终结果或筛选 |
| `PRUNE` | 该键确定未被使用 | 无整列逃逸 + 键集合闭合 + 无读取证据 |
| `UNKNOWN` | 证据不足 | 仅剩「解析未完成 / 动态路径 / 黑盒 UDF」 |

**关键改动**：

1. 整列逃逸不再一票压平，而是转成 `KEEP_WHOLE` / `KEEP_MIXED` 标注
2. `KEEP_MIXED` 下，已知键照常给 `KEEP` / `PRUNE`，未知键继承 `KEEP_WHOLE`
3. **`PRUNE` 的必要条件改为「该列无任何整列逃逸」**（硬约束，宁可不给）
4. `reason` 枚举化：`WHOLE_PROJECTION` / `WHOLE_CONSTRUCTOR` / `WHOLE_UDF` / `WHOLE_PREDICATE` / `DYNAMIC_KEY` / `PARSE_INCOMPLETE`

### 2.5 验收（三条，全部可测）

| # | 判据 |
|---|---|
| 1 | 上例中的 19 个 `json_tuple` 键**全部出现**在 `pruning.entries`；投影内的 `KEEP`，未使用的 `PRUNE` |
| 2 | 真实语料上至少产出 **1 条经人工复核为真**的 `PRUNE` |
| 3 | 虚构键 `$.zz_fake_*` 在**无整列逃逸**的列上不得判 `KEEP`（应为 `PRUNE`） |

---

## 3. R-2（P0）`inventory_complete` 假报完整

### 3.1 现象（实测，三组对照）

同一份 SQL：

| 请求 | `inventory_complete` | `note` | 结论 |
|---|---|---|---|
| 无键目录、不传 `paths` | `false` | 「只检查了从 SQL 查到的键…」 | ✅ |
| **无键目录、显式传 `paths`** | **`true`** | **`null`** | ❌ **假报** |
| 有键目录（`json_paths`） | `true` | `null` | ✅ |

### 3.2 为什么这是唯一能直接致误删的

`inventory_complete=true` 的语义是「这一列的键清单是完整的」。下游若据此把「未出现在报告里的键」当作不存在，就会删掉真实在用的键。

而第二种请求里，引擎**从未拿到任何清单**——它只知道调用方点名的那几个键。

文档自身也写了「没有目录时…未返回的键不等于可剪」，与字段语义直接冲突。

### 3.3 思路（硬性两条）

1. `inventory_complete` **仅当** `source_schemas[表].json_paths[列]` 存在且 `complete=true` 时为 `true`；其余一律 `false`
2. **`inventory_complete=false` 时，`PRUNE` 必须降级为 `UNKNOWN`**（并在 `gaps` 标 `NO_KEY_INVENTORY`）

### 3.4 验收

| 输入 | 期望 |
|---|---|
| 无目录 + `paths` | `inventory_complete=false`，**无 `PRUNE`**，`gaps=["NO_KEY_INVENTORY"]` |
| 有目录 + `complete=true` | `inventory_complete=true`，允许 `PRUNE` |

---

## 4. R-3（P0）两套结论并存且矛盾

### 4.1 现象（实测，同一请求）

```
review.candidate_assessment : k1=OBSERVED,  k2=NOT_OBSERVED_NEEDS_VALIDATION
pruning.entries            : k1=KEEP,      k2=PRUNE
```

一个说「需人工验证」，一个说「可删」。两条结论出现在同一个响应体里。

### 4.2 风险

`PRUNE` 可直接指导删数据，`NOT_OBSERVED_NEEDS_VALIDATION` 只是「请人工确认」。二者并存 → 出事无法界定按哪条执行。

### 4.3 思路

| 步骤 | 内容 |
|---|---|
| 1 | 确立**单一结论源**：`pruning` 为对外结论 |
| 2 | 旧 lane 标 `deprecated: true` + `superseded_by: "pruning"` |
| 3 | 提供词汇映射表（`OBSERVED↔KEEP`、`NOT_OBSERVED_NEEDS_VALIDATION↔PRUNE`、`UNKNOWN↔UNKNOWN`）写入契约文档 |
| 4 | **冲突时降级**：若两 lane 对同一键结论冲突，该键强制 `UNKNOWN` 并记冲突诊断（宁可不给结论，不可给矛盾结论） |

### 4.4 验收

对同一键，响应中不存在「一个说可删、一个说必须留」的组合。

---

## 5. R-4（P1）前端未接新结论

**证据**：`grep -rn "pruning_targets\|pruning\.entries" frontend/src` → **0 命中**；后端已定义（`subfield_controller.py:43/61`）。

**影响**：用户在页面拿不到 `KEEP`/`PRUNE`/`UNKNOWN`，本轮修复的**用户可见收益为 0**。

**成本估算**：请求体接入 0.5 人日 + 三态渲染含证据行号 1 人日 + 旧结论隐藏 0.5 人日 + 回归 0.5 人日 ≈ **2.5 人日**。

**判断：成本低，建议做。** 若暂不做，应在页面显式标注「本页不提供可裁结论，请使用 API」，避免用户把旧页面结论当作裁剪依据。

---

## 6. R-5（P1）`UNKNOWN` 无缺口清单

**证据**：`pruning.entries[]` 字段为 `source / column / path / status / reason / evidence`，**无 `gaps`**。`UNKNOWN` 的 `reason` 仅两类泛化话术：

```
「这个路径可能被尚未解析清楚的 SQL 或函数使用，不能确认可剪。」
「没有完整追清最终结果的来源，不能确认可剪。」
```

**影响**：用户看到 `UNKNOWN` 只能整列传人工；「新表接入小时级」无法估算，因为不知道补什么能变可判。

**思路**：`entries[].gaps` 枚举化：

```json
{"gaps": ["NO_KEY_INVENTORY", "WHOLE_UDF_UNRESOLVED", "DOWNSTREAM_NOT_TRACED", "DYNAMIC_PATH", "PARSE_INCOMPLETE"]}
```

**验收**：每个 `UNKNOWN` 至少带 1 个 `gaps` 码，且码含义写进契约文档。

---

## 7. R-6（P1）`from_json` 键集合未拆

**证据**：

```sql
from_json(e.payload,'struct<k1:string,k2:string>')
→ k1=UNKNOWN, k2=UNKNOWN
```

schema 字符串里键集合是**确定的**，属可拆形态（与已关闭的 F3/F4 同类）。

**思路**：解析 schema 字符串取字段名作为候选键；同时校验「schema 是否可能容纳未列出的键」（如 `map<string,string>` 则不可拆）。

**验收**：上述形态下 `k1` 有确定结论（`KEEP` 或 `PRUNE`），且 `map<…>` 形态仍保持 `UNKNOWN`。

---

## 8. 建议修复顺序

| 序 | 项 | 理由 |
|---|---|---|
| 1 | **R-2** `inventory_complete` | 唯一能直接致误删；改动最小（两处判定） |
| 2 | **R-1** 三态拆分 | 决定「可裁」有无产出；工作量最大 |
| 3 | **R-3** 单一结论源 | 结论可追责；改动中等 |
| 4 | **R-5** `gaps` | 让 R-1 的 `UNKNOWN` 可行动；成本低 |
| 5 | **R-6** `from_json` | 补齐可拆形态；独立改动 |
| 6 | **R-4** 前端接入 | 用户可见收益；可与其他项并行 |

**R-2 与 R-1 必须同批交付**：R-1 会新增 `PRUNE` 产出，而 R-2 未修时这些 `PRUNE` 可能出现在「清单不完整」的请求上——**先修 R-2 再放开 R-1，否则风险放大。**

---

## 9. 复现

| 项 | 值 |
|---|---|
| 引擎 | `/tmp/wtdev2b`（`61e75ef`）+ `/tmp/venv1126` |
| 测试 | `996 passed / 0 failed`（`SQL_LINEAGE_DB` 必须可写） |
| 脚本 | `/tmp/dev2b_score.py`（准召）、`/tmp/dev2b_detail.py`（虚构键 + 召回缺口）、`/tmp/dev2b_check.py`（P0 逐条）、`/tmp/jt_diag2.py`（`json_tuple` 语法变体）、`/tmp/jt_real.py`（真实语料诊断） |
| 语料 | 5 表语料包 + 下游采集包（均不入库、不在本文引用来源） |
| 与 17 号的关系 | 17 号给**全量准召**（1188 份）；本文给**仍开放项的定位证据与修复思路**。两者基准同为 `61e75ef` |
