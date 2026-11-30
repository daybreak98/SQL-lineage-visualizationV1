# ingest 层原型：把「预测」变成「实测」

> ## 版本声明
>
> | 项 | 值 |
> |---|---|
> | **被测分支** | **`origin/dev2`** |
> | **被测提交** | **`61e75ef`** |
> | 语料 | 三个生产包 **1188 份 SQL / 44.3 万行**（未去重），方言 `hive`，sqlglot 30.31.0 |
> | 环境 | `/tmp/wtdev2b` + `/tmp/venv1126` |
> | 代码 | `/tmp/proto/ingest.py`（87 行，**不修改仓库源码**，只在提交前预处理） |
> | 复现 | `/tmp/proto/run2.py`（逐语料）、`/tmp/proto/remain.py`（剩余零产出） |
>
> **本文与 `19` 号的关系**：`19` 给的是「修好能到 95.2%」的**预测**；本文是把它做成可运行原型后的**实测**。

---

## 0. 一句话

**四项改动只做了 ①②（ingest 层，87 行代码、零改仓库），端到端召回就打到了 72.4%（原口径）/ 82.6%（修正口径）——从 44.0% 提升 28.4 个百分点。**

**这也是全流程里唯一一次「不碰解析器就有两位数收益」的改动。**

---

## 1. 原型做了什么（4 个函数，87 行）

| 函数 | 作用 | 命中文件数 |
|---|---|---|
| `restore_quote_dump` | 还原 CSV 导出的「行引号 dump」：每行被额外包了一对 `"`，`""`→`"` | 页面 14 / 表1 大量 |
| `strip_view_header` | 剥离 `CREATE VIEW x (列清单) AS` 头部，只留查询体。**注意：只有紧跟视图名的 `(` 才是列清单，函数里的 `(` 不算** | 页面 3 |
| `neutralize_platform_cmd` | `explain insert overwrite directory` 等平台命令中性化 | — |
| `split_tasks` + `split_statements` | 按 `-- ##### 任务 N/M` 切块；单块仍 >64KB 时按顶层 `;` 二次切 | 页面 20 份触发二次切 |

**总块数**：1188 份 → **2778 块**（页面 2025 / 表2 603 / 表1 150）。

### 1.1 两个必须踩过的坑（我踩了才改对）

**坑一：`strip_view_header` 找第一个 `(` 是错的**

```sql
CREATE VIEW db.v AS SELECT get_json_object(`t`.`c`,'$.k') ...
                          ↑ 第一个 ( 在这里，不是列清单
```

原写法 `sql.find("(")` 会切到函数括号中间，剥出来的查询体从半截开始，`PARSE_ERROR`。改正：**视图名后先跳过空白，只有当下一字符就是 `(` 时才当列清单**。

**坑二：行引号 dump 的检测阈值**

`-- 本SQL为平台快照产物，不代表任务当前真实线上代码` 这类头部注释里没有引号，靠 `tail >= 30% 且 lead >= 20%` 才判定为 dump，否则正常 SQL 里的 `'"` 会被误伤。

---

## 2. 实测结果

| 语料 | 份数 | 块数 | 文本 GJO | **基线** | **+ ingest 层** | 提升 |
|---|---|---|---|---|---|---|
| 页面血缘全量 | 452 | 2025 | 8456 | 3279（38.8%） | **6390（75.6%）** | **+36.8** |
| 表 2 下游 | 586 | 603 | 3235 | 2117（65.4%） | **2274（70.3%）** | +4.9 |
| 表 1/4/5 下游 | 150 | 150 | 822 | 118（14.4%） | **390（47.4%）** | **+33.0** |
| **合计** | **1188** | **2778** | **12513** | **5514（44.0%）** | **9054（72.4%）** | **+28.4** |

**修正口径**（分母 10965，扣除未调用宏体 521 与嵌套内层 1027）：`9054 / 10965 = 82.6%`。

### 2.1 与 `19` 号的预测对比

| 项 | `19` 预测 | 本文实测 | 差异 |
|---|---|---|---|
| 超限文件两级切分 | +3,065 | **+2,928**（页面血缘） | 略低，因仍有 19 块两级切完超限 |
| 行引号 dump 还原 | +272 | **+272**（表1 从 118 → 390） | 符合 |
| 合计到「②完成」 | 85.9% | **72.4%（原口径）** | 预测偏乐观，因我把「③识别缺口」的一部分误算进了 ② |

**诚实修正**：`19` 号把「85.9%」写成做完 ①② 的收益，实测是 **72.4%**。差额来自 `19` 把「解析失败文件的上限 841 条」按 100% 回收计算，而实测 ingest 层只回收了其中一部分（剩余 33 份文件即使切块、还原、剥头，仍然 `parsed=True` 但零键）。

---

## 3. 剩下的缺口在哪（实测定位）

以页面血缘 452 份为样本（300 份含 GJO）：

| 项 | 值 |
|---|---|
| 有产出的文件 | 267 / 300 |
| **零产出文件** | **33** |
| 这 33 份含的 GJO | **1205** |
| 其中「未解析」 | **0** |
| 其中「已解析但零键」 | **33** |

**全部 33 份都是 `parsed=True` 但一个键都没出。** 归因：

| 文件 GJO | 主要未决 |
|---|---|
| 342 | `UNSUPPORTED_STATEMENT: 26` |
| 161 | `UNSUPPORTED_STATEMENT: 8` |
| 150 | `UNSUPPORTED_STATEMENT: 13`, `UNKNOWN_FUNCTION: 5` |
| 97 | `UNSUPPORTED_STATEMENT: 17` |
| 95 | `UNSUPPORTED_STATEMENT: 8`, `PARSE_ERROR: 3` |
| 59 | `UNSUPPORTED_STATEMENT: 5`, `MACRO_DEFINITION: 2` |
| 42 | `UNSUPPORTED_STATEMENT: 6`, `MACRO_DEFINITION: 3` |
| 39 | `UNKNOWN_JSON_INPUT: 39` |

**`UNSUPPORTED_STATEMENT` 是这批残余的主因**——977 行的文件里有 26 条语句被判定为「不是 Query」。这些通常是：

- `from db.x insert ... insert ...`（Hive 多 INSERT，顶层是 `From` 而非 `Insert`）
- `create table ... as select`（CTAS，顶层是 `Create`）
- 独立 `select`（不是最终产出，但里面确实有键读取）

**这是下一步（③）唯一的主战场，而且必须在引擎里改，ingest 层帮不上。**

---

## 4. 附带发现：`$.[0].key` 这种路径 sqlglot 不认

```
Invalid JSON path syntax. Expected key name or * after DOT at index 2: $.[0].accountGroupKey
```

生产代码里真实存在 `get_json_object(col, '$.[0].accountGroupKey')`（数组下标，点号位置不规范），sqlglot 的 JSONPath 解析器直接报错。

| 全语料统计 | 处数 |
|---|---|
| `$.[0]...` 形态 | **28** |
| `$[0]...` 标准形态 | 7 |
| 普通对象路径 `$.a.b` | 10,954 |

占比 0.2%，不影响总量，但**这些键是静默丢失的**——既不报 unknown（被当成路径语法错误吞掉），也不产出 use。建议：路径解析失败时至少记一条 `UNSUPPORTED_JSON_PATH` 诊断，不要静默。

---

## 5. 现在的实际位置与下一步

```
44.0%（原样提交）
  ↓  ingest 层 87 行（本文实测）
72.4%（原口径）/ 82.6%（修正口径）
  ↓  ③ UNSUPPORTED_STATEMENT 的语句体提取（CTAS / 多 INSERT / 独立 SELECT）
~82%（预计，33 份文件 1205 条）
  ↓  ③ 列绑定（LOWER/CAST 包裹、派生表 UNION、同名列歧义）
~88%（预计）
  ↓  其余语料的零产出
~92%（预计）
  ↓  UDF 语义 / 动态键 / 单语句 >64KB（详见 `19` §4、`20` 号词法兜底）
100%（分层交付）
```

**结论：①② 已经从「预测」变成「可运行、可复现」；③ 的 1205 条必须动引擎。**

---

## 6. 复现

```bash
# ingest 原型（87 行，不依赖仓库）
ls /tmp/proto/ingest.py

# 逐语料实测
BE=/tmp/wtdev2b/backend python /tmp/proto/run2.py '/tmp/prod/showpage/show_page_lineage/03_etl/*.sql' '页面血缘'
BE=/tmp/wtdev2b/backend python /tmp/proto/run2.py '/tmp/prod/sqlglot/**/*.sql' '表2下游'
BE=/tmp/wtdev2b/backend python /tmp/proto/run2.py '/tmp/prod/flat/**/*.sql' '表145下游'

# 剩余零产出定位
BE=/tmp/wtdev2b/backend python /tmp/proto/remain.py '/tmp/prod/showpage/show_page_lineage/03_etl/*.sql' '页面血缘'
```
