# 亚字段血缘 P0 深挖（第四批）：能力矩阵实测 + 回归逐提交归因

- 日期：2026-11-30
- 被测版本：主分支 `9d135e4`，sqlglot 锁定 `30.31.0`（版本问题见 `08` §P0-6）
- 方式：运行时探针（服务层直接调用）+ 逐提交 checkout 复跑 3 个失败测试
- 范围：与前三批的关系——`08` 记 8 项结构 P0，`11` 记功能缺陷，`12` 记证据可信度；本文补**「到底哪些形状还能出结论」的完整实测矩阵**、**3 个红测试分别是哪个提交弄坏的**、以及**「未知会不会被说成未使用」的安全红线验证**

---

## 0. 结论（三条）

1. **全产品只有 3 种形状能出非 `UNKNOWN`**：裸 SELECT（限定列）、CTE 裸 SELECT、裸 SELECT + WHERE（限定列 = 字面量，走 P1 特例）。**没有任何一种是 ETL 形状**。
2. **3 个红测试的回归全部可以归因到具体提交**：`e87f017`(A-04)、`c3a8474`(A-02)、`9d135e4`(A-08/A-09，tip 本身)。A 系列 12 个提交里，**从第 3 个提交起测试就是红的，连续 9 个提交带病合入**。
3. **安全红线实测通过**：5 个对抗样本（WHERE 读 / 子查询读 / 动态路径 / json_tuple / CTE 读）没有一个把「分析不了」说成「没用」。未知从不被推导成未使用——这条是后续修 P0 时**必须保住**的不变式。

---

## 1. 能力边界实测矩阵（16 形状，同一投影只换形状）

基线（限定列 + 表别名）：

```sql
SELECT get_json_object(e.payload, '$.scene') AS scene FROM db.src e
```

| # | 形状 | 方言 | 未决 | `candidate_assessment` | `observed_candidate_read` | 判定 |
|---|---|---|---|---|---|---|
| 1 | 裸 SELECT（限定列） | spark | 0 | **OBSERVED** | — | ✅ 唯一通用路径 |
| 2 | CTE 裸 SELECT | spark | 0 | **OBSERVED** | — | ✅（语句仍解析为 `exp.Select`） |
| 3 | +WHERE（限定列=字面量） | spark | 0 | UNKNOWN | **OBSERVED**（P1 特例） | 🟡 仅特例 |
| 4 | +ORDER BY | spark | 1 | UNKNOWN | — | ❌ `POSITIONAL_CLAUSE` |
| 5 | +LIMIT | spark | 0 | UNKNOWN | — | ❌ |
| 6 | +GROUP BY | spark | 0 | UNKNOWN | — | ❌ |
| 7 | +DISTINCT | spark | 0 | UNKNOWN | — | ❌ |
| 8 | +窗口函数 | spark | 1 | UNKNOWN | — | ❌ |
| 9 | INSERT … SELECT | spark | 0 | UNKNOWN | — | ❌ |
| 10 | CTAS | spark | 0 | UNKNOWN | — | ❌ |
| 11 | 同 1 但 hive 方言 | hive | 0 | UNKNOWN | — | ❌ `REQUIRES_SINGLE_SPARK_STATEMENT` |
| 12 | SET + INSERT（多语句） | spark | 2 | UNKNOWN | — | ❌ `UNSUPPORTED_STATEMENT` + `CROSS_*` |
| 13 | 顶层 UNION ALL | spark | 1 | —（根映射=0） | — | ❌ `UNSUPPORTED_SCOPE` |
| 14 | INSERT 无 JSON | spark | 0 | UNKNOWN | — | ❌ 应给 `NO_JSON_USE_IN_SCOPE`，实给 `ANALYSIS_INCOMPLETE`（P0-5） |
| 15 | 无关未决 + 已读键 | spark | 2 | UNKNOWN | — | ❌ EXTRACT 事实已在 `uses` 里，仍被全局否决（P0-8） |
| 16 | 同 1 但列不带限定符 | spark | 0 | UNKNOWN | — | ❌ 端点绑不上，无 `direct_extract_read` |

### 1.1 WHERE 特例的完整附加条件（少一个即死）

实测（`subfield.py:scalar_filter_site`，`subfield_review.py:_filtered_key_evidence`）：

| 变体 | `observed_candidate_read` |
|---|---|
| 表起别名 + 列带限定符 + 字面量比较 | **OBSERVED** |
| 去掉表别名 | **无**（产生 2 条未决） |
| 列不带限定符 | **无**（无 `filtered_read_site`） |
| WHERE 里用同键 JSON 过滤（非普通列） | **无**（不认 JSON 表达式谓词） |
| 加 ORDER BY | **无** |
| 包进 INSERT | **无** |

且这条特例只写 `observed_candidate_read`（规则 `SINGLE_SOURCE_FILTER_EQ_V1`），**`candidate_assessment` 仍是 UNKNOWN**。前端两条通路要分开看。

### 1.2 对既有结论的一处精确化

`08` / `P1` 文档说「唯一可用路径 = 裸 SELECT」。精确说法是：

- 通用评审（`candidate_assessment`）：**裸 SELECT / CTE 裸 SELECT**（均要求限定列）
- P1 特例（`observed_candidate_read`）：**裸 SELECT + WHERE 字面量**（再加 5 个附加条件）

三种形状**全部不是 ETL 形状**，所以「真实语料 0 结论」的大结论不变，反而更严。

---

## 2. 回归逐提交归因（12 个提交的 bisect 实录）

### 2.1 归因结果

| 红测试 | 引入回归的提交 | 提交内容 | A 系列位置 |
|---|---|---|---|
| `test_direct_and_duplicate_key`（单保护端口 → 应 OBSERVED 实得 UNKNOWN） | **`e87f017`** | A-04 直读端点证据 | 第 3 个 |
| `test_two_output_detail_contract`（UNKNOWN 分支 `entries` 应为空实为有值） | **`c3a8474`** | A-02 双根联合评审 | 第 7 个 |
| `test_literal_spark_concat…create_view`（CONCAT 折叠在 CREATE VIEW 报 `UNSUPPORTED_JSON_PATH`） | **`9d135e4`** | A-08/A-09 函数路径 + CONCAT | **tip 本身** |

### 2.2 bisect 过程（实测）

对 `453ba3b → 9d135e4` 全部 12 个提交逐个 checkout，固定 sqlglot `30.31.0`，只跑这 3 个测试：

| 提交 | 结果 |
|---|---|
| `453ba3b` Port scoped JSON reads | 3 passed |
| `9bca504` A-05 | 3 passed |
| `99070f6` A-10 | 3 passed |
| **`e87f017` A-04** | **1 failed** ← 第一个回归 |
| `37211f8` A-01 | 1 failed |
| `d640339` A-03 | 1 failed |
| **`c3a8474` A-02** | **2 failed** ← 第二个回归 |
| `8816a40` A-03 | 2 failed |
| `95660b7` A-06 | 2 failed |
| `63eff5c` / `440d424` A-07 | 2 failed |
| **`9d135e4` A-08/A-09（tip）** | **3 failed** ← 第三个回归 |

### 2.3 流程结论（这是新的 P0 级流程问题）

> **从 A 系列第 3 个提交起，后端相关测试就是红的，之后 9 个连续提交全部带病合入，直到 tip 仍然红。**

不是「tip 一次性引入 3 个回归」，而是**回归被逐个累积、一路绿灯推送**。这说明合入流程没有跑（或没有看）受影响的测试文件。修复顺序上应先立「红测试不许合入」的门，再修 3 个回归。

---

## 3. 安全红线运行时验证（未知 ≠ 未使用）

`P1` 文档 §7 的硬安全不变式：「未使用」只能在没有「疑似读取但绑不上」时给出。本次用 5 个对抗样本验证它今天是否成立：

| 对抗样本 | `analysis_status` | JSON 级事实 | 是否假「未使用」 |
|---|---|---|---|
| JSON 仅在 WHERE 被读（投影不读） | `JSON_USE_OBSERVED` | 1 | 无 |
| JSON 在子查询被读 | `JSON_USE_OBSERVED` | 1 | 无 |
| 动态路径 `concat('$.', e.k)` | `ANALYSIS_INCOMPLETE` + `UNSUPPORTED_JSON_PATH` | 0 | 无 |
| `json_tuple` 请求 | `ANALYSIS_INCOMPLETE` | 1 | 无 |
| CTE 里读 JSON、根投影不读 | `JSON_USE_OBSERVED` | 1 | 无 |

**结论：系统当前宁可全 UNKNOWN，也不会把「分析不了」说成「没读」。** 这是所有 P0 放宽改造中唯一不许碰的底线：放宽形状门时，任何疑似读取绑不上，都必须落 UNKNOWN / 待追踪，绝不能推导出「未使用」。

---

## 4. 对修复排期的增量建议

| 优先 | 动作 | 依据 |
|---|---|---|
| **P-0** | 先立合入门：3 个红测试不绿不合入 | §2：9 个提交带病合入 |
| P-1 | 修 3 个回归（A-04 / A-02 / A-08/A-09 各一） | §2.1 |
| P-1 | 按层拆 Q1/Q2，让 INSERT / CTAS / 带子句形状能出 Q1 事实 | §1：全部 ETL 形状 0 结论 |
| 不变式 | 任何放宽不得引入假「未使用」 | §3 |

---

## 5. 一句话

**系统的「安全」靠把一切都判 UNKNOWN 买来的；真正要做的是在保住「未知不推未用」这条红线的前提下，把 Q1（读过没读过）从 Q2（值等价）里解耦出来。**
