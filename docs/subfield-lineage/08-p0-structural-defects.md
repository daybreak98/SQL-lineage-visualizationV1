# 亚字段血缘解析：P0 级结构与功能问题排查

- 排查日期：2026-11-30
- 被测版本：主分支 `9d135e4`
- 方式：直读源码 + 真实接口探针（TestClient）+ 15 份真实语料交叉验证
- 口径：代码可复现写「证据」，实测数字写「实测」，推断写「推断」
- ⚠️ 含真实表名，不并入对外报告

---

## 0. 结论

> **P-1（最高优先）**：这 8 项的共同根因是「把值等价可验证（Q2）当成读过没读过（Q1）的前提」。
> 单独成文见 **[P1-read-vs-value-precondition.md](./P1-read-vs-value-precondition.md)**。


**发现 8 项 P0。它们的共同点是：不是某个键判错了，而是「整类 SQL 拿不到任何结论」。**

最要紧的一条：

> **可评审 SQL 的当前定义 = 单条裸 `SELECT` + 无 WHERE/ORDER/LIMIT/GROUP/DISTINCT/窗口 + spark 方言 + 零未决 + 全投影都是取键（或全带消费点）。**
> 15 份真实语料里，满足这一条的：**0 份**。

| 编号 | 问题 | 影响面 | 实测 |
|---|---|---|---|
| P0-1 | 判定入口是「合成形状」门 | 全部 INSERT/CTAS/带子句 SQL | 15/15 文件 0 判定 |
| P0-2 | hive 方言完全不可评审 | 真实语料 100% 是 hive | 直接 `REQUIRES_SINGLE_SPARK_STATEMENT` |
| P0-3 | 会话/辅助语句仍然全阻断 | 每文件 13~31 条未决 | `set`+INSERT 照样 2 条未决 |
| P0-4 | 顶层 UNION 不支持 | `union all` 极常见 | 4 种形态全部 根=0 |
| P0-5 | 「未读任何键」这条结论不可达 | 最重要的一条安全结论 | 15/15 文件 0 命中 |
| P0-6 | sqlglot 版本静默降级 | 全新安装即失效 | 30.35 下唯一可用路径也归零 |
| P0-7 | 作用域直读补丁对 INSERT 恒不触发 | 唯一能救真实 INSERT 的路径 | 早退在 `tree is not root` |
| P0-8 | 未决是全局一票否决，且与提问键无关 | 208 条未决 vs 1 个问题 | 4/4 候选键全 UNKNOWN |

---

## P0-1 判定入口是「合成形状」门（最根本）

**证据（两处形状门槛叠加）**

```python
# subfield.py:2230  只有「单条裸 SELECT」才进入投影校验
self.query(query, target, check_projection=(
    parsed and len(statements) == 1 and type(statement) is exp.Select
))
```

```python
# subfield.py:2481  投影校验内只赋这些字段
if check_projection:
    if self.dialect == "spark":
        self.locally_reviewable_projection_only = self.projection_only(query, scopes)
        ...
        self.mark_direct_extracts(...)        # 唯一的「基表直读端点」生产者
        self.mark_mixed_direct_extracts(...)
    if not self.unknowns:
        self.no_json_projection = self.projection_only(query, scopes, allow_json=False)
```

`projection_only(..., filter_clause=False)` 还会拒绝任何子句。

**实测（同一条投影，只加不同子句）**

| 变体 | `locally_reviewable_projection_only` | 候选判定 |
|---|---|---|
| 裸 SELECT | **True** | **OBSERVED** ✅ |
| 裸 SELECT + WHERE | False | UNKNOWN / `PROTECTED_PATH_UNVERIFIED` |
| 裸 SELECT + ORDER BY | False | UNKNOWN |
| 裸 SELECT + LIMIT | False | UNKNOWN |
| 裸 SELECT + GROUP BY | False | UNKNOWN |
| 裸 SELECT + DISTINCT | False | UNKNOWN |
| 裸 SELECT + 窗口函数 | False | UNKNOWN |
| **INSERT … SELECT** | **False** | UNKNOWN |
| **CTAS** | **False** | UNKNOWN |
| SET + INSERT | False | UNKNOWN |

即：**唯一能出结论的形状是「无任何子句的裸 SELECT」，而生产 ETL 100% 是 INSERT/CTAS 且必然带 WHERE。**

**终局实测**：15 份真实语料 × 2 方言 = **30 次分析，`locally_reviewable_projection_only=True` 的次数 = 0**；用户提供的那份 ETL 同为 `False`。

---

## P0-2 hive 方言完全不可评审

```python
# subfield_review.py:216
if coverage.get("dialect") != "spark" or {key[0] for key in mappings} != {1}:
    return unknown("REQUIRES_SINGLE_SPARK_STATEMENT")
```

同时 `check_projection` 内部也只有 `if self.dialect == "spark":` 分支。

**实测**

| 方言 | 同一 SQL 的候选判定 |
|---|---|
| spark | `OBSERVED / LOCAL_OBSERVATION_ONLY` |
| hive | `UNKNOWN / REQUIRES_SINGLE_SPARK_STATEMENT` |

真实语料 15 份**全部是 hive**。即 A-02/A-04 这批修复在真实语料上**结构性不可用**。

---

## P0-3 会话/辅助语句仍然全阻断

**证据一：中性语句识别只认一个前缀**

```python
# subfield_parser.py:30
_SHUFFLE_PREFIX = re.compile(
    r"\A[ \t\r\n]*(?i:SET)[ \t]+spark\.sql\.shuffle\.partitions[ \t]*=[ \t]*[1-9][0-9]{0,8}[ \t]*;"
    r"(?=[ \t\r\n]*(?i:SELECT|INSERT)\b)", re.ASCII)
# subfield_parser.py:37  还要求：dialect == spark、恰好 2 条语句、第一条是 exp.Set
```

**证据二：多语句无条件加跨语句未决**

```python
# subfield.py:2244
if sum(tokens is None and index != neutral for index, _, tokens in statements) > 1:
    self.unknowns.append({"code": "CROSS_STATEMENT_BINDING_UNVERIFIED", ...})
```

普通解析路径下 `tokens` 恒为 `None`，因此**任何非「shuffle 前缀 + 2 条语句」的多语句脚本都被无条件否决**。

**实测（同一 body，只换前缀）**

| 前缀 | spark 未决 | hive 未决 |
|---|---|---|
| 无（仅 body） | 0 ✅ | 0 ✅ |
| `set spark.sql.shuffle.partitions=N;` | **0** ✅（唯一例外） | 1 ❌ |
| 1 条任意 `set` | `CROSS_STATEMENT` + `UNSUPPORTED_STATEMENT` ❌ | 同 ❌ |
| 2 条 `set` | 同 ❌ | 同 ❌ |
| 1 条 `create temporary function` | 同 ❌ | 同 ❌ |
| 1 条 `add jar` | 同 ❌ | 同 ❌ |

**实测影响**：5 份 `__np` 文件全部以 `create temporary function` 开头，因此即便 14 个键读取被正确提取，判定仍是 `UNKNOWN / ANALYSIS_INCOMPLETE`。

---

## P0-4 顶层 UNION 完全不支持

```python
# subfield.py:2458
merged = self.positional_union_inputs(scope, outputs) if not root else None
if merged is not None: ...
self.unknown("UNSUPPORTED_SCOPE", source)     # 根 scope 是 Union 时必然走到这里
```

且即便非根成功，也会无条件追加：

```python
# subfield.py:2065
self.unknown("UNION_ALL_TYPE_COERCION_UNVERIFIED", node)
```

**实测（4 种 union 形态 × 2 方言）**

| 形态 | 根映射数 | 未决 |
|---|---|---|
| 裸 `SELECT … UNION ALL SELECT …` | **0** | `UNSUPPORTED_SCOPE` |
| `INSERT … SELECT … UNION ALL SELECT …` | **0** | 同 |
| `INSERT … UNION`（去重） | **0** | 同 |
| CTE + INSERT + UNION ALL | **0** | 同 |

键读取使用点仍在（EXTRACT=2），但**输出列映射与使用点归属全部丢失**。

---

## P0-5 「未读任何键」这条结论不可达

`no_json_projection` 只在 `check_projection`（P0-1 的合成形状）内计算。

**实测**

| 输入 | `analysis_status` |
|---|---|
| 裸 SELECT，无 JSON | `NO_JSON_USE_IN_SCOPE` ✅ |
| **INSERT，无 JSON** | **`ANALYSIS_INCOMPLETE`** ❌ |
| SET + SELECT，无 JSON | `ANALYSIS_INCOMPLETE` ❌ |

15 份真实语料命中 `NO_JSON_USE_IN_SCOPE` 的：**0 份**。

**为什么这是 P0**：剪枝场景里「这张表根本没读任何键」是最有价值、也最需要证据的一条结论；现在是唯一一条**永远无法给出**的结论。

---

## P0-6 sqlglot 版本静默降级（可复现性）

```text
requirements.txt:  sqlglot>=30.0.0          ← 未锁定
subfield_parser.py:80/108:  if sqlglot.__version__ != "30.31.0": return sqlglot.parse_one(...)   ← 裸 parse
```

**实测（同代码，仅换 sqlglot 版本）**

| 指标 | 30.31.0 | 30.35.0（`>=30.0.0` 允许） |
|---|---|---|
| `uses[].json_path_position` | 有 | **None** |
| `observed_json_input_endpoint` 数量 | 1 | **0** |
| 裸 spark SELECT 的候选判定 | **OBSERVED** | **UNKNOWN** |
| 三种端点证据（基表+取键） | `direct_extract_read` 有 | **无** |
| 后端测试 | 3 failed | **19 failed** |

即：**今天照 `requirements.txt` 全新安装，系统唯一能出结论的路径也会归零，且没有任何报错或诊断。**

---

## P0-7 「作用域直读」补丁对 INSERT 恒不触发

这是 A-02/A-04 里唯一能在 INSERT 上翻出 `OBSERVED` 的路径。

```python
# etl_write_scope.py:465  SelectedRootReads._observe
if event["tree"] is not root or type(root) is not exp.Select:
    return
```

`on_query` 传的是 `tree=statement(Insert)`、`query=Select`，二者**必然不相等** → 对 INSERT 每一条语句都早退。

**实测**

| 输入 | 候选判定 |
|---|---|
| INSERT + 裸 `get_json_object` 投影 + 正确 slot | **UNKNOWN / `PROTECTED_PATH_UNVERIFIED`** |
| 同上但 prefix `SUBFIELD_ETL_WRITE_SCOPE=1` | **仍 UNKNOWN** |
| 裸 SELECT + 同 slot | OBSERVED ✅ |

叠加两个默认限制：`scope_enabled` 仅 spark（`subfield_controller.py:111`）、`etl_write_scope_explicitly_enabled` 需要显式 env（`main.py:20`）。

---

## P0-8 未决是全局一票否决，且与提问键无关

```python
# subfield_review.py:212
if result["unknowns"] or coverage.get("parsed") is not True or coverage.get("partial"):
    return unknown("ANALYSIS_INCOMPLETE")      # 候选键一个都不看
```

**实测（一份 229 行真实 ETL）**

```
未决 = 208
  UNBOUND_COLUMN          110   ← 派生表 select * 导致
  UNKNOWN_FUNCTION         70   ← UDF
  UNSUPPORTED_EXPRESSION   23
  UNKNOWN_JSON_INPUT        4
  UNSUPPORTED_RELATIONAL    1

4 条候选键 → 全部 UNKNOWN / ANALYSIS_INCOMPLETE
```

其中 110 + 70 = 180 条与「问题里的那个键」毫无关系。

同样的全局否决还出现在：`mark_direct_extracts`（`or self.unknowns`）、`_closed_direct_demands`、`_mixed_direct_demands`、`build_review.path_demand_status`、`analysis_status` 的 `any(mapping.kind == UNKNOWN)` / `has_unverified_root_projection`。

---

## 其余非 P0（一并记录）

| 编号 | 问题 | 级别 |
|---|---|---|
| S-1 | `json_tuple` 提取正确（mapping=EXTRACT + inputs 齐全），但 `uses` 是 `TUPLE_REQUEST`，判定侧只认 `EXTRACT` → 永不生效 | P1 |
| S-2 | 展开星号后各列共用 `*` 的原文坐标，无法定位到列 | P2 |
| S-3 | 控制器在算完 `analysis_status` 后才往 `unknowns` 追加 `TEMPLATE_RENDER_REQUIRED` → 状态与未决可能自相矛盾 | P2 |
| S-4 | `include_two_step_evidence` 要求 `source_schemas is None`，schema 声明与双步证据互斥 | P1 |
| S-5 | compose 模式（唯一多跳能力）要求调用方自带 sha256、links、`binding_status` 断言 → 实际是「结果序列化格式」，不是「自动建图」，前端未接入 | P1 |
| S-6 | CTAS 不产 `etl_write_scope`；hive 无 `etl_write_scope`（`scope_enabled` 仅 spark） | P1 |
| S-7 | 单请求 64 KiB 上限，样本 47 KB 已用 72% | P2 |

---

## 为什么这些是「结构性」而非「调参」

把它们串起来看：

```
想拿到结论 →
  必须 spark                    (P0-2)
  必须单条语句                   (P0-1, P0-3)
  必须是裸 SELECT 而非 INSERT     (P0-1)
  必须没有任何 WHERE/ORDER/...   (P0-1)
  必须零未决                    (P0-8)
  且投影必须「全取键」或「全带消费点」
```

五项相乘，剩下可评审的空间几乎为空。**这不是某一项判错，而是评审能力的定义域被收窄到了合成样例。**

而实际最需要的三种结论——「这个键被字面量读过」「这个键被动态用了」「这张表没读任何键」——分别落在：
- 第一种：只有裸 spark SELECT 能给（P0-1/2）
- 第二种：只有 `unknowns` 能给，但一出现就全局否决（P0-8）
- 第三种：完全不可达（P0-5）

---

## 建议的最小修复顺序（按「解锁结论数 / 成本」）

| 序 | 修 | 解锁 | 成本 |
|---|---|---|---|
| 1 | `check_projection` 放开到 `Insert`/`Create`，并把 `filter_clause=True` 作为默认 | 所有真实 ETL 进入投影校验 | 小 |
| 2 | hive 纳入评审（去掉 spark 硬门） | 真实语料 100% | 小 |
| 3 | 会话语句白名单扩到 `set` / `add jar` / `create temporary function` / `macro`，跨语句未决改为「仅在真有跨语句引用时」 | 每文件 13~31 条未决清零 | 中 |
| 4 | 顶层 UNION 走 `positional_union_inputs`（去掉 `if not root`） | 所有 union ETL | 中小 |
| 5 | `no_json_projection` 从 `check_projection` 里解耦 | 「没读任何键」结论 | 小 |
| 6 | `requirements.txt` 锁 `sqlglot==30.31.0` | 可复现性 | 1 行 |
| 7 | `SelectedRootReads._observe` 用 `event["query"]` 判定，而非 `tree is root` | INSERT 上的 `OBSERVED` | 小 |
| 8 | 未决改为按 carrier / scope 收敛（配套 UI 显示判定范围） | 结论可用性总闸门 | 大 |

前 7 项合计约 1 周，且互不冲突；第 8 项是独立的判定模型改造。

---

## 复现

| 项 | 值 |
|---|---|
| 引擎 | `/tmp/wt1129`（`9d135e4`） |
| 环境 | `/tmp/venv1126`（sqlglot 30.31.0）、`/tmp/venv_sgnew`（sqlglot 30.35.0） |
| DB | `SQL_LINEAGE_DB=/tmp/wt1129/data/metadata.db` |
| 探针 | `/tmp/t_projgate.py`、`/tmp/t_multi.py`、`/tmp/t_union.py`、`/tmp/t_nojson.py`、`/tmp/t_version.py`、`/tmp/t_scoped.py`、`/tmp/t_np.py`、`/tmp/t_veto2.py`、`/tmp/t_selfconsistent.py` |
