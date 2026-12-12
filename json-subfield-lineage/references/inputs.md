# 输入、取证与运行产物

## 定位任务

| 用户输入 | Agent 优先动作 |
|---|---|
| SQL 原文或文件 | 完整保留原件，核对读取表、产出语句和实际方言。合成样例直接在本地分析 |
| 调度任务链接、scriptId / nodeId / dagId | 依据当前 DataAgent 暴露的参数签名解析任务，使用 `getIdpTaskConfigInfo` 等同权限入口读取代码、方言、版本。另有指定实例时取该实例参数或编译 SQL。查不到之处按实际情况登记 |
| 产出表名，询问如何产出 | 用 `getHiveProductTaskTool` 等查生产任务，保留每个匹配任务。对其 SQL 中实际读取的源表逐个运行 |
| 源表名，询问该表自身的键能否剪 | 用 `getHiveLineageTreeTool` 等找到消费关系，定位真实下游任务及代码。逐任务分析，报告已覆盖及尚缺的消费者 |
| 表结构或键名归属影响判断 | 使用 `getHiveTableMetaTool` / `entityDetail` 等取有来源的版本化字段清单。样例只作候选，保留取样范围 |

查任务、渲染和 JAR 的入口随部署环境而异。对照当前工具签名使用实际可用入口。已有 SQL 时避免重复查询。默认做当前任务全产出评审；缩小为特定输出时需另核对保护范围，以免把其他产出消费算到选中槽上。

## 参数

`scripts/review.py` 从所在目录定位引擎，支持空格路径。使用新目录或空目录。默认先准备输入，逐键报告使用 --assessment；仅引擎诊断使用 --engine-only。用户点名列后，报告仍展示同列已发现的相关项，指定项单独保留。

| 参数 | 含义 |
|---|---|
| `--sql --table --dialect --out-dir` | 必填。方言为 hive 或 spark。源表应与 SQL 使用的名称匹配 |
| `--tables db.a,db.b` | 替代 --table。每表独立评审，产物按 tables.json 和 index.md 导航。多表候选和多表预判文件的顶层键为源表名。 |
| `--column --path` | 限定单列，路径以 `$` 开头，允许重复 `--path`。多列各有不同清单时按下条传 |
| `--candidates --candidate-ref` | 额外候选文件如 `{"payload":["$.a","$.b"]}`，加文件来源/版本。它们属于该源列的待查候选 |
| `--schema --schema-ref` | 可信表列快照如 `{"db.events":{"columns":["id","payload"],"complete":true,"version":"v7","evidence":"元数据快照 37"}}`。其中可选 `json_paths` 仅导出显式候选。当前封装只报本轮实际覆盖的路径 |
| `--source-ref` | 任务号、版本、运行实例或用户输入来源。原件与编译结果同时具备时还应使用下条 |
| `--original-sql --transform-ref` | 和 `--sql` 配套，--original-sql 指向原件，--sql 指向实际用于分析的 SQL。正式双向复核需独立制品记录 --source-attestation，或直接将可信编译件作为唯一输入。格式还原优先走 --agent-clean。保留原始/分析字节和哈希 |
| `--params --params-ref` | 实例参数映射的文件路径或内联 JSON，如 `{"${col}":"payload","{{ ds }}":"2026-11-30"}`。保留键的空格和原写法，`--sql` 传原模板。只替换占满一个单引号字面量或反引号标识符的参数。程序校验位置与值的字符范围并保存 analysis.sql。含条件块、拼接、转义或未取得实参时，直接取实际编译 SQL |
| `--udf-sql --udf-ref` | 可信的同版本 Hive 临时 SQL 宏及注册来源。为保护原生函数身份，当前封装对含函数或宏注册/变更的脚本拒绝叠加外置宏，仍可不带宏按原件分析 |
| `--checks` | Agent 实际取证日志。已取得的同范围材料可以支持逐键判定，格式见 workflow.md |
| `--assessment / --follow-up` | 两者均沿用 assessment-request.json 的身份字段与 claims。前者存首次预判，后者存基线后的补查，可单独或同时提交。证据项可带 probe_sql，示例见 workflow.md |

含实际编译产物的一次运行：

```bash
python3 scripts/review.py --original-sql template.sql --sql compiled.sql \
  --source-ref 'task-42 v7 / instance-16' --transform-ref 'instance-16 compiled.sql' \
  --table db.events --column payload --path '$.a' --dialect spark \
  --source-attestation scheduler-receipt.json --prepare-only --out-dir outputs/instance-16
```

取证日志格式示例：

```json
[
  {"bucket":"B","column":"payload","path":"$.a","source":"本次任务的函数注册 DDL 第 6 行","finding":"取得类名和 SNAPSHOT 路径，缺当次 JAR 哈希","next":"从该实例的制品记录取哈希，再核对源码版本"}
]
```

`source` 写实际材料定位或已查询渠道，`finding` 写查明的事实或实际失败，`next` 写下一步，已闭合可留空。取证桶还支持 A、C 和“已取得”。通过程序绑定外层 SQL 的调用位置，引用真正使用的文件/版本。请在本次输出旁保存可共享的原始取证材料，并用相对路径或稳定来源 ID 引用。

## 从报告回到原始证据

1. 在 `agent-review.json` 找条目的 `id`，查看 `engine_status`、`status`、`reason`。
2. 用 `run` 和 `index` 定位原始 JSON 的 `columns[列].entries[index]`。`occurrence_ids` 对应 `scan.json` 的原文发生点，包括字符位置、所在语句、查询块、原文实参、源列与绑定来源。SQLGlot 独立绑定的条目为待引擎复核的 SQL 命名关系。
   显式 `UNION ALL` 的 `union_branch` 从外向内记录各层分支。自定义取键函数的 `written_path_uses` 保存原文参数及调用位置。其函数语义由同版本实现取证。
3. `provenance.json` 保存每次 CLI 调用的参数、退出码、输入文件和来源。重放原 CLI 时以此次输出目录为工作目录，用工程包里的 `scripts/cli/run.py` 及对应 `argv`。
4. 如需核对报告里的行，默认打开原件。以 analysis.sql 定位分析行，preflight.json 的 source_line_map 与逐条 original_line 给出已核实的原件行。独立编译件没有原模板映射时该值为空。
5. 在 `column-facts.json` 核对整列依赖与函数实参。该文件同时保留那些零个逐键候选的源列。


## 运算链与批量验收

`$.pack::split("[|]")[4]::json.biz` 表示提取 pack，用指定分隔表达式切分，取从零计数的第 4 段，再读取 biz。原始 JSON 上依赖的键是 pack。静态分段、再次解析及普通 JSON 数组分别保留其写法。大小写和不同业务键名按原文记录。

批量金标为 JSON 数组，例如 `[{"sql":"job.sql","column":"j","path":"$.a","status":"KEEP"}]`。sql 填相对 --sql-dir 的路径。执行 `python3 scripts/batch_check.py --sql-dir etl --table db.t --dialect hive --gold gold.json --out-dir out`。输出在 summary.json。precision_on_labeled 的分母为已标注样本中被判为该类的数量。需要人工评估自动发现的额外键时，先补充相应金标。

批量回放实例参数时可传 `--params-by-task actual.json`，例如 `{"job.sql":{"source":"调度实例/42","values":{"{{ ds_nodash }}":"20261129"}}}`。键名相对输入根目录。若金标提供原文件的 `sha256`，版本不符记入 VERSION_MISMATCH。Spark 分隔符含转义时，`::split_sql(...)` 保存带引号的原 SQL 字面量。

批量评估 Agent 合并结果时，从该任务的 assessment-request.json 复制请求并填写 claims。对 `etl/jobs/a.sql`，将文件放在 `claims/jobs/a.sql.json`，重跑相同批次时加 `--assessments-dir claims` 或 `--follow-ups-dir claims`。每个任务的 review_mode 标明实际用了哪些流程，汇总按正式逐键结论评分。

## 0.6.5 状态与候选清单

- `sql_sha256` 绑定本次分析 SQL，`context_sha256` 绑定整次复核请求。每轮 `input_sha256` 另行绑定引擎实际接收的 SQL、方言、表、列、路径、表结构、宏和分析开关。按 `runs[].file` 找到对应的 JSON，再核对同名摘要。自动发现和点名复核的输入范围不同，两轮的摘要通常不同。
- 逐键出现 `ENGINE_DECISION_CONFLICT` 时保留两轮结论并标为 UNKNOWN。诊断见 `baseline_status`、`baseline_run`、`baseline_index` 以及 `engine_status`、`run`、`index`。点名源表未在 SQL 中找到时看 `review_health` 和 `gaps`。
- 补查已接收的键见 `supplement.accepted_keys`，这些键的金标取补查轮次的 `context_sha256`。计分中 FAILED 表示对应任务失败，UNVERIFIED_PRUNE 表示该轮降级且可剪结论缺少完整依据。两者均计入金标分母，未命中项保存在 `misses`。

- `preflight_health` 仅描述输入预检。`engine_health` 汇总各轮执行。`review_health` 描述本轮请求的交付状态。整段预检失败但所有请求均由局部核验恢复时，交付可为 OK，并附 `local_recovery=true`。任一运行的 `errors` 非空时，脚本以 2 退出并保留可读的报告。预检阻断仍为 3。语义 UNKNOWN 单独计数。
- `known_keys.json` 是首轮清单，回放时沿用原候选和 `summary.json` 中的 `candidate_ref`。`effective_keys.json` 收录本次全部任务实际发现的键。补查输入和输出保存在 `task-####-delta.json` 与 `task-####-supplement/`。`coverage.json` 按键标明各任务的判断及 MISSING。已提交任务中任一条确定 KEEP 优先，逐任务均明确排除且对应轮次健康才汇总 PRUNE。任务范围仍由调用者核实。
- 参数实例的金标推荐保存对应任务的 `instance_sha256`，也可使用完整 `context_sha256` 或生效 `sql_sha256` 与 `params_ref`。仅有原模板摘要会记 INSTANCE_UNVERIFIED。摘要或实例来源有冲突时记 VERSION_MISMATCH。
- 直接调用 cli/run.py 时，`--require-complete-inventory` 要求调用方给出真实 `version` 和 `evidence` 等目录信息。`--all-keys` 可叠加点名项，额外观察项仍按自动发现的规则判定。
