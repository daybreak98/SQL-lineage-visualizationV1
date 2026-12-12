# DataAgent 0.6.5 亚字段血缘复查与修复交接

2026-12-13 · Hive / Spark · DataAgent 离线包与工作台

**建议沙箱升级到 [v0.6.5 离线包](../../../review_packages/DataAgent-JSON-Lineage-v0.6.5.zip)。** 对两个版本的 ZIP 分别解压后运行同一批七个合成案例，有两例从误剪恢复为 KEEP，两例撤回缺乏依据的 PRUNE，一例补回已知输入路径，一例去掉虚构的源列候选。正常取键和未使用键的对照结论保持一致。

这轮还修复了单项报告和批次汇总的可信度问题。旧版曾接收同表另一份 SQL 的复核结果，出现首轮 KEEP、最终 PRUNE、交付 OK。新版逐轮核对输入并保留冲突证据。批量评分也按每个键实际出具结论的轮次计算。

## 1. 接手入口与版本

| 项目 | 位置与说明 |
|---|---|
| 比较起点 | [e1af0db](https://github.com/daybreak98/SQL-lineage-visualizationV1/commit/e1af0db7aa820c528d3097ef34d7f7bd934dda0e) 和 [0.6.4 修复报告](DATAAGENT_REPAIR.md)。复查时 dev2 仍为 1709e70，master 仍为 9d135e4。沿用包含前两轮修复的 optimize/subfield-dev2 |
| 代码和测试 | [c629c63](https://github.com/daybreak98/SQL-lineage-visualizationV1/commit/c629c635146e999fcf91172e17242ef41e445e19) 同步两端核心逻辑，更新沙箱核验、批次评分及说明 |
| 离线包 | [44298b9](https://github.com/daybreak98/SQL-lineage-visualizationV1/commit/44298b9320048e1b869e97f8f35faf6b0b78ec0a)，1,059,330 字节，SHA-256 为 `6850327189416cc55257bbc598686edb7800510ee9c10a58eb53d4942c070560` |
| 运行依赖 | 继续使用 SQLGlot 30.31.0。工作台走 FastAPI，沙箱走随包 Python CLI。原有引擎单查、独立预判、局部补查、参数回放、宏和多表入口均保留 |
| 安装与回退 | 将完整 ZIP 解压到新目录，保持 [调用说明](../../../json-subfield-lineage/SKILL.md)、脚本和依赖同版。按 [输入说明](../../../json-subfield-lineage/references/inputs.md) 重新 prepare，重新核对 claims 和 checks。旧结果按原版存档。回退时切回完整的 [v0.6.4](../../../review_packages/DataAgent-JSON-Lineage-v0.6.4.zip) 目录，留意下述旧版误判 |

## 2. 两个发行包的实测对照

以下均通过解压后的 `scripts/review.py --engine-only` 入口执行。源表为 `db.events`，除第六项为全表发现外，其余指定列 `payload`。运行状态均为 OK，表内记录的是逐键判定。KEEP 代表在本任务内有保留依据，PRUNE 代表本任务内的可剪候选，UNKNOWN 需要补证据。

| 场景 | 观察项 | 0.6.4 | 0.6.5 | 对照项 |
|---|---|---|---|---|
| Spark 排序后限行 | `ORDER BY (2) LIMIT 1` 的第二列来自 `$.live` | PRUNE | KEEP | `$.dead` 仍 PRUNE |
| Spark 分组 | `GROUP BY ROLLUP(1, 2)` 的第二列来自 `$.live` | PRUNE | KEEP | `$.dead` 仍 PRUNE |
| Spark PIVOT | 派生列 k 作为旋转键，k 来自 `$.live` | PRUNE | UNKNOWN | `$.dead` 仍 PRUNE |
| Hive 多次数组投影 | 读取 `$.items[*].info[*].id`，点名 `$.items[0].info.id` | PRUNE | UNKNOWN | `$.items` 仍 KEEP，`info.peer` 与 `$.spare` 仍 PRUNE |
| Hive 再解析后出现负下标 | 先取 `$.box`，再取 `$.items[*].id[-1]` | 只有 `$.box` | 另有 `$.box::json.items` | 两个已知输入均 UNKNOWN |
| Spark 生成器别名 | `json_tuple(t.payload,'k') AS (id)` 后按 `get_json_object(id,'$.x')` 排序 | 额外生成 `id / $.x` PRUNE | 去掉该项 | `payload / $.k` 和 `payload / $.k::json.x` 仍 KEEP |
| Spark 常规对照 | 只将 `$.active` 投影到输出 | active KEEP，unused PRUNE | 相同 | 保护正常召回 |

### 2.1 结果回溯漏看行控制

```sql
SELECT id
FROM (
  SELECT id, get_json_object(payload, '$.live') AS k
  FROM db.events
  ORDER BY (2) LIMIT 1
) q
```

外层只取 id，内层的 k 仍控制哪一行入选。旧逻辑只识别直接出现的整数。两端的 `_control_slots` 现在展开括号、ROLLUP、CUBE 和 GROUPING SETS 的分组槽，按投影位置回查。字符串 `'2'` 和算术项 `2+1` 保持普通表达式语义。这里沿用当前引擎对序号引用的方言假设，线上会话若关闭序号解释，需核对实际设置。

```sql
SELECT a
FROM (SELECT id, get_json_object(payload, '$.live') AS k FROM db.events)
PIVOT (COUNT(*) FOR k IN ('a','b'))
```

PIVOT 可能通过隐式分组、聚合和旋转列影响结果，UNPIVOT 可能过滤空行。旧逻辑从输出 a 倒推时漏掉变换的输入。现在扫描关系节点及 JOIN 后挂载的变换，为相关输入记录 `unsupported_pivot`。派生表已有投影范围时，仅影响该范围内的候选。直接在物理表上旋转时，隐式分组可能让整列进入 UNKNOWN。后续要进一步提高召回，先建模聚合、旋转和分组各自的输入槽，并保留空值策略的对照。

代码见 [工作台回溯](../../../backend/app/services/subfield_result_demands.py) 和 [沙箱回溯](../../../json-subfield-lineage/scripts/cli/engine/app/services/subfield_result_demands.py)。回归见 [工作台序号和旋转用例](../../../backend/tests/integration/test_subfield_ordinal_pivot_demands.py) 与 [沙箱 CLI 用例](../../../json-subfield-lineage/tests/test_ordinal_pivot_demands.py)。

### 2.2 数组、再解析和动态路径

Hive 取 `$.items[*].info[*].id` 时，第一次投影可能已经把每个对象的 info 汇集成列表。第二个通配符可能在这个列表上工作。直接把两个选择器视为原数据中的两层数组，会错误排除 `$.items[0].info.id`。类似地，`$.items[*].info[0]` 可能返回完整编码值，继续解码或切分得到的路径也要核对。

两端分别修改 [工作台路径判定](../../../backend/app/services/subfield_pruning.py) 与 [沙箱路径判定](../../../json-subfield-lineage/scripts/cli/engine/app/services/subfield_pruning.py)。Hive 的潜在重叠记录 `JSON_SHAPE_UNVERIFIED`。Spark 保留自己的选择器规则。遇动态取键、部分路径字面量失败时，自动发现沿已知输入回溯，保留 `::json` 解码步骤，停在可定位的成员。显式点名和目录限定仍按原范围执行。两端对部分动态表达式的诊断码可分别为 `PATH_LITERAL_UNVERIFIED` 和 `DYNAMIC_PATH`，具体判定均为 UNKNOWN。见 [工作台数组回归](../../../backend/tests/test_subfield_array_inputs.py) 与 [沙箱数组回归](../../../json-subfield-lineage/tests/test_subfield_array_inputs.py)。

### 2.3 源列、别名和同一行的多种用途

- JOIN 内的 `SELECT t.*` 按 t 的实际关系实例导出。双星号、同名槽、改写过的星号和未知限定符继续待核。
- 在排序、分发和聚簇子句中核对投影别名。窗口内部排序与显式的 `t.id` 继续查物理输入。对于生成器命名的多列，前向解析遇到同名排序引用时保留别名提示，反向解析负责按槽位定位具体 JSON 路径。
- 同一行出现 `SELECT t.payload ... WHERE length(t.payload)>2 ORDER BY t.payload` 时，列证据同时保留投影、过滤和排序。去重键增加实际消费原因。

定位到两端 `subfield.py` 中的 `has_generator_alias`、[独立读点扫描](../../../json-subfield-lineage/scripts/scan_sql.py) 和 [列级证据](../../../json-subfield-lineage/scripts/column_facts.py)。复跑 [生成器回归](../../../backend/tests/test_subfield_json_tuple_reparse.py) 与 [扫描回归](../../../json-subfield-lineage/tests/test_scan_bindings.py)。

## 3. DataAgent 如何复核局部证据

位置在 [local_review.py](../../../json-subfield-lineage/scripts/local_review.py)，复现脚本为 [test_consumer_proof.py](../../../json-subfield-lineage/tests/test_consumer_proof.py)。以下是整段 SQL 解析有困难、允许局部核验时容易混淆的四种情况。

| 合成触发条件 | 旧行为与根因 | 当前规则与对照 |
|---|---|---|
| 带导出包装的任务，逐词把 ORDER、BY、j、LIMIT、2 声明为 `context_only` | 单词分别通过格式校验，排序和限行从复核范围消失 | 仅确认已定位的独立标记，保留行内 `@export@` 支持。缺少排序时 UNKNOWN，包含整列排序的完整复核为 KEEP |
| 未被消费的 CTE，传入内层 SELECT 文本作为 `probe_sql` | 字符串形式绕过了 `probe_sql=true` 的外层消费检查，误判 KEEP | 原文片段的两种写法都检查外围查询，未消费键可按完整范围排除 |
| 以另一份 SELECT 改写函数，顺便漏掉 WHERE，或局部运行未产生条目 | 只验证源列或 SQLGlot 片段，接受了脱离任务的正向证据 | 要求原文绑定和保留任务上下文的表达式重放。缺少本轮局部记录时，保留待核原因 |
| `f(t.j,t.j)` 的排除依据显式指向第一个 `consumer_start` | 一个参数的材料可能覆盖整次调用 | 仅第一参数有证据时 UNKNOWN，两处证据都齐全可复核。保留有同版函数依据的完整表达式重放 |

排查时先查 `comparison.json` 的 `consumer_gaps`，再用 `local_refs` 进入 `local-probes.json`。核实 `original_span`、`linked`、`full_expression_replay`、`engine_status` 和 `all_consumers_covered`。偏移量按分析 SQL 从零起算的字符位置记录，行号从 1 开始。

## 4. 引擎结果怎样串到另一个任务

**复现方式。** 首轮分析 `SELECT get_json_object(t.j,'$.dead') FROM db.t t` 并点名 `j / $.dead`。只在显式复核子进程中将 SQL 调换为 `SELECT t.id FROM db.t t`。源表、列名、路径、方言、引擎版本全部相同。旧版自动发现记录 KEEP，显式结果覆盖为 PRUNE，进程退出 0，交付 OK。这个反例通过故障注入构造，未观察到生产环境曾发生串用。

**修复链路**

1. [engine_request.py](../../../json-subfield-lineage/scripts/engine_request.py) 集中解析 CLI 请求。[review_health.py](../../../json-subfield-lineage/scripts/review_health.py) 在启动前读取输入并计算预期摘要，[cli/run.py](../../../json-subfield-lineage/scripts/cli/run.py) 从实际读取的值独立计算摘要。整段 SQL 还需与预检快照一致。
2. `input_sha256` 覆盖 SQL 原文、方言、源表、列、路径范围、解析后的 schema、宏和分析开关。文件名、输出位置及静默开关不影响结果。按 `runs[].file` 与对应结果的 `input_sha256` 对照。首轮与显式复核范围不同，摘要通常也不同。该摘要用于检出输入错配，未提供外部签名或来源认证。
3. 读取结果时核对版本、列范围、逐键状态、重复字段、证据结构和汇总列表。超出点名范围的键无权覆盖首轮结果。来源不符时保留运行错误，目标项为 UNKNOWN，退出 2。
4. 即使摘要相同，若同一键两轮分别给出 KEEP 和 PRUNE，[review.py](../../../json-subfield-lineage/scripts/review.py) 也记录 `ENGINE_DECISION_CONFLICT`，保留两轮索引，交付 UNKNOWN。纯引擎诊断和 Agent 复核都执行这项检查。
5. 引擎意外只完成部分计算且无法定位具体列时，受影响的 PRUNE 退回 UNKNOWN，原始状态仍可查询。能定位到单列的故障记入 `failed_columns`。点名列却未读到目标表时，空报告标为 PARTIAL，并提示检查任务版本和表名。

**三个常用定位字段**

| 位置 | 说明 |
|---|---|
| `preflight.json` 的 `sql_sha256` | 生效 SQL 身份，先与 `analysis.sql` 的实际字节核对 |
| `assessment-request.json` 的 `context_sha256` | 整次复核的身份，包含包版本、实例、候选、作用范围和输入资料。用于核对预判及 checks |
| `agent-review.json` 的 `runs` 与 `entries` | 按文件查本轮输入摘要和错误，按 `run/index` 查逐键原始记录。出现冲突时再看 `baseline_run/baseline_index` |

具体注入脚本见 [test_review_integrity.py](../../../json-subfield-lineage/tests/test_review_integrity.py)。报告中的“引擎状态”供排障使用，业务侧读取 `entry.status`，同时检查 `review_health`。仅凭进程退出 0 或单个 `engine_status` 做删键决策会丢失任务范围和冲突提示。

## 5. 批次汇总与金标为何会偏高

[batch_check.py](../../../json-subfield-lineage/scripts/batch_check.py) 先执行各任务，再补查新增的键，最后分别生成覆盖结论和评分。此前存在三处脱节。

- **报告错配。** 曾给 a.sql 放入同一目录下表名、来源都不同的报告，旧批次仍采信了 PRUNE。新增 `verify_report` 对照任务来源、原件、生效 SQL、参数、候选、版本和存档。对于采信的 KEEP、PRUNE，按判定来源追到引擎条目或复核记录。错表、原件漂移、状态冲突、引擎摘要不符、越界索引均有故障注入对照。
- **覆盖与计分不一致。** 旧版覆盖报告已撤回降级轮次的 PRUNE，计分却仍给命中。现在对应失败结果记为 FAILED，降级的剪枝记为 UNVERIFIED_PRUNE，缺项记为 MISSING。它们留在对应金标的召回分母中。测试的两个 PRUNE 金标中，健康首轮确认一项，降级补查提供另一项，实际计为 1/2。另一项的覆盖为 UNKNOWN。没有有效预测时，精确率保留空值。
- **补查金标匹配错轮次。** 补查只接收首轮缺少且实例一致的键。在 `summary.json` 的任务记录中查 `supplement.accepted_keys`，这些键改用补查的 `context_sha256` 校验。首轮已确认项继续使用首轮指纹。对只提供模板哈希的参数任务，仍要求真实实例信息。

回归见 [test_batch_coverage.py](../../../json-subfield-lineage/tests/test_batch_coverage.py)。实际使用先看 `delivery_counts`、`missing_task_keys`、`degraded_engine_tasks` 和 `discovery_issues`，再查 `coverage.json`。汇总范围是 `SUBMITTED_TASKS_ONLY`。列入批次的任务与真实下游之间还需核查版本、分区及实例覆盖。

## 6. 验收记录与复跑

| 位置 | 本轮结果 |
|---|---|
| 工作台后端 | 1,138 项和 20 个子场景通过。pytest 与 Starlette 相关依赖有弃用提示 |
| 工作台前端 | 37 份测试文件通过，224 项通过、1 项原有跳过。首次与后端、沙箱同时运行时写入范围用例超过默认 5 秒。独立运行 2 个 worker 后全套通过，未调整断言或时限 |
| 沙箱 ZIP | Python 3.12.16 空虚拟环境，事先确认未安装 SQLGlot。12/12 组通过，其中 59 个 unittest 测试和 29 条脚本 PASS 记录 |
| 构建 | 同一依赖环境构建两次，ZIP 字节一致。233 条 SHA256SUMS 全部通过，45 份非第三方源码、说明和测试与提交内容逐字节一致 |
| 双包对照 | 在独立目录使用两个发行包运行第 2 节的 7 组 SQL，共 14 次调用。仅使用合成 SQL、临时文件和故障注入 |

以下命令从仓库根目录执行。工作台沿用项目现有的后端虚拟环境和前端依赖，打包解释器需要已安装并锁定的 SQLGlot 30.31.0。

```bash
set -eu
(cd backend && PYTHONPATH=.. python -m pytest -q)
(cd frontend && npm test -- --maxWorkers=2)
work=$(mktemp -d)
zip=review_packages/DataAgent-JSON-Lineage-v0.6.5.zip
python tools/build_dataagent_package.py --out "$work/rebuilt.zip"
cmp "$zip" "$work/rebuilt.zip"
python -m venv --without-pip "$work/clean"
python -m zipfile -e "$zip" "$work/new"
(cd "$work/new/json-subfield-lineage" && sha256sum -c SHA256SUMS)
"$work/clean/bin/python" -B "$work/new/json-subfield-lineage/tests/run_all.py" --jobs 4
```

复现首个误剪使用同一个临时目录，预期旧包对 live 给出 PRUNE，新包给出 KEEP，两个版本对 dead 都给出 PRUNE。

```bash
python -m zipfile -e review_packages/DataAgent-JSON-Lineage-v0.6.4.zip "$work/old"
cat >"$work/demo.sql" <<'SQL'
SELECT id FROM (
  SELECT id, get_json_object(payload,'$.live') AS k
  FROM db.events ORDER BY (2) LIMIT 1
) q
SQL
for version in old new
do
  "$work/clean/bin/python" -B "$work/$version/json-subfield-lineage/scripts/review.py" \
    --sql "$work/demo.sql" --dialect spark --table db.events --column payload \
    --path '$.live' --path '$.dead' --engine-only --out-dir "$work/report-$version"
done
```

## 7. 下一轮验收重点

复用当前用例时，先固定源表、任务版本、候选范围和保护的输出。新增正例都配一个同源无关键对照，追踪误剪和过度待核两类损失。优先收集真实 PIVOT 输入槽、Hive 数组样本形态、动态路径实际值及同版 UDF 证据。若要评估双 95%，用独立标注的生产样本分别计算 KEEP、PRUNE 两类指标，保留失败、漏项和 UNKNOWN。

**本轮假设与范围。** 延续既有分支，交付可供 DataAgent 调用的离线包。验证只覆盖静态解析、离线回归和故障模拟。真实 DataAgent 调用、线上准确率与召回率、部署、改表和实际删键均未执行。
