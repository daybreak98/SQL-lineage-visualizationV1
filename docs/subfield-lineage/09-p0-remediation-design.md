# 亚字段血缘 P0 问题：分析与解决思路

- 日期：2026-11-30
- 依据：《P0 结构性问题排查 20261130》（8 项 P0）
- 目的：说清「为什么会这样」与「应该怎么改」，而不是逐条打补丁

---

## 0. 单一根因

> **本文的枢纽结论已单列为 P-1（最高优先）**：见 **[P1-read-vs-value-precondition.md](./P1-read-vs-value-precondition.md)**。


8 项 P0 表现形式不同，根因只有一条：

> **系统把「我能不能下这个结论」当成了「我要不要采这个事实」的前提。**

正确顺序应该是「先无条件采集事实，再按证据闭合度分档下结论」；现在是「形状不完美 → 连事实都不产出 → 判定层拿不到证据 → 全部 UNKNOWN」。

具体表现为三种错位：

| 错位 | 表现 | 对应 P0 |
|---|---|---|
| **形状错位** | 事实采集取决于 SQL 长什么样（单条 / 裸 SELECT / 无子句 / 无写目标） | P0-1、P0-4 |
| **方言错位** | 事实采集与结论取决于 `dialect == "spark"` | P0-2、P0-7 |
| **纯洁度错位** | 事实采集取决于「全库有没有任何未决」 | P0-3、P0-8 |

---

## 1. 已验证：一处「形状错位」修掉，INSERT/CTAS 立刻出结论

我在实验 worktree 上做了 4 处最小修改（不改架构），立刻验证了性质：

| # | 位置 | 改动 |
|---|---|---|
| 1 | `subfield.py:2230` | `check_projection` 接受 `exp.Insert` / `exp.Create`，不只看 `exp.Select` |
| 2 | `subfield.py:1782` | `mark_mixed_direct_extracts` 不再因 `row["target"] is not None` 跳过 |
| 3 | `subfield_review.py:92 / 144 / 241` | `_closed_direct_demands` / `_mixed_direct_demands` / 投影检查共 3 处，不再因 `mapping["target"] is not None` 拒绝 |

**改前 / 改后（同一条 SQL，仅换语句类型）**

| 语句 | 改前 | 改后 |
|---|---|---|
| 裸 SELECT | OBSERVED | OBSERVED |
| **INSERT … SELECT** | `UNKNOWN / PROTECTED_PATH_UNVERIFIED` | **`OBSERVED / LOCAL_OBSERVATION_ONLY`** |
| **CTAS** | `UNKNOWN` | **`OBSERVED`** |
| INSERT 无 JSON | `ANALYSIS_INCOMPLETE` | **`NO_JSON_USE_IN_SCOPE`** |

**这说明「写目标是哪个表」和「这个键有没有被读」在逻辑上完全无关**——现在却被当成拒绝理由。这也说明 P0-1 不是精度问题，是纯形状问题。

但仅此还不够：真实语料仍 `proj_only=False`，因为还有三件前置条件——多语句（P0-3）、`WHERE`/`DISTRIBUTE BY`（P0-1 的第二半）、未决（P0-8）。

---

## 2. 根本解法：把「两个问题」拆成两层

这是整份方案的枢纽。当前代码用同一个 `projection_only` 门同时回答两个不同的问题：

| 问题 | 剪枝需要吗 | 依赖什么 |
|---|---|---|
| **Q1 这个键被读了吗？** | **必须** | 只依赖「有没有取键事实 + 有没有动态使用证据」 |
| **Q2 读到的是不是就是落表值？** | 加分（值等价） | 依赖投影是否干净（无子句、无窗口、无多源、无 star） |

现在 Q2 的条件被当成 Q1 的前提，于是真实 ETL 连 Q1 都答不了。

**正确分层**

```
┌─ 观测层 (Observation)  —— 永不拒绝，只产事实
│    • 绑定结果（binding / binding_status）
│    • 读取事实（READ_LITERAL / READ_DYNAMIC / READ_WHOLE_COLUMN / READ_UNBOUND）
│    • 出处与坐标（source / column / path / position / json_path_position）
│    • 作用域归属（statement / scope / slot / carrier）
│    • 语句角色（ANALYSIS_TARGET / NEUTRAL / MACRO_DEF / UNSUPPORTED）
├─ 判定层 (Verdict)  —— 按证据闭合度分档，严格但不阻塞
│    • Q1 结论文档：这个键有没有被读
│    • Q2 标注：值等价是否已验证（旁注，不影响 Q1）
│    • 三档：可裁候选 / 不可裁 / 待追踪
└─ 表达层 (Presentation) —— 禁止静默
     • 每条结论必须带「判定范围」与「依据」
     • 「未知」不得显示为「未使用」
```

**关键收益**：Q1 与行集修饰（WHERE/GROUP/ORDER/LIMIT/DISTINCT/DISTRIBUTE BY）**无关**。把这些从 Q1 的前提里移除，真实 ETL 立刻可答。Q2 继续严格，但不阻止 Q1。

---

## 3. 逐项解法

### P0-1 形状门

**成因**：`check_projection` 被当作「是否要做投影闭环校验」，而实际上它同时决定了「是否要采集投影事实」。另外 `projection_only` 把「无子句」也纳入，放大了前置条件。

**解法**

1. 拆分两个开关：
   ```python
   collect_projection_facts   # 采集事实：只要 query 是 Query 就采
   value_equivalence_verified # Q2 标注：单 scope + 无子句 + 无窗口 + 无多源
   ```
2. `check_projection` 条件放宽为「有 query 且已解析」，不再看语句类型
3. `mark_direct_extracts` / `mark_mixed_direct_extracts` 改为**每个 scope 尝试一次**，由函数自身的严格条件决定是否产出（现在它们只在 `proj_only and len(scopes)==1` 时被调用）
4. 删掉所有 `target is not None` 的拒绝（写目标与读取事实无关）
5. `locally_reviewable_projection_only` 保留原义，但**只作为结论的置信标注**，不再决定事实是否采集

**验收**：`INSERT … SELECT`、`CTAS`、带 `WHERE` 的 `INSERT` 三者与等价裸 `SELECT` 的 Q1 结论一致；`unknowns` 为 0 时必须能出 `OBSERVED`。

---

### P0-2 hive 不可评审

**成因**：历史上 hive 走 macro/切片解析，语义被认为不可信，于是直接 `REQUIRES_SINGLE_SPARK_STATEMENT`。但实测 `create temporary macro jk(x) get_json_object(x,'$.k')` 展开正确、0 未决——这个前提已不成立。

**解法**：把「方言」换成「**解析路径 + 位置可信度**」。

```python
parse_path = PLAIN            # 整段 parse，位置可信
           | SLICES_MACRO     # 切片 + macro 展开，位置来自切片偏移，需回映校验
           | RECOVERED        # 回退解析，位置不可信
```

| parse_path | 是否允许下结论 |
|---|---|
| `PLAIN` | 允许 |
| `SLICES_MACRO` | 允许，但要求该 scope 的 macro 展开链全部可回溯（无 `UNKNOWN_FUNCTION` 落在展开体上） |
| `RECOVERED` | 只产事实，不产结论（位置不可信） |

同时删掉 `if self.dialect == "spark"` 包住证据生产的写法，改为按 `parse_path` 决定。

**验收**：同一 SQL 在 hive / spark 方言下 Q1 结论一致；`RECOVERED` 时明确输出「位置不可信，不给结论」。

---

### P0-3 会话语句阻断

**成因**：辅助语句被当成「分析目标」，且「多语句」被当成「跨语句绑定不可信」的充分条件。

**解法**：显式语句分类器（结构化，不用正则前缀）

```python
def statement_roles(statements):
    # NEUTRAL: exp.Set / exp.Command(ADD JAR|USE|RESET|MSCK...) /
    #          exp.Create(kind=FUNCTION) 且未被本次投影调用
    # MACRO_DEF: create temporary macro
    # ANALYSIS_TARGET: 最后一个 exp.Select / exp.Insert / exp.Create(TABLE)
    # UNSUPPORTED: 其他
```

规则：

1. `NEUTRAL` 静默跳过，**不产生未决**
2. 只有 `ANALYSIS_TARGET` 进入分析（多目标见下）
3. `CROSS_STATEMENT_BINDING_UNVERIFIED` 判据改为**「是否真有跨语句引用」**：
   - 记录每条语句调用的「未展开的外部对象」（临时函数 / macro / 临时视图）
   - 只有当这些对象**在另一条语句里被定义过、但本次没展开**时，才报跨语句未决
   - 纯 `set` / `add jar` / 注册型 `create function` + 一条自足的 `insert` → **0 未决**
4. 多个 `ANALYSIS_TARGET`（多 INSERT / 多目标）→ 各自独立产事实，`port` 的第一维 `statement` 已经能区分，无需报未决

**验收**：`set`×N / `add jar` / `create temporary function` / `create temporary macro` 任意组合 + 一条 `insert`，未决为 0；真实语料每文件 13~31 条降为 0。

---

### P0-4 顶层 UNION

**成因**：`merged = ... if not root else None`（`subfield.py:2458`）直接把根 scope 排除了；且 `UNION_ALL_TYPE_COERCION_UNVERIFIED` 无条件追加。

**解法**

1. 去掉 `if not root`，根 scope 也走 `positional_union_inputs`（该函数已含 `outer_columns` 检查，根 scope 天然为空）
2. `UNION_ALL_TYPE_COERCION_UNVERIFIED` 改为**条件触发**：仅当同一槽位各分支的值类型不一致（如一侧 `WHOLE_RAW`、一侧 `EXTRACT`、或 `WHOLE_RAW` 的来源列不同）时报；一致时只产 `union_branches` 事实
3. `UNION`（去重）与 `UNION ALL` 语义差别只影响行集，不影响 Q1；对它同样出 Q1 结论，Q2 标注为未验证

**验收**：4 种 union 形态（裸 / INSERT / 去重 / CTE 混合）根映射数 = 分支投影列数；同键在任一分支被字面量读取 → Q1 为「已读」。

---

### P0-5 「没读任何键」不可达

**成因**：`no_json_projection` 与 `check_projection`（P0-1 的形状门）绑在一起，而它本应是一个纯观测事实。

**解法**：产 `json_read_census` 事实，判定层再解释

```json
{
  "literal_reads": 3,
  "tuple_requests": 19,
  "whole_column_uses": 2,
  "unresolved_json_inputs": 4,     // 有 get_json_object 但列未绑定
  "dynamic_path_reads": 0
}
```

状态判定改为：

| 条件 | status |
|---|---|
| 未解析 | `ANALYSIS_INCOMPLETE` |
| `unresolved_json_inputs > 0` | **`ANALYSIS_INCOMPLETE`**（有疑似读取但绑不上，禁止说「没读」） |
| 全部为 0 | **`NO_JSON_USE_IN_SCOPE`** |
| 其余 | `JSON_USE_OBSERVED` |

**这是本方案唯一的硬安全不变式**：

> **`NO_JSON_USE_IN_SCOPE` 只能在没有「疑似读取但未绑定」时给出。**
> 有 `get_json_object` 调用但列绑不上 → 必须 `ANALYSIS_INCOMPLETE`，不得判「没读」。

**验收**：INSERT / CTAS / 带 WHERE 的 INSERT，在无任何 JSON 读取时给 `NO_JSON_USE_IN_SCOPE`；有未绑定读取时不给。

---

### P0-6 sqlglot 版本静默降级

**成因**：`requirements.txt` 写 `>=30.0.0`，代码里 `if sqlglot.__version__ != "30.31.0": 走裸 parse`，二者不一致且失败无声。

**解法（三层）**

1. **立刻**：`requirements.txt` 改 `sqlglot==30.31.0`（或加 `constraints.txt`），并在 CI 里断言
2. **健壮**：把版本相等判断换成**能力探测**
   ```python
   def supports_position_evidence(): ...   # 试解析一次并检查 meta
   ```
3. **可观测**：能力缺失时**显式降级诊断**，而不是静默
   ```python
   {"code": "POSITION_EVIDENCE_UNAVAILABLE", "engine": {...}}
   ```
   且此时所有「需要位置」的结论降级为 `UNKNOWN`，并在 UI 标注原因

**验收**：任意 sqlglot 版本下，系统要么工作，要么明确告知「位置证据不可用」；不得静默给出与 30.31.0 相反的结论。

---

### P0-7 作用域直读补丁对 INSERT 不触发

**成因**：`if event["tree"] is not root: return`。`tree` 是外层 `Insert`，`root` 是内层 `Select`，永不相等。

**解法**：用 `event["query"]` 判定，`tree` 只用于「不是 UDTF」这一条

```python
root = event["query"]
if type(root) is not exp.Select: return
```

同时两处默认限制要解耦：

| 现在 | 改成 |
|---|---|
| `scope_enabled` 仅 spark | 按 `parse_path` 与「投影可寻址」判断 |
| `explicitly_enabled` 需显式 env 才启用只读 hook | 只读 hook 与写范围解耦，默认启用 |

**验收**：INSERT + 裸 `get_json_object` 投影 + 正确 slot → `OBSERVED`；默认环境（不设任何 env）即可。

---

### P0-8 未决全局否决

**成因**：未决没有作用域，判定只能做「全库有无未决」的判断。

**解法**：未决作用域化 + 按作用域收敛

1. 每条未决补 `carrier`（源表 + 列）或 `statement/scope`（现有 `clause` / `inputs` / `expression` 大多已够，补字段即可）
2. 判定一个候选键时，只考虑三类未决：
   - 该 `carrier` 自身的未决
   - 该 `carrier` 传播路径上的未决
   - 「整表级」未决（无法归属到 carrier 的，例如 `PARSE_ERROR`）
3. 分档：

   | 情形 | 结论 |
   |---|---|
   | 该 carrier 有确定性字面量读取 | `OBSERVED` |
   | 该 carrier 有动态使用未决（路径不定 / 函数黑盒 / 未绑定输入） | `不可裁`（动态） |
   | 该 carrier 无任何未决、无读取 | `NOT_OBSERVED_NEEDS_VALIDATION` |
   | 该 carrier 有未绑定读，但无匹配键 | `UNKNOWN`（可能是它） |

4. `analysis_status` 改为分档计数 `{verified: N, dynamic: M, unknown: K}`；整体取最严重，但**不阻止局部结论**

**不变式（必须写成测试）**

- 「未使用」必须有 coverage 完整证据
- 「动态」优先于「未使用」
- **任何档位下 `N` 不得由 `U` 推导**
- 一条与提问键无关的未决，不得使该键的结论变为 `UNKNOWN`

**验收**：208 条未决的 SQL 上，那 2 个确实被读到的键给 `OBSERVED`；1 个确实没读的键给 `NOT_OBSERVED_NEEDS_VALIDATION`（附判定范围）。

---

## 4. 工作量与依赖

| 阶段 | 内容 | 工作量 | 依赖 |
|---|---|---|---|
| **T1 解锁** | P0-1 除「无子句」外的部分、P0-2、P0-6、P0-7 | **2~3 天** | 无 |
| **T2 补事实** | P0-3 语句分类器、P0-4 顶层 union、P0-5 `json_read_census` | **4~5 天** | T1 |
| **T3 判定模型** | P0-8 未决作用域化 + 三档收敛 + UI「判定范围」 | **1~2 周** | T2 |

**T1 全部是「删掉不合理的拒绝条件」，不新增能力**，风险最低，收益最直接。

---

## 5. 不做的事（避免二次跑偏）

| 不做 | 原因 |
|---|---|
| 不为了「让形状变干净」而改写用户 SQL | 会污染被审计对象，且原文坐标必须稳定 |
| 不在判定层继续加细规则 | 已有对照实验：删掉判定闸门收益为 0 |
| 不先做函数语义表全量 | 实测全当透传仅减少 7 条未决，端点证据仍 0 |
| 不把「未判」和「未使用」在 UI 上合并 | 后果相反，这是必须保留的区分 |
| 不把证据采集与结论产出的开关合成一个 | 本方案的根因就是它们被合成一个 |

---

## 6. 一句话

**这 8 项 P0 不是 8 个 bug，是 1 个架构错位：把「值等价可验证」当成了「读过没读过」的前提。**
把两个问题拆开、让观测层无条件产事实、判定层按作用域收敛——真实语料才能从「0 结论」变成「有结论 + 明确的判定范围」。
