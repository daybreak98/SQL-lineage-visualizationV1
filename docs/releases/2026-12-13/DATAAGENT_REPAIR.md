# DataAgent 0.6.4 亚字段血缘排查与修复交接

2026-12-13 · 面向接手沙箱工程或工作台的开发者

**七类已知问题均已修复并加入回归。** 在同表半连接、括号连接、按序改名和结构体整行输出的合成反例上，旧版曾把真实依赖判为 PRUNE。新版本能保留这些键，对缺少列顺序或未知函数实现的调用给出具体待核原因。DataAgent 可继续独立发现和复核。生产全量下游、同版本 UDF 及独立金标仍由部署侧提供，本轮没有测算线上双 95%。

## 接手时先做这三件事

1. 沙箱部署使用 [DataAgent-JSON-Lineage-v0.6.4.zip](../../../review_packages/DataAgent-JSON-Lineage-v0.6.4.zip)。解压保留顶层目录，使用包内配套的 [SKILL.md](../../../json-subfield-lineage/SKILL.md)。替换前留存旧目录、历史请求和报告。原报告可读，新运行要重新 prepare。
2. 先重跑 [沙箱用例](../../../json-subfield-lineage/tests/run_all.py)。如果要调整解析和剪枝，同时检查 [服务端引擎](../../../backend/app/services) 和 [随包引擎](../../../json-subfield-lineage/scripts/cli/engine/app/services)。两份实现各有自己的入口。修改后重建 ZIP，再用无第三方依赖的环境验收。
3. 阅读批次报告时，先看 `summary.json` 的 `delivery_counts`、`missing_task_keys`、`degraded_engine_tasks` 和 `discovery_issues`，再看 `coverage.json` 的各键各任务明细。将已提交任务和实际下游清单核对后，再决定哪些键可进入剪枝评审。

## 版本和原有依赖

| 层次 | 起点与变化 | 接手提示 |
|---|---|---|
| 仓库基线 | `dev2@1709e70` 已包含 `master@9d135e4`，领先 93 个提交 | 此次通过独立分支交付，保留原分支 |
| 上轮工作台 | `4580b8c` 对应前一轮本地 `22f33f5` 的同一文件树 | 含待核项显示、首键索引、候选补全、物理列换序和测试环境初始化 |
| 原沙箱 | `9587931` 单独导入 v0.6.1 的 Python 源码及原始测试 | 比较本轮修复时从此提交开始，方便排除导入文件产生的大量新增行 |
| 本轮修复 | `3d365e8` 包含两份引擎、复核与批量脚本、测试和打包工具 | 调用说明从 v0.6.3 同步更新到 v0.6.4，运行包与说明版本一致 |

原工程包 SHA-256 为 `4d710be9998456ff8ea3da7cbb49dd6282bacd5e16ea5719088e5c0006bfba85`。本轮保持 SQLGlot 30.31.0，保留临时宏、FreeMarker、参数回放、分隔后再解析、整列证据、原文位置、Agent 预判及局部补查。工作台继续通过 FastAPI 调用后端，DataAgent 直接使用包内 Python 脚本，无需启动服务。

主要调用顺序为 `review.py` 准备本次输入，`cli/run.py` 先发现键，`scan_sql.py` 和 `column_facts.py` 记录原文与列证据，`compare_agent.py` 对齐预判并规划差异，`review.py` 发起显式核验，`local_review.py` 复核补充材料，最后生成 `agent-review.json` 与 `report.md`。批量入口 `batch_check.py` 在每个任务封存首轮结果后，再对缺失项补查。

## 1. 引擎如何漏掉真实依赖

### P0-1　半连接、反连接和括号内的连接条件

```sql
SELECT e.id
FROM db.events e
LEFT SEMI JOIN (
  SELECT b.id FROM db.events b
  WHERE get_json_object(b.payload, '$.active') = 'Y'
) r ON e.id = r.id
```

删去 active 会改变右侧哪些 id 合格，继而改变左侧结果行。旧版只沿 SQLGlot 的 `selected_sources` 遍历。它按投影可见性排除了右侧，导致过滤条件丢失。左侧又已经命中同一物理表，旧代码据此认为溯源完成。类似地，`FROM (db.events e JOIN db.dim d ON get_json_object(e.payload,'$.k')=d.id)` 把连接挂在表节点上，只遍历 SELECT 顶层 joins 就会漏掉 k。

**修复。** 两端 `subfield_result_demands.py` 的 `_join_steps`、`scope_inputs`、`join_bindings` 按原文引用实例枚举行输入，保留 SELECT 的可见范围。各个 ON、USING、NATURAL 只使用自身可见的左右关系。单独递归右侧筛行条件，隔离重复使用的别名。沙箱的原文扫描也补充了未点名的连接读点。

**回归。** 上述两例由 PRUNE 改为 KEEP。对照包括右侧未被使用的投影、多个同名右侧别名、未被引用的 CTE、后续表同名列，以及括号组是否带别名。见 [工作台 JOIN 测试](../../../backend/tests/integration/test_subfield_join_demands.py) 和 [沙箱 JOIN 测试](../../../json-subfield-lineage/tests/test_join_demands.py)。

### P0-2　CTE 列声明、同一 CTE 的多次改名和物理表顺序

```sql
WITH s AS (SELECT e.id,e.payload FROM db.events e)
SELECT get_json_object(t.j, '$.pin'), get_json_object(u.j, '$.spare')
FROM s AS t(i,j) JOIN s AS u(j,i) ON t.i=u.j
```

目标列为 db.events.payload。两处 j 在不同位置，t.j 来自 payload，u.j 来自 id。另一个最小例是 `q(i,j) AS (SELECT * FROM s)`。旧代码可能沿 j 的拼写反查 s，s 中没有 j 就直接跳过了该列。

**修复。** 正向 `subfield.py` 通过引用推回生产列，逆向 `subfield_result_demands.py` 通过 `_AliasReference` 和 `_slot_layout` 保存每次引用独立的输出顺序。先展开顺序可证的星号，再映射声明位置。物理表改名使用版本一致、位置连续且与全列集合一致的 `select_star_order`。普通 columns 数组只提供列集合。顺序缺失、过期或重复时，仅受影响的路径退回待核。

对照结果为 pin 保留，spare 在该目标列可排除。顺序凭据示例及列冲突见 [后端别名用例](../../../backend/tests/test_subfield_renamed_inputs.py) 和 [沙箱别名用例](../../../json-subfield-lineage/tests/test_renamed_inputs.py)。`subfield_input_order.py` 当前接受 1 至 64 个唯一的简单列名，超出时按缺少可信顺序处理。

### 复审新增　函数实参中的星号

原版对 `SELECT to_json(struct(t.*)) FROM db.t t` 点名 j 的任意键时，可能同时缺少读取记录和待核记录，最后给出 PRUNE。两端解析器识别本轮支持的 Spark 构造与序列化形式，`_star_value` 按限定输入处理。直接输出 `struct(t.*)`、`to_json(struct(*))`、`to_json(struct(t.*))` 及参与 `COUNT(DISTINCT t.*)` 的列受保护。普通 `COUNT(*)` 仍只依赖行数。未知函数 `h(t.*)` 留下 `OPAQUE_STAR_ARGUMENT`，防止另一处函数的排除声明覆盖它。

## 2. 如何避免 Agent 的部分证据升级成 PRUNE

### P0-3　覆盖每次实际消费

```sql
SELECT f(t.j), g(t.j) FROM db.t t
```

旧版只需找到一条匹配原文的 `all_consumers` 声明。只检查 f 且误以为覆盖全任务时，就可能把 g 仍在使用的键列入剪枝候选。

- [compare_agent.py](../../../json-subfield-lineage/scripts/compare_agent.py) 的 `missing_consumers` 按原文位置核对每次消费。只提交 f 的实现时返回 UNKNOWN，并把 g 的位置写入 `consumer_gaps`。若 f 和 g 的同版契约均已排除该键，仍支持独立判断。
- 重复的函数文本用 `evidence.start` 指定片段起点。同一调用中 `f(t.j,t.j)` 的两个参数用 `consumer_start` 分开。两个偏移都按 analysis.sql 的字符计数，从 0 开始。同行多处材料用 `checks[].start` 对齐原文。大小写变体和未证实的列顺序保留冲突信息。
- [local_review.py](../../../json-subfield-lineage/scripts/local_review.py) 确认替换前后调用外部的词法单元仍一致。补查表达式尾部加行注释可能吞掉后续调用，单比对前后缀字节会漏过这种变化。局部 SQLGlot 仅验证绑定时，必须有本轮真实核验记录及逐处依据。显式复查或局部探针运行失败会留下缺口。
- [review.py](../../../json-subfield-lineage/scripts/review.py) 的 `gate` 检查整列正向证据、同一任务同一键已取得的 KEEP 材料和独立扫描错误。相反的明确证据须保留供复核。已有整段预检失败、局部原文完整恢复的用法仍可继续。

[证据回归](../../../json-subfield-lineage/tests/test_consumer_proof.py) 覆盖单一和多个消费者、重复调用与重复参数、列大小写、改名列、未知星号、同键冲突、注释和失败探针。遇到 `consumer_gaps` 指向透传列时，可补该处的原文与用途依据，或按同版函数做完整表达式复核。程序核对位置和覆盖范围，函数版本与实现本身仍需可回查来源。

## 3. 四类召回与运行完整性问题

### P1-1　数组路径被具体下标校验过滤

原文 `get_json_object(t.j,'$.items[*].id')` 能被解析成通配选择器，但原来的候选接口只接受具体下标。完整选择器过滤后，固定前缀 items 也消失了。

沙箱 [subfield_pruning.py](../../../json-subfield-lineage/scripts/cli/engine/app/services/subfield_pruning.py) 现在把原选择器与可判断的固定父键分开，配合 [scan_sql.py](../../../json-subfield-lineage/scripts/scan_sql.py) 和 [cli/run.py](../../../json-subfield-lineage/scripts/cli/run.py) 补齐未点名的源列。直接输出时 items 为 KEEP，外套未知函数时保留 UNKNOWN。根数组没有固定前缀时保留选择器，避免虚构下标。已有分隔、再解析载体优先补全，额外候选达到上限时保留遗漏标记。首键索引保持全列读取及降级路径可见。

[回归](../../../json-subfield-lineage/tests/test_wildcard.py) 覆盖 Hive、Spark、NVL、分隔再解析、未知函数、批量发现和索引与全量判断的一致性。

### P1-2　两边都待确认时跳过复核

```sql
WITH s AS (
  SELECT get_json_object(t.j,'$.dead') AS unused, t.id
  FROM db.t t
)
SELECT id FROM s
```

任务只输出 id。自动发现可以看到 dead，但缺完整键目录时初判 UNKNOWN。Agent 也预判 UNKNOWN，旧流程认为一致并结束。现在保留原始一致率，另用 `difference-plan.json.explicit_checks` 记录实际复核清单。按列合并一次点名查询后，该反例得到 PRUNE。真实的未知语义仍保留 UNKNOWN。直接用 CLI 同时传入 `--all-keys` 和点名路径时，额外候选仍执行自动发现的目录校验。

### P1-3　预检正常掩盖运行失败

旧版模拟复核子进程崩溃、没有生成文件、遗漏点名键及某一列失败时，均可能返回 0。损坏的 JSON 还会导致异常退出，丢失其余结果。现在由 [review_health.py](../../../json-subfield-lineage/scripts/review_health.py) 记录每轮执行情况，校验版本、表、方言、列、路径和状态，保留健康列的结果。点名复核失败时，原先自动发现的同键结果仍可从 observed.json 审计，最终记录明确显示本次缺失。

| 入口或字段 | 读取方法 |
|---|---|
| `preflight_health` | 输入预检结果 |
| `engine_health` | 预检和各次实际引擎执行的汇总 |
| `review_health` | 当前请求的交付完整度。合法 UNKNOWN 是语义判断，和运行失败分开统计 |
| `runs[].errors`、`missing_paths` | 子进程异常、格式问题及具体缺失路径 |
| `local_recovery` | 整段被预检阻断后，所有本次请求都由局部确定证据恢复。此时保留引擎降级信息 |
| 单任务退出码 | 0 表示正常完成当前阶段。2 表示存在执行错误，仍保留报告。3 表示预检阻断。参数或身份错误请核对 stderr |
| 批量退出码 | 交付含 FAIL 或 PARTIAL 时返回 2，结合任务明细判断可用范围 |

**另外两项保护。** 相同 SQL 下变更 schema 附带的 json_paths 或候选来源时，旧的上下文指纹可能仍可使用。新版把统一候选摘要、候选来源及包版本并入请求指纹。原始 CLI 也取消了给缺失的目录版本或来源填占位值的做法。严格校验需要真实版本、出处、完整声明与合法目录。[相关回归](../../../json-subfield-lineage/tests/test_review_integrity.py) 包含故障注入、同键冲突、过期证据和严格目录判断。

### P1-4　逐任务新增的键遗漏了其他下游

设任务甲通过 UDF 复核新增 `j.$.b` 并排除了该键，任务乙直接输出 j，任务丙只用 id。旧版批量清单可能为零且显示零失败。修复后的 [batch_check.py](../../../json-subfield-lineage/scripts/batch_check.py) 会保留首轮并补齐乙、丙缺失的键。乙给出 KEEP 后汇总为 KEEP。

| 产物 | 用途 |
|---|---|
| `known_keys.json` 和 `task-####/` | 冻结首轮输入与原始报告，保留 Agent 初判 |
| `effective_keys.json` | 首轮候选与各任务实际结果的并集 |
| `task-####-delta.json` 和 `task-####-supplement/` | 只补缺项，使用封存原件与同一实例参数，校验实例身份。旧项保留首轮结果 |
| `coverage.json` | 给每个键列出 KEEP、PRUNE、UNKNOWN 或 MISSING 任务。任一明确 KEEP 优先，所有提交任务均有健康的排除记录才汇总 PRUNE |
| `summary.json` | 区分冻结和最终候选数、补查任务、失败任务、引擎降级、缺失组合及评测结果 |

参数模板需要独立金标对应实际实例。推荐保存任务的 `instance_sha256`，也支持同一 `context_sha256` 或实际 SQL 摘要 `sql_sha256` 配合 `params_ref`。只给原模板摘要记 INSTANCE_UNVERIFIED，已知版本不一致记 VERSION_MISMATCH。无参数旧金标继续兼容。[批量用例](../../../json-subfield-lineage/tests/test_batch_coverage.py) 同时检查补查漂移、损坏报告与部分失败。

## 4. 验收记录

在 Python 3.12.16、SQLGlot 30.31.0 和 Node 24.24.0 下执行。使用仓库自带用例与合成 SQL，未接入生产集群或调度平台。

| 检查 | 结果 |
|---|---|
| 后端完整 pytest | **1,119 项通过**。保留依赖弃用提醒，未降级依赖 |
| 前端 Vitest | **224 项通过，1 项原有跳过**。跳过项在 SearchBar.test.tsx，涉及已移除的表达式搜索范围 |
| 沙箱独立压缩包 | **9/9 组通过**。其中 6 个新增 unittest 文件共 37 项，原有 3 组脚本共输出 29 条 PASS |
| 并发测试隔离 | 并发跑局部测试曾因共用 metadata_test.db 出现 SQLite 读写错误。现在 conftest.py 为每个进程分配临时目录，两个并发测试进程各 23 项通过 |
| 打包一致性 | 同一环境连续两次构建的 ZIP 字节相同。解压后 229 条 SHA-256 校验全部通过，使用无预装 SQLGlot 的独立虚拟环境执行所有沙箱测试 |

离线包对应提交 `9d791bd`，SHA-256 为 `cbce2d1e8d1805c3a7965f12adfaa9dfcd15f6e6b2daa7cc328d08367b7d1f1e`。清单包含 Python 源码、用例、使用说明和 SQLGlot 依赖及许可证。版本号集中在 [release_info.py](../../../json-subfield-lineage/scripts/release_info.py)，构建入口会校验依赖版本和 wheel 中的文件摘要。

### 如何复跑

在具备项目依赖的仓库根目录执行。打包依赖只需安装 `json-subfield-lineage/requirements.txt`，离线验收会另外建立一个没有第三方包的环境。

```bash
set -eu
(cd backend && PYTHONPATH=.. python -m pytest -q)
(cd frontend && npm test -- --maxWorkers=3)
python -B json-subfield-lineage/tests/run_all.py --jobs 4
work=$(mktemp -d)
python tools/build_dataagent_package.py --out "$work/dataagent.zip"
python -m venv --without-pip "$work/empty"
python -m zipfile -e "$work/dataagent.zip" "$work/offline"
(
  cd "$work/offline/json-subfield-lineage"
  sha256sum -c SHA256SUMS
  "$work/empty/bin/python" -B tests/run_all.py --jobs 4
)
```

在 Linux 上可用上述命令。若只追某项问题，运行对应的单个沙箱测试脚本即可。回滚时将新包与旧包分目录存放，切回完整版本。不同版本分别保留各自的请求和输出目录，避免混用引擎、脚本与清单。

## 5. 后续验收优先级

1. 在隔离副本里固定任务清单、实际参数、源表列和输出范围。为有业务意义的原始问题保留独立金标，优先看误剪数与错绑，而后分别看 KEEP、PRUNE 的精确率和召回率。UNKNOWN、任务失败和漏项都计入相应漏判。
2. 观察 `consumer_gaps` 中透传、同列多函数和重复参数的实际频率。若某类透传频繁需要补证据，应增加按生产槽识别的规则，避免放宽全部消费者核验。
3. 每次调整解析器时同时保留旧反例与一个无关路径对照。让同一任务中真正无关的键继续得到明确排除结果。批次的 `SUBMITTED_TASKS_ONLY` 只代表本次输入，完整下游仍需按任务、分区与版本核对。

**部署假设。** 审查起点为可取得的工程包 v0.6.1 和配套说明 v0.6.3，使用方式为 DataAgent 在沙箱内调用。实际线上副本没有被替换，本次交付不包含生产改表、裁剪或上线操作。
