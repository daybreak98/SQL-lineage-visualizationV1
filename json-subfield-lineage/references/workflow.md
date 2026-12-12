# 清洗、独立预判与差异复核

## Agent 怎样接手清洗

普通 SQL 直接提交。平台导出、日期宏、模板符号由 Agent 在提交前处理，先取同实例编译件或实参。首次调用即可传清洗稿。程序校验其来源和内容后，直接分析所选版本。旧的逐行 CSV 等输入仍支持直接提交。

Agent 从整个原件生成 `clean.sql`，保留 SELECT、INSERT、CTAS、宏注册、过滤条件和原文位置。按实际格式填写 `manifest.json`，用文件原始字节计算 SHA-256。任务来源沿用两次调用共有的 `--source-ref`。

| mode | 清洗方式与验证 |
|---|---|
| `source_edits` | 对照同实例实参逐处替换标量或标识符，或还原全角 SQL 标点。每项含 kind、line、before、after、source，同行重复时给从零开始的 start。程序从原件重放修改，并校验完整结果 |
| `json_lines` | 每个 JSON 数组元素是一整行 SQL，程序重新解码整个数组，以 LF 拼接，与副本逐字节比较 |
| `numbered_lines` | 从 1 开始的连续行号，每行使用同一种分隔符（制表符或空格竖线空格）。只剥行号与分隔，保留全部原文换行 |
| `fenced_sql` | 单个带 SQL 或对应方言标签的 Markdown 代码块，围栏外仅有空白。只取完整代码块，保留所有换行 |
| `source_attested` | 原件残缺时从独立任务平台取同任务、版本和实例的编译 SQL。单独传 `--source-attestation receipt.json`。记录制品标识及摘要。此分析针对取得的具体实例 |
| `diagnostic` | 其他候选清洗方式可以送引擎诊断。运行 `--engine-only`，只读 `candidate-only.json`。核对原件或补到可信制品后再向原任务签发结论 |

格式还原的最小清洗凭据如下。哈希由 Agent 针对本次实际文件计算。

```json
{"mode":"json_lines","source_ref":"task-42/v7","dialect":"hive","raw_sha256":"原件的64位十六进制摘要","clean_sha256":"副本的64位十六进制摘要"}
```

来源核验模式另需 `task_id/version/instance_id/artifact_ref`。从平台取得的独立收据包含同一组值、相同 `source_ref`、`kind="scheduler_compiled_sql"` 与 `sha256`。Agent 保存实际工具结果及其稳定出处，程序校验关联字段。可信度取决于收据实际来源；Agent 自己写一份“平台收据”不构成取证。

```bash
python3 scripts/review.py --prepare-only --sql exported.json --table db.events --dialect hive \
  --source-ref 'task-42/v7' --agent-clean clean.sql --clean-manifest manifest.json \
  --out-dir outputs/clean-checked
```

第二步带预判文件运行时保留相同输入、清洗和范围参数。任一任务有多个真正独立的导出子任务时，先用 preflight.json 确认 task_ranges，再使用自动拆出的各任务文件。原 CLI 可一次展示多个任务的原始行号和各自三态。

例如原文第二行有 `WHERE ds='@day@'`。在清洗凭据中设 `mode: source_edits`，并附 `edits: [{"line":2,"before":"@day@","after":"20261130","kind":"scalar","source":"实例 42 参数 day"}]`。全角逗号的对应项用 `kind: punctuation`、`before: ，`、`after: ,`。替换依据来自 Agent 查到的参数或导出格式。

## 整段失败或基线漏键时怎样局部复核

单任务预检 FAIL 会保留退出码 3，同时在可定位原件时生成请求。将请求复制成 `follow-up.json`，填入 claims，再以相同源表、方言、原件和候选范围重跑。已有首次预判时可以同时传 `--assessment agent.json`。

```bash
python3 scripts/review.py --sql task.sql --table db.events --dialect hive \
  --source-ref 'task-42/v7' --follow-up follow-up.json --out-dir outputs/follow-up
```

例如导出文件第 1 行是已核对的包装标记 `@export@`，第 2 行是下面的 SELECT。Agent 追到输出 flag 后，可填写一项。

```json
{"column":"payload","path":"$.flag","prediction":"KEEP","reason":"flag 是该任务的输出列","evidence":[
  {"line":2,"snippet":"SELECT get_json_object(t.payload,'$.flag') AS flag FROM db.events t","probe_sql":true,
   "basis":"output_or_control","source":"task-42/v7 的输出 flag，第 2 行"}]}
```

同一例中，核实另一个候选 `$.unused` 时，预测填 PRUNE，同一 SELECT 的 basis 改为 `all_consumers`，并在 evidence 中补 `{"line":1,"snippet":"@export@","context_only":true,"source":"该版本导出格式说明"}`。多个产出或过滤条件可放入同一探查 SQL，也可分别提供各自的原文片段。程序联合核对覆盖范围，遗漏的 WHERE 会留下待查项。

复杂函数可用同版实现还原。原文 evidence 锚定函数调用，`probe_sql` 填实际替换表达式后的完整 SELECT，source 指向生效的函数实现。其余 SQL 原样保留时，程序可核实整个任务的消费范围。

已有同版函数源码或实例材料时，还可在证据项加 `"verifier":"sqlglot"`。程序检查探查 SQL 中目标表与源列的真实绑定，并保存局部引擎状态。路径用途和任务范围由 Agent 用 basis、source 给出。两部分合并定案后，报告标记 AGENT_EVIDENCE，comparison.json 中的 verification 为 LOCAL_BINDING。相同探查 SQL 的多个键会合并为一次调用。

## Agent 如何独立判断

先读 `analysis.sql`、用户指定项及当前版本的可信元数据。此时没有 observed.json。可用 SQLGlot 定位原文取键，沿输出与筛行条件判断。将 prepare 产生的请求文件复制为 `agent.json`，保留任务、源表、方言、范围、上下文及 SQL 摘要。只填写 claims。例：若 SQL 第 1 行确实含以下片段，可填写：

```json
{
  "column":"payload",
  "path":"$.flag",
  "prediction":"KEEP",
  "reason":"该键参与 WHERE 的筛行条件",
  "evidence":[{"line":1,"snippet":"get_json_object(t.payload,'$.flag')"}]
}
```

每个 claim 都要有可在指定行找到的原文片段。证据行属于 `analysis.sql`。只看到中间层取键或输入黑盒函数时，先记录已知的读点，预测可填 UNKNOWN。用户明确给了未使用候选时，先检查根输出、行条件和整列使用，再提出 PRUNE 预判。来源与存在性另行说明。

## 哪些键需要复跑

程序先验证和冻结 `agent.json`，再生成 `observed.json`。按同任务、同源列和同路径比较。核验记录同时保存引擎初判及经过原文、模板、覆盖检查后的状态。双方都有且检查后仍一致的确定项引用基线。双方均为 UNKNOWN、状态不同、只有一边发现、证据检查降级或另有来源的候选按列复判，结果写入 `explicit-*.json`。每条 Agent 预判连同理由、原文证据和引擎文件索引写入 `comparison.json`。

| 核验结果 | 报告写法 |
|---|---|
| 同范围的确定引擎结果与 Agent 预判一致 | 证实该逐键结论 |
| 同范围的确定引擎结果与 Agent 预判相反 | 默认采用原任务引擎复判。同版函数实现仅替换相应调用并重跑完整 SQL 时，保留原有 KEEP 及整列依赖的保护，并核对两次结果 |
| 引擎明确返回 UNKNOWN，Agent 有同版实证，排除时已覆盖全部相关位置 | 采用 Agent 的 KEEP 或 PRUNE，证据区标记 AGENT_EVIDENCE，保留原引擎记录 |
| 原文消费已定位且局部引擎复核通过 | 采用 LOCAL_VERIFIED。local-probes.json 记录探查 SQL、逐键原始结果索引及原任务范围依据 |
| 引擎自身的确定结论冲突，或两方均缺实证 | 最终 UNKNOWN，记录冲突或仍需取得的材料 |
| Agent 漏项或原先为 UNKNOWN，机器查出了确定结论 | 展示引擎结论，注明 Agent 没有确定预判 |

判断针对当前任务该键的保留或可剪结论。物理路径、函数内部行为及数据存在性各自核证。原文中已绑定的 `json_path` 路径作为函数实参展示。负下标保留原拼写并登记待核语义。报告先给合并后的结论，Agent 预判与引擎结果的对应关系放在下方。


## 用独立材料定案

在冻结的 claim 中，`reason` 写做出判断的推理，`evidence` 标注真实位置。对于引擎原生覆盖以外的函数或运算，已经追通的 KEEP 或已经排除全部消费者的 PRUNE 可以采用 Agent 实证。以 `SELECT feature(t.j) AS flag FROM db.t t` 为例，假设已经核对当前登记版本的实现只有一条取 a 的逻辑：

```json
{"column":"j","path":"$.a","prediction":"KEEP","reason":"feature 从实参 j 取 a，返回到最终列 flag。","evidence":[{"line":1,"snippet":"feature(t.j)","basis":"output_or_control","source":"实际函数制品/版本/源码位置"}]}
```

同一任务评审其他键 b，如果这个调用是该列的唯一消费者，并已核对实现的所有分支，可预测 PRUNE，填写 `basis: all_consumers`，注明完整检查范围。普通行号和片段记录局部读点。basis 表示 Agent 已完成对应核验，source 应能打开实际材料。

冻结以后取得材料，可在 `--checks` 数组增加一项，填写 `bucket: 已取得`、`context_sha256`（来自本次请求）、`column`、`path`、`line`、`decision`、`basis`、`source` 和 `finding`。程序匹配原文、列、键和任务范围；普通日志仍可只提供 bucket、source、finding。已复核的确定引擎证据优先；同范围独立材料互相冲突时保留冲突。

## 多个消费者与同一行内的重复位置

对 `SELECT f(t.j), g(t.j) FROM db.t t` 排除 `$.b` 时，两处实参要分别对应到同版本的实现。逐个记录 `snippet`、行号、`basis=all_consumers` 与 `source`。如果同一行有两个完全相同的调用，用 `start` 区分片段起点。对于 `f(t.j,t.j)`，另用 `consumer_start` 指明要核对的实参起点。偏移按分析 SQL 的 Unicode 字符计数，从 0 开始。用 checks.json 对接同一行的多条证据时，填与片段一致的 `start`。

当 `consumer_gaps` 指向 CTE 透传列或另一处取键时，补上该位置如何进入最终计算的依据。仅有函数版本时，可提供保留其他语句、过滤、连接和消费位置的整段替换复核。完整函数实现仍由调用方核实。引擎输出缺失、未知列顺序或语义未确认的数组下标需先恢复其证据。

`difference-plan.json` 中 `by_column` 记录差异，`explicit_checks` 记录实际发起复核的路径。两次 UNKNOWN 仍算原始一致，但该键也会进入显式复核。
