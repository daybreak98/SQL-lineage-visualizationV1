# 深度探查（第三批）：坐标语义 / 确定性 / 健壮性 / compose 契约

- 日期：2026-11-30
- 被测版本：主分支 `9d135e4`
- 方式：真实接口探针，全部在 `/tmp` worktree，未改仓库
- 与前两批的关系：`08` 记结构类 P0、`11` 记功能与健壮性；本文是**证据可信度与入口契约**层面

---

## 0. 结论（四条）

| # | 发现 | 性质 |
|---|---|---|
| 1 | **`uses[].position` 语义不统一**：EXTRACT 指向函数名，WHOLE_RAW/TUPLE_REQUEST 指向**输出别名** | 证据链可信度 |
| 2 | `TUPLE_REQUEST` 19/19 全部只见别名，**定位不到 `json_tuple(` 调用** | 证据链可信度 |
| 3 | 确定性 ✅ ／ 健壮性 ✅（10 类病态输入无一 500） | 可放心用 |
| 4 | `compose` 模式可用，但契约极重且**不产出键级结论** | 入口选型 |

---

## 1. 坐标语义审计（最重要的发现）

对 22 份真实 SQL 的 1451 条带坐标 `uses` 做切片审计：

| kind | 总数 | 坐标落在函数名 | 坐标落在源列名 | 坐标落在输出别名 |
|---|---|---|---|---|
| `EXTRACT` | 29 | **29（100%）** | 0 | 0 |
| `WHOLE_RAW` | 1403 | 0 | 1333（95%） | **70（5%）** |
| `TUPLE_REQUEST` | 19 | 0 | 0 | **19（100%）** |

**问题**：同一个字段 `position` 在三种 kind 下指的是三种不同的东西。

- `EXTRACT` → `get_json_object` 的函数名位置 ✅ 合理（消费点）
- `WHOLE_RAW` → 多数是源列名，但**改别名时会跳到别名**（`url_user_route_trace AS user_path` → 坐标指向 `user_path`）
- `TUPLE_REQUEST` → **永远指向别名**，因此无法指出 `lateral view json_tuple(...)` 的调用位置

### 后果

- 前端/结果文件若用同一个 `position` 字段渲染「使用点」，会同时出现三种高亮对象
- O5「证据链属实」要求能指到**代码行**：`TUPLE_REQUEST` 的行号指向投影别名，复核者跳过去看不到 `json_tuple` 调用

### 建议

`uses` 输出两个坐标，不要二选一：

```json
{ "expression_position": {...},   // 函数名 / 表达式
  "alias_position": {...} }        // 输出别名（若有）
```

并要求：**同一 kind 的 `expression_position` 语义必须一致**。

---

## 2. 确定性（✅ 通过）

同一请求连打 3 次，响应 sha256 完全一致：

```
['bbda234c3b27']  →  一致
```

**意义**：审计场景要求「同输入同结论」；目前成立。注意这只在**缓存关闭**、**同一 sqlglot 版本**下验证过（见 `08` §P0-6 版本降级风险）。

---

## 3. 健壮性（✅ 无 500）

| 输入 | 结果 |
|---|---|
| 空字符串 | 422（min_length 拦截，合理） |
| 只有空格 | 200 `NO_ANALYZABLE_SQL` |
| 未闭合括号 / 引号 | 200 `ANALYSIS_INCOMPLETE` |
| 5000 列单行 | 200 |
| 中文别名 | 200 `JSON_USE_OBSERVED` ✅ |
| 反引号列 / 表 | 200 `JSON_USE_OBSERVED` ✅ |
| 大写表名 / 大写键名 | 200 `JSON_USE_OBSERVED` ✅ |
| 注释内嵌括号 | 200 |
| 分号注入（多语句） | 200（按多语句处理） |
| 非 SQL 文本 | 200 |
| 30 层嵌套 | 200 |

**结论**：防御性解析层是有效的。**这一项可以作为"敢上线"的证据写进方案文档。**

### 顺带纠正一处此前的误判

我先前的探针曾得出「派生链 ≥5 层只有最外层可用」。**该结论错误**——探针构造的 SQL 语义无效（中间层输出别名不一致）。用合法链重测：

```
派生层数 0/1/2/3/4/6  →  全部 JSON_USE_OBSERVED，根 2、EXTRACT 1、0 未决
```

**单语句内的多层派生链是正常的**；问题只在「派生表内的 `select *`」（G-06）。

---

## 4. `compose` 模式（多快照链）

**可用**（HTTP 200），但契约很重：

| 输入项 | 要求 |
|---|---|
| 每个 port | `snapshot` + `sql_sha256`（64 hex）+ `statement` + `scope` + `slot` |
| 每条 link | `consumer_source`（含 relation / column / binding）+ `producer_port` + `binding_status` + `evidence` + `partition` |
| 受保护输出 | `port` + `demand`（`WHOLE_VALUE` / `VALUE_PATH` + 路径 token） |

**两个关键限制**：

1. `consumer_source` 是**严格模型**（`extra="forbid"`）——多传一个 `slot` 就 422
2. 返回值里**没有键级判定**：只有 `local_snapshots` / `caller_contracts` / `unresolved_boundaries` / `source_demands`，`review` 为空

**结论**：compose 适合「声明式拼图 + 边界未解项」，**不适合多跳键级传播**。我们的 v2 应自建图（用 `mappings.inputs`），不要押在 compose 上。

---

## 5. 补充：跨批一致的三个数字

| 指标 | 值 |
|---|---|
| 带坐标 uses 总数 | 1451 |
| 坐标可疑（源列名与别名不一致） | 70（4.8%） |
| EXTRACT 坐标落在函数名 | 29/29 |

---

## 6. 建议动作

| 序 | 动作 | 成本 | 收益 |
|---|---|---|---|
| 1 | `uses` 拆成 `expression_position` + `alias_position` | 低 | 证据链可复核 |
| 2 | `TUPLE_REQUEST` 补 `expression_position` | 低 | 行级定位 |
| 3 | 把「病态输入零 500」写进方案文档 | 0 | 稳健性证据 |
| 4 | v2 自建图，不使用 compose | 0 | 避免重契约 |
