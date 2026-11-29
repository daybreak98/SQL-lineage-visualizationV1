# 亚字段血缘解析：功能问题排查（第二批）

- 日期：2026-11-30
- 被测版本：主分支 `9d135e4`
- 范围：**功能正确性 / 健壮性 / 契约**，不含已单列的 8 项 P0 与 P-1
- 口径：代码可复现写「证据」，实测数字写「实测」，推断写「推断」

---

## 0. 一页速览

| 编号 | 问题 | 类别 | 严重度 |
|---|---|---|---|
| F-01 | 递归/过滤型 JSONPath → 未捕获 `ValueError` → 500 | 崩溃 | **P0** |
| F-02 | ≥50 层嵌套表达式 → `RecursionError` → 500 | 崩溃 | **P0** |
| F-03 | 无任何全局异常兜底 | 崩溃 | P1 |
| F-04 | 一处非单键路径 → 该 scope 全部证据作废 | 毒化 | **P0** |
| F-05 | `explode` / `posexplode` / `inline` → 全局否决 | 毒化 | P1 |
| F-06 | `DISTRIBUTE BY` / `SORT BY` → 全局否决 | 毒化 | P1 |
| F-07 | Hive 多 INSERT（`MultitableInserts`）→ 0 根 | 形状缺失 | **P0** |
| F-08 | 派生表 `select *` → 键连 uses 都不产生 | 形状缺失 | **P0**（已知 A-01 残留） |
| F-09 | `''` / `'$'` 被记为「键读取」，与整值读取同形 | 假值 | P1 |
| F-10 | `'k'` / `'.k'` 被静默改写成 `'$.k'` | 假值 | P1 |
| F-11 | `get_json_object` 三参忽略多余参数 | 假值 | P2 |
| F-12 | `db.get_json_object(...)` 限定名 → 键丢失 | 假负 | P2 |
| F-13 | `json_tuple(x,'')` 空键被接受 | 假值 | P2 |
| F-14 | 重复 `protected_outputs` 静默去重 | 静默 | P2 |
| F-15 | 响应体积放大 ~37×，无上限 | 规模 | P1 |
| F-16 | 部分解析失败 → 所有判定作废（事实已抽出） | 契约 | P1 |
| F-17 | compose 需调用方自带完整图，无法用于建图 | 契约 | P1 |
| F-18 | 表名/列名不归一化，跨作业聚合会失配 | 契约 | P1 |
| F-19 | 双步证据只覆盖「多级取键」一种形状 | 契约 | P2 |

---

## F-01 递归/过滤型 JSONPath → 500

**证据**：`path_tokens` 识别不了 `JSONPathRecursive` / `JSONPathSelector`，随后 `evidence()` 调用 `node.sql()` 抛异常：

```
ValueError: Unsupported expression type JSONPathRecursive
ValueError: Unsupported expression type JSONPathSelector
```

**实测**

| 输入 | HTTP |
|---|---|
| `get_json_object(t.p,'$..k')` | **500 Internal Server Error** |
| `get_json_object(t.p,'$.a[?(@.b)]')` | **500 Internal Server Error** |
| `get_json_object(t.p,'$[*]')` | 200（`UNSUPPORTED_JSON_PATH`） |
| `get_json_object(t.p,'$.a.*')` | 200（`UNSUPPORTED_JSON_PATH`） |

即同类「非简单路径」中，只有这两种直接崩。

**影响**：一次输入即可让请求 500；前端只显示通用错误，用户无从知道是路径写法问题。

**修法**：`evidence()` 的 `node.sql()` 加 try/except（或改用不生成 SQL 的表达式描述），并把 `JSONPathRecursive` / `JSONPathSelector` 纳入 `UNSUPPORTED_JSON_PATH`。

---

## F-02 深嵌套表达式 → `RecursionError` → 500

**实测**

| 括号层数 | HTTP |
|---|---|
| 10 / 20 / 30 / 40 | 200（2~26 ms） |
| **50 / 60 / 100** | **500** |

**证据**：`RecursionError: maximum recursion depth exceeded`，栈顶在 `sqlglot/parser.py:6370 self._parse_bitwise()`。

**性质**：这是**解析器自身的递归**，不是我们的代码。但对外暴露为 500。

**修法**：在 `analyze_subfields` 入口包一层 `try: ... except RecursionError:` → 返回 `{"code": "PARSE_TOO_DEEP"}` 诊断，不要 500。

---

## F-03 无全局异常兜底

**证据**：`exception_handler` 在 `app/main.py` 与 `app/api/*.py` 出现次数 = **0**。

即 F-01、F-02 这类未捕获异常全部直出 500。FastAPI 默认只回 `{"detail":"Internal Server Error"}`（不会泄漏栈），但调用方拿不到任何可操作信息。

**修法**：加一个兜底 handler，把未预期异常转成结构化诊断（`INTERNAL_ANALYSIS_ERROR` + 请求 id），并记录日志。

---

## F-04 一处非单键路径 → 该 scope 全部证据作废（最隐蔽的一条）

**证据**：`mark_direct_extracts`（`subfield.py:1826-1881`）的 `for slot, (item, row) in enumerate(...)` 循环体内有 **5 处 `return`**（`:1842 / :1845 / :1855 / :1863 / :1873`），而不是 `continue`。任一投影项不满足「单个 key token」条件，整个 scope 的 witness 全部作废：

```python
or not tokens or any(kind != "key" for kind, _ in tokens)
or (filter_site is None and len(tokens) != 1)
```

**实测（对照实验，只改路径写法）**

| 投影 | `demands` | 判定 |
|---|---|---|
| `$.k1` + `$.k2` | 1 | **OBSERVED** ✅ |
| `$.k1` + `$[0].k2` | **0** | **UNKNOWN** ❌ |
| `$.k1` + `$.a.b`（嵌套） | **0** | **UNKNOWN** ❌ |
| `$.k1` + `$`（整值） | **0** | **UNKNOWN** ❌ |

**影响面（真实语料实测）**：`$[` 出现 **2 次**（`$[0].value`），嵌套路径是 JSON 的常规写法。**一处不影响提问键的路径，能让整张表的判定归零。**

**修法**：循环内 `return` 改 `continue`（跳过该投影项），让合格项继续产出 witness。

---

## F-05 `explode` / `posexplode` / `inline` → 全局否决

**实测**

| 形状 | 根 | 键读取 | 未决 |
|---|---|---|---|
| `LATERAL VIEW explode(t.arr)` | 2 | ✅ `('p','$.k')` | `UNKNOWN_EXPLODE_INPUT_SEMANTICS` |
| `LATERAL VIEW explode(t.m)`（map） | 3 | ✅ | `UNBOUND_COLUMN` + 同上 |
| `LATERAL VIEW posexplode` | 3 | ✅ | `UNSUPPORTED_GENERATOR` + … |
| `LATERAL VIEW inline` | 2 | ✅ | `UNSUPPORTED_GENERATOR` + … |

**关键**：**键读取本身是对的**，甚至输出列也有。但一条未决就让判定作废（P0-8 的直接后果）。真实语料 `lateral view` 出现 4 次。

**修法**：把「行扩展函数存在」从「未决」改为「事实标注」（`row_expanding: true`），只在需要值等价时才作为限制。

---

## F-06 `DISTRIBUTE BY` / `SORT BY` → 全局否决

**实测**

```
INSERT ... SELECT get_json_object(t.p,'$.k') ... DISTRIBUTE BY k  → 未决 UNSUPPORTED_RELATIONAL_CLAUSE
INSERT ... SELECT get_json_object(t.p,'$.k') ... SORT BY k       → 未决 UNSUPPORTED_RELATIONAL_CLAUSE
```

**性质**：这两个是**纯数据布局提示**（决定文件内排序/分发），不改变「读了哪些列」。真实语料出现 `distribute by` 3 次、`sort by` 6 次。

**修法**：`Rearrange` / `Distribute` 类子句应视为中性，不产生未决（与 `explode` 同理，只影响行集/布局，不影响 Q1）。

---

## F-07 Hive 多 INSERT → 0 根

**实测**

```sql
FROM lab.t t
INSERT OVERWRITE TABLE db.a SELECT get_json_object(t.p,'$.k') AS k
INSERT OVERWRITE TABLE db.b SELECT t.q AS q
```

| 入口 | 结果 |
|---|---|
| 亚字段 | 根 **0**，未决 `UNSUPPORTED_STATEMENT` |
| 主血缘（`build_hive_multi_insert_projection`） | ✅ 返回 **2 个 target** |

**证据**：sqlglot 把这种写法解析为 `MultitableInserts`（`args=['expressions','source']`），`run()` 里 `if not isinstance(query, exp.Query)` → `UNSUPPORTED_STATEMENT`。

这是**主入口已有服务、亚字段完全没接**的典型：`hive_multi_insert_service.py`（217 行）已在仓库里。

**修法**：复用 `build_hive_multi_insert_projection`，把 `MultitableInserts` 拆成 N 个虚拟 statement 后逐个分析（`port` 第一维 `statement` 已能区分目标）。

---

## F-08 派生表 `select *` → 键连 `uses` 都不产生

（A-01 的残留，此处只补一条更精确的定位）

```
INSERT ... SELECT get_json_object(x.p,'$.k') FROM (SELECT * FROM lab.t) x
→ 根=1、有 inputs=0、键读取=0、未决 = UNBOUND_COLUMN + UNKNOWN_JSON_INPUT + UNSUPPORTED_EXPRESSION
```

星号未展开 → 外层列绑不上 → **取键调用整体降级为 `UNKNOWN_JSON_INPUT`，不是「降级为未绑定读取」，而是直接消失**。这比「少一条证据」严重：它连「这里有过取键」都不记录。

**修法**：即使列绑不上，也应保留「此处有一次取键调用，路径为 `$.k`，源列未确定」的事实（`READ_UNBOUND`），供判定层判「未知」而非「没读」。这是 P-1 那条安全不变式的实现前提。

---

## F-09 `''` / `'$'` 被记为「键读取」，与整值读取同形

**实测**

| 路径写法 | `uses` | `path_tokens` |
|---|---|---|
| `get_json_object(t.p,'')` | `kind=EXTRACT, path='$'` | `[]` |
| `get_json_object(t.p,'$')` | `kind=EXTRACT, path='$'` | `[]` |
| 整列透传（对照） | `kind=WHOLE_RAW, path='$'` | `[]` |

三者 `path` 与 `path_tokens` 完全相同，仅靠 `kind` 区分。而 `EXTRACT` 语义是「读了一个亚字段」——`'$'` 实际是**读整个值**，不是亚字段。

**影响**：任何按 `path` 聚合的消费者会把「整值读取」当成「键 `""` 或 `$` 被读」；判定层则因 `tokens=[]` 直接 `UNSUPPORTED_PATH` 作废全表（F-04 的另一条触发路径）。

**修法**：整值读取应产 `kind=WHOLE_VALUE`（或直接复用 `WHOLE_RAW`），不要伪装成 `EXTRACT`。

---

## F-10 `'k'` / `'.k'` 被静默改写成 `'$.k'`

**实测**

| 输入路径 | 记录的 `path` |
|---|---|
| `'$.k'` | `$.k` |
| `'.k'` | **`$.k`** |
| `'k'` | **`$.k`** |

**性质**：sqlglot 的 JSONPath 归一化。但 Hive 的 `get_json_object` 要求路径以 `$` 开头，`'k'` 在生产中取不到值。**把 `'k'` 记为 `$.k` 相当于凭空认定了一次读取**。

**修法**：只接受原文以 `$` 开头的字面量；其余记为 `UNSUPPORTED_JSON_PATH` 或 `NONSTANDARD_PATH_REWRITTEN`（带原文），不要静默等价。

---

## F-11 ~ F-14 其余小项

| 编号 | 现象 | 实测 |
|---|---|---|
| F-11 | `get_json_object(t.p,'$.k','x')` 三参 | 仍记 `$.k` 读取，未报 arity |
| F-12 | `db.get_json_object(t.p,'$.k')` 带 schema 限定 | 不再认作内置 → 键丢失，`UNKNOWN_FUNCTION` |
| F-13 | `json_tuple(t.p,'')` 空键 | 接受，记为 `$[""]` |
| F-14 | 重复 `protected_outputs` / 重复候选键 | 静默去重（2 个 port → 1 个），无提示 |

---

## F-15 响应体积与规模

**实测（同一探针）**

| SQL 规模 | 耗时 | 根映射 | 响应体积 |
|---|---|---|---|
| 100 透传 + 100 取键（5.3 KB） | 35 ms | 200 | 281 KB |
| 500 + 200（15.9 KB） | 103 ms | 700 | 736 KB |
| 1000 + 200（23.9 KB） | 195 ms | 1200 | 1011 KB |
| 2000 + 200（41.9 KB） | 444 ms | 2200 | **1566 KB** |

**观察**：体积放大约 **37×**（41.9 KB → 1566 KB）。`MAX_SQL_CHARS = 64 KiB`，理论上单次响应可达 **~2.4 MB**。**没有响应大小上限**（`local_delivery.py` 里只有请求侧限制）。

**影响**：前端一次性渲染 2200 行 × 多字段；工作台会明显卡顿。

**修法**：加响应侧上限（超限只回摘要 + 分页/游标），或对 `mappings` 做字段裁剪。

---

## F-16 部分解析失败 → 所有判定作废

**实测**

| 输入 | parsed | partial | 根 | 键读取 |
|---|---|---|---|---|
| 完好 body | True | False | 1 | 1 |
| 前面一句坏 + body | **False** | **True** | 1 | **1（事实保留了）** |
| 后面一句坏 + body | False | True | 1 | 1 |

即：**切片恢复机制有效**（坏语句被隔离，好语句的事实照样抽出），但 `coverage.partial=True` 会让 `_candidate_assessment` 直接 `ANALYSIS_INCOMPLETE`。

**修法**：`partial` 应只影响「失败语句涉及的 scope」，不应否决其它语句的判定。

---

## F-17 compose 无法用于建图

**实测**：构造一条最小合法 compose 请求 → **422 `INVALID_COMPOSITION_CONTRACT: Consumer source does not exist in these snapshots`**。

**证据**：控制器要求 `consumer_source` 必须命中快照里已存在的 `relations`/`row_relations`：

```python
sources = [edge["source"] for snapshot in snapshots
           for edge in snapshot["relations"] + snapshot["row_relations"] if "source" in edge]
if any(link["consumer_source"] not in sources for link in links):
    raise HTTPException(422, ...)
```

即：调用方**必须已经知道快照内部关系结构**才能构造 link，同时还要自带 `sql_sha256`、`binding_status` 断言、`evidence`、`partition`。

**结论**：compose 是「**结果校验/序列化格式**」，不是「自动建图」。要支持多跳，必须另做发现侧（从 `mappings[].inputs` 自动抽边），不能指望 compose。

---

## F-18 表名/列名不归一化

**实测**

| 输入 | `inputs` |
|---|---|
| `FROM db.tbl t` | `('db.tbl', 'payload', '$.k')` |
| `FROM DB.TBL t` | `('DB.TBL', 'payload', '$.k')` |
| `... t.PAYLOAD ...` | `('db.tbl', 'PAYLOAD', '$.k')` |

**影响**：跨作业聚合时，`DB.TBL` 与 `db.tbl`、`PAYLOAD` 与 `payload` 会生成两条不同的边 → 图的连通性断裂或重复节点。

**修法**：`inputs[].source` / `column` 增加 `normalized` 字段（或统一小写），原文拼写另存。判定层的候选键比对已有大小写处理（`SOURCE_NAME_CASE_MISMATCH_UNVERIFIED`），但图侧没有。

---

## F-19 双步证据只覆盖一种形状

**实测**：普通单 scope 取键 + `include_two_step_evidence=True` → **无 `static_extraction_evidence`**；只有「多级取键」（`$.a::json.b` 复合路径 + 2~8 个 scope）才产出。

**证据**：`static_extraction_evidence` 的门：

```python
if (not parsed or partial or len(sql) > 16384 or len(mappings) > 64
        or any(code != 'UNSUPPORTED_JSON_PATH' for code in unknowns)):
    return None
ids = {(m['statement'], m['scope']) for m in facts['mappings']}
if not 2 <= len(ids) <= 8: return None
```

再加 `_eligible` 要求 tokens 里恰好一个 `{'kind':'parse','value':'json'}`。

**性质**：不是 bug，但字段名容易被读成「通用双步证据」。**应改名或在文档里明确适用范围。**

---

## 汇总：修复顺序建议

| 序 | 项 | 工作量 | 理由 |
|---|---|---|---|
| 1 | F-04 `return` → `continue` | 5 行 | 一处路径不再作废全表，收益最大 |
| 2 | F-01 / F-02 / F-03 崩溃兜底 | 小 | 500 是最差的失败方式 |
| 3 | F-08 保留「未绑定取键」事实 | 中 | P-1 安全不变式的实现前提 |
| 4 | F-06 / F-05 布局提示与行扩展中性化 | 小 | 真实语料高频 |
| 5 | F-07 Hive 多 INSERT | 中 | 主入口已有服务可直接复用 |
| 6 | F-09 / F-10 路径语义收紧 | 小 | 消除假阳性 |
| 7 | F-18 归一化 | 中 | 决定多跳图能否连通 |
| 8 | F-15 响应上限 | 小 | 前端可用性 |
| 9 | F-17 compose 改定位（或补发现侧） | 大 | 决定多跳能力 |

---

## 复现

| 项 | 值 |
|---|---|
| 引擎 | `/tmp/wt1129`（`9d135e4`） |
| 环境 | `/tmp/venv1126`（sqlglot 30.31.0） |
| 探针 | `/tmp/f1_precision.py`、`/tmp/f3_crash.py`、`/tmp/f4_poison.py`、`/tmp/f5_ctrl.py`、`/tmp/f6_misc.py`、`/tmp/f7_shapes.py`、`/tmp/f8_override.py`、`/tmp/f9_silent.py`、`/tmp/f11_explode.py`、`/tmp/g1_fuzz.py`、`/tmp/g2_partial.py`、`/tmp/g3_crash2.py`、`/tmp/g4_compose.py`、`/tmp/g5_cache.py` |
