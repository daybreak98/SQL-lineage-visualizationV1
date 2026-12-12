---
name: json-subfield-lineage
description: 分析 Hive 或 Spark ETL 的 JSON 亚字段血缘和可裁剪性。适用于 SQL、归档文件、任务号或表名，涵盖取键位置、整列透传、动态键、正则 KV 和漏检复核。Agent 独立发现候选，调用随包引擎、模块或 SQLGlot 局部取证，按证据给每个路径一个结论。
allowed-tools: read_file,write_file,edit_file,glob_search,grep_search,shell,ToolSearch,getHiveTableMetaTool,getHiveProductTaskTool,getIdpTaskConfigInfo,getHiveTableSampleDataTool,entityDetail,getHiveLineageTreeTool,read_skill,recallKnowledge,kb_cli,upsertPlan,updatePlanTodo
metadata:
  version: "0.6.5"
  engine_package: "0.6.5"
  cli_release: "2026-12-13"
  sqlglot: "30.31.0"
---

# JSON 亚字段血缘与剪枝分析

逐键判断删除该路径是否可能改变指定任务的输出值或入选的行。先限定任务版本、真实源表列和保护产出。正文按源表列和评审范围逐键列示。Agent 和引擎分别发现候选，取并集。有分歧时，只复核可能改变结论的那一段。证据支持哪一方就采用哪一方。全程只读生产代码、元数据和已获准的数据。

### v0.6.5 复核时先看这五项

- 升级后重新 prepare。候选的内容和来源、实例、表结构、包版本都参与本次请求指纹。旧的报告保留作对照。
- `basis=all_consumers` 的排除依据逐个绑定消费位置。不同函数各写一条可回查的证据。同一片段重复时用 `start`，同一调用中相同源列有多个实参时用 `consumer_start` 区分参数在 analysis.sql 中从零起算的字符偏移。看 `consumer_gaps` 补齐指向的调用或透传位置，或按同版函数做完整表达式复核。保留原有 KEEP 和整列依赖的冲突提示。
- 读取 `review_health`、`runs[].errors` 和缺项清单。预检、实际执行、交付状态分开记录。退出 2 时先定位失败的列与路径。已核实的 KEEP 继续使用，受影响的 PRUNE 暂留待核。显式查询失败优先恢复实际输入和执行环境。
- 逐轮核对 `input_sha256`。首轮、点名复核和局部复核各有自己的输入范围，分别与对应引擎文件对照。碰到 `ENGINE_DECISION_CONFLICT`，按 `baseline_run`、`baseline_index` 与 `run`、`index` 查同一个键的两份证据。局部 SQL 要保留外层消费和排序、限行条件，`context_only` 仅用于有出处的独立导出标记。
- 批量评审保留 `known_keys.json`。用 `effective_keys.json` 和 `coverage.json` 检查补查覆盖情况。结果限本批提交的任务，先同真实下游清单核对。采用参数回放的金标要绑定实例，详见 references/inputs.md。

## 1. 先定范围，准备单任务 SQL

- SQL 用完整原文，任务号取对应版本。“产出表用了哪些上游键”查生产任务，“表自身哪些键可剪”查下游消费任务。记录任务版本或实例、方言、源表列和保护产出。仅给源表就查全部相关列。跨任务有一条可达 KEEP 即保留，所有目标任务均排除影响才能汇总为 PRUNE。路由及元数据格式见工程包 `references/inputs.md`。
- 常规 SQL、导出包装、CTE 和 JOIN 直接走引擎。平台归档按 dagId、版本和任务边界拆分，保留原文行号映射、生效的 USE/SET、函数注册、过滤及全部写入。无 INSERT 时检查最终 SELECT。
- **模板取实例值。** 遇 `{{ ds_nodash - 30 }}`、`{{ hour }}` 或 FreeMarker，优先从 `getIdpTaskConfigInfo` 等入口取同实例编译 SQL；也可据真实参数、业务日期、时区和平台规则回放。参数独占单引号字面量或反引号标识符时用 `--params … --params-ref …`。模板配编译件用 `--original-sql`、`--transform-ref`、`--source-attestation`。见工程包 `references/workflow.md`。
- 首轮即可传 `--sql 原件 --agent-clean clean.sql --clean-manifest manifest.json`。按出处修复标量、标识符或等价标点时用 `mode="source_edits"`，填写 `source_ref/raw_sha256/clean_sha256`，逐项记 `line/before/after/kind/source`；kind 取 `scalar/identifier/punctuation`，同行重复原值加零起算的字符偏移 `start`。程序重放并核对整份 SQL 字节。
- 调度快照中的 `${table}` 可与同版任务配置 `outputResourceList.resourceValue`、实际写入位置逐一核对；多产出时按写入槽映射。`<#assign>`、库名路由和日期偏移优先采用同实例编译结果。若出现缺 SELECT/FROM、`PARTITIONED ON` 被解析成不透明命令、`brickhouse.*` 或列 COMMENT 混入导出行，先核对同版原件。修复语句结构使用可信编译件或可定位的完整查询；手工猜补只供诊断。复核可剪时覆盖原任务全部写入、分区表达式和筛行条件。
- 按表、路径、分支和分区圈定宏或坏语句的影响。普通注释、维护参数单独记录。若各分区都用同一源列固定键筛行，先定该键，日期另查。坏语句取同版原件或隔离完整语句、继承其上下文。局部可证的 KEEP 先交付，PRUNE 须检查损坏部分是否消费同列。

## 2. 双方各自发现，分歧和待确认项进入复核

解压配套工程包，进入含 `scripts/review.py` 的目录（v0.6.5 为 `json-subfield-lineage/`）。下文的 `scripts/`、`references/` 都相对此目录。使用 Python 3.9+，单任务和批跑均可用新目录或预建空目录。复跑已有结果时换目录，并沿用原 `--source-ref`。单任务直接运行 `scripts/review.py` 默认只准备输入；加 `--engine-only` 可查看引擎诊断。

```bash
python3 scripts/review.py --prepare-only --sql task.sql --dialect hive --table db.events \
  --column payload --source-ref 'task-42/v7' --out-dir outputs/prepare
```

1. 读 `preflight.json` 和 `analysis.sql`，结合点名项及可信目录，在看引擎逐键结果前独立预判。遍历全部写入、CTE、UNION、JOIN/WHERE、聚合、窗口、排序和 LATERAL VIEW，追读点所在实例、生产槽及最终用途。PARTIAL 圈定受影响语句。FAIL（退出 3）时，若 `local_review_available=true` 且有请求文件，转第 3 节；否则检查任务边界、拆出的 `tasks/`、清洗凭据或同版原件后重试。
   - **冻结前扫两遍。** 第一遍沿 SQL 作用域找真实调用，第二遍按 CASE 分支、UNION 分支、重复投影组核同族键。可用 `rg -n -i '_session_id|_page_index|_show_index' outputs/prepare/analysis.sql` 找位置，模式按原文调整；回到 AST 排除注释、输出别名，核对大小写、真实源列和每组缺项。另沿嵌套函数与 CTE 别名回查，分别登记载体键和解码后的子键。遇反射/UDF、跨层裸列或 LATERAL VIEW 时，对照第 3 节的四项漏报检查；基线出现残缺路径时也按该节补查。
   - **预判即用操作链写法。** JSON 一次取路径写 `$.a.b`，先取 a 再解析取 b 写 `$.a::json.b`。固定切分示例为 `$.p::split("[|]")[4]::json.q`；按实际分隔符、索引和方言保留 `::split` 或 `::split_sql` 表示，补查时沿用基线的精确拼写。保留路径大小写和原 SQL。
2. 复制 `assessment-request.json` 为 `agent.json`，保留指纹，只填 `claims`。每个键填 `column/path/prediction/reason/evidence`。证据定位到 `analysis.sql`（行号从 1 起，同行重复片段用从 0 起算的字符偏移 `start`），涵盖真实调用、消费者或源表输入。其他任务的读点只供本任务选候选。CLI 默认保护全部产出；指定单槽时另核其值及行条件。
3. 用同一输入、实例、方言和范围运行双向评审。两步均带上实际使用的候选、参数和元数据选项。已取得的独立依据可在预判证据中填 `basis`、`source`。冻结后取得实物材料可用 `--checks checks.json`。新增的键或修正的判断走下一步的 `--follow-up`。若更换任务来源、SQL、候选附件、点名路径、schema、参数或方言，重新 prepare 并使用新请求指纹。

```bash
python3 scripts/review.py --sql task.sql --dialect hive --table db.events \
  --column payload --source-ref 'task-42/v7' --assessment agent.json --out-dir outputs/verified
```

4. 汇总 Agent、`observed.json`、`scan.json`、`column-facts.json` 与有出处的候选。检查引擎独有项、`json_tuple` 多键及 UNION 后半段。对齐源表列、路径及保护范围。一致且确定的项直接采用，双方均为 UNKNOWN 的键会再次点名核验；单方发现、标签冲突、降级和整列结果按源列集中复核。零键或待确认时查 `report.md`、扫描的 `errors/coverage_notes` 及整列事实，用真实取键、字段说明或版本化表结构核实 JSON 源列，再以 `--column` 重跑。可复用解析树、同版函数资料及 `--schema … --schema-ref …`。
5. **基线后才发现或改判的键**写入请求副本 `follow-up.json` 的 `claims`。原样保留指纹、列、路径范围和候选附件，用新目录重跑。`--assessment` 仍传首次盲判；同键采用最新主张复核，两次判断分别留存。只有事后材料时可单传 `--follow-up`。

```bash
python3 scripts/review.py --sql task.sql --dialect hive --table db.events \
  --column payload --source-ref 'task-42/v7' --assessment agent.json \
  --follow-up follow-up.json --out-dir outputs/rechecked
```

## 3. Agent 可以选最短的局部验证路径

| 要查的事实 | 当前包可直接调用 |
|---|---|
| 引擎漏了某个已知键 | 在完整任务上用 `scripts/review.py` 的 `--column payload --path '$.k'`。多键用 `--candidates keys.json --candidate-ref 来源`，文件形如 `{"payload":["$.a","$.b"]}`。保留独立预判。只需查原始引擎时用 `scripts/cli/run.py --sql task.sql --dialect hive --table db.events --column payload --path '$.k'` |
| 只想核准源列、读点或整列透传 | `scan_sql.scan(sql, dialect, table, schemas=None, review_columns={col})` 给出 occurrences 和 source_anchors。`column_facts.column_facts(sql, dialect, table, schemas=None)` 查整列消费者。`app.services.subfield.analyze_subfields` 可查 uses 和 mappings。空列表触发原文 AST 检查 |
| 引擎没识别语义，或给出相反结论 | 用随包 SQLGlot 按原方言解析相同 SQL，核验实际参数、关系实例、CTE/UNION 槽位、守卫和消费者。能在完整语句定位就直接定位。提取片段时保留它依赖的别名、列、分支、过滤和写入映射，记录原文位置及适用范围。片段只证明保留下来的事实 |

将 `probe_sql` 写入 claim 的 `evidence[]`。`true` 复用可独立解析的原文查询。下例假设第 2 行恰是所引 SQL。提交时换成实际行号、SQL 和来源，放入请求副本的 `claims`。

```json
{
  "column": "payload",
  "path": "$.k",
  "prediction": "KEEP",
  "reason": "源列 payload 的 k 直接写入最终输出 k。",
  "evidence": [{
    "line": 2,
    "snippet": "SELECT get_json_object(t.payload,'$.k') AS k FROM db.events t",
    "probe_sql": true,
    "basis": "output_or_control",
    "source": "task-42/v7 的 analysis.sql 第 2 行，输出槽 k"
  }]
}
```

- **原文重放**默认 `verifier="engine"`。保留 CTE 外层引用、分支、WHERE、JOIN 和写入；同段多键一次重放。KEEP 核实一处可达消费，PRUNE 用 `all_consumers` 覆盖全部相关消费者。对已核实的单个导出标记，可附 `line/snippet/context_only=true/source` 证据；其余 SQL 和模板控制均纳入覆盖检查。
- **同版函数重放**将完整 SQL 填入 `probe_sql`，用 `snippet` 锚定不透明调用。按同版实现只替换该处表达式，保留其余原文并注明出处。程序检查改写范围；独立短查询验证的局部事实仍须接回原任务消费者。
- **白名单外语义**可用 `verifier="sqlglot"`。局部引擎有明确 UNKNOWN 条目时，分别核实源列绑定、实际函数语义和消费位置；原文、可重放断言或同版实现写入 `source`。采纳后标 `AGENT_EVIDENCE`，`local-probes.json` 的 `sql_file/run/index` 可追到探查 SQL 和机器结果。

下例在工程包目录运行，核验同一源列的正则读点。按任务替换表列、模式和方言，再沿读点追到受保护的消费者。

```python
import sys
from pathlib import Path

scripts = Path("scripts").resolve()
sys.path[:0] = [str(p) for p in (scripts, scripts / "cli", scripts / "cli/vendor", scripts / "cli/engine")]
import sqlglot
from sqlglot import exp
from scan_sql import scan

sql = Path("outputs/prepare/analysis.sql").read_text(encoding="utf-8")
dialect, table, col = "hive", "db.events", "payload"  # 换成本任务范围
pattern = "(?:^|&)violation_id=([0-9]+)"
anchors = scan(sql, dialect, table, review_columns={col})["source_anchors"]
spans = {(a["start"], a["end"]) for a in anchors if a["column"] == col}
matches = []
for stmt in sqlglot.parse(sql, read=dialect):
    if stmt is None:
        continue
    for node in stmt.find_all(exp.RegexpExtract):
        arg, regex, group = (node.args.get(k) for k in ("this", "expression", "group"))
        if not (isinstance(arg, exp.Column) and arg.table and isinstance(regex, exp.Literal) and regex.is_string):
            continue
        span = (arg.parts[0].meta["start"], arg.parts[-1].meta["end"] + 1)
        if span in spans and regex.this == pattern and isinstance(group, exp.Literal) and group.this == "1":
            matches.append((node.meta.get("line"), span, node.sql(dialect=dialect)))
assert matches, "该固定键读点未按此断言复现。回查原文绑定、模式或函数实现"
print(matches)
```

用 `node.args` 读 SQLGlot 30.31 参数。遍历 INSERT、CTAS 和 SELECT 整树，按 `JSONPath` 的 root、key、下标解析。核实同名函数注册、引用实例和生产槽；显式 UNION ALL 按位置查各分支。`named_struct('a', expr)` 的 a 是构造键，沿 expr 追源。探针保留 SQL 摘要、原文位置、命令、预期与实测；简单项直接引原文，失败仅重查相应环节。

### 四项漏报检查

仅对命中的 SQL 做以下检查。先按源表列、读点和路径对照 `scan.json` 与最终 `agent-review.json`：缺候选就补发现，已发现但为 UNKNOWN 就补消费证据，已准确判定的项直接复用。预判前从原文发现的键写入 `--assessment`；看过基线后发现的漏项、错项写入 `--follow-up`，保留原始机器行与修正依据。

| 原文或报告信号 | Agent 动作与定案依据 |
|---|---|
| **反射 / Java UDF 实参含取键** | 进入 `reflect`、`java_method` 的第 3 个及后续实参，或自定义 UDF 的表达式实参，递归找内层取键。在随包 SQLGlot 上可对实参子树用 `find_all(exp.JSONExtractScalar)` 找内建调用，再核实源列、路径和分支。嵌套 NVL/COALESCE 的每个回退键都登记，如 `serverExpTag`、`server_exp_tag`、`sever_exp_tag`。取键行可证实读取；判 KEEP 再核实该分支可达，并有同版方法语义或独立消费说明它怎样改变受保护结果。 |
| **链式路径以裸 `::json` 结尾** | 回原文分别定位载体和下一次取键。例如独立读取 `$.extra_param`，再解析其中的 `$.anchorUserId` 时，分别核对 `$.extra_param` 与 `$.extra_param::json.anchorUserId`。对照原文确认残缺尾缀后，将原报串留在证据区，按真实路径补查、逐键判定。中间合法的 `::json`、分段操作和原文确有的重复键名都保留。仅见 `$$.` 或重复段时也先查原字面量。 |
| **内层取键，外层通过裸别名投影、分组或筛行** | 从外层消费者沿当前查询块的真实引用和输出槽反查，直到内层取键及其源表列。例：外层 `GROUP BY entry_scene` → 中间投影 → 内层 `get_json_object(page_params,'$.entry_scene') AS entry_scene`。证据分别锚定内层定义、外层使用；经过 JOIN、UNION 或别名重命名时附关键中间槽。多个输入暴露同名列时，用 schema/作用域消歧；已定位的内层读点可先交付。 |
| **LATERAL VIEW json_tuple 的键与输出别名不一致，或右括号紧贴表别名** | 对 `)element AS …` 和 `) element AS …` 均按原 token 核对源列、字面量键列表和输出列列表。按位置配对，如 `json_tuple(p,'item_id','module_name')element AS id,item_type` 的 `item_type` 源自 `$.module_name`。全部字面量键登记为候选，再沿各输出列查投影、过滤或其他实际消费。v0.6.4 的 Hive 最小对照中，两种空格写法得到相同结果；生产样例仍漏时要查上下文和具体输出槽。单个槽绑定有缺口时保留已证槽，并单列该槽的缺口。 |

## 4. 白名单外按事实定案

| 生产场景 | Agent 怎样核实并落到结论 |
|---|---|
| `regexp_extract` 读 KV | 核实源列、模式、键边界、捕获组与消费。上例只在文本起始或 `&` 后匹配 `violation_id=` 并取第 1 组；泛匹配 `(\w+)=` 只给动态形状。KV 若包在 JSON 成员里，保留层次与编码。同一逻辑键的 JSON/KV 通道可并列读点；源键 `punish_ticket_id` 和 `warnid` 即使共用同一输出别名也要分列。 |
| 整列透传、黑盒和空目录 | 绑定裸列及每跳 CTE/UNION 槽位，追到受保护的最终投影或写入。给出源列整值投影与受保护写入槽两处位置；NVL 等缺省处理注明哪一支传出原值。整段值原样输出时，记一条列级事实，该列所有已点名或有目录依据的后代路径 KEEP。只观察到中间转发时继续追消费。最终只读一个子键时可排除未被其他消费者使用的兄弟键。整值 NULL 检查、计数和未知函数入参分别判读。目录缺失则保留整列事实和已知键，勿生成虚构子键。 |
| 动态键、数组和多次解码 | 先按实际源列分开。B 列的动态访问只影响 B 的相关候选，A 列照常评审。同列已有可达的固定读点仍可定 KEEP。计算动态键时读到的其他列或路径也要纳入。对 CASE、IN、常量映射或可信维表枚举可达值并按键回填。实例样本可证某值出现，排除其他值需完整相关域或约束。枚举后仍开放的动态表达式按列记一条未决事实，附各读点行号、表达式、已知取值和剩余域，与具体键分开计数。负下标保留原拼写（如 `$.[-1].k`），并列核实 `$.[-1]`、`$[-1]` 在实际函数版本支持的拼写和数组形态，必要时在同版环境对照非空、空、短数组及 NULL；按实证说明行为。CLI 拒收的写法留在终稿和原文证据，继续核其余键。 |
| 切分后再解析（STID） | 从源列到受保护消费者依次核对载体键、分隔符、段位、再解析键。看 `scan.json` 和 `observed.json`，跨 CTE 时按投影槽接回。多个输入共用裸列名时补同版 schema。遇 `CAST`、`NVL` 包住源列、扫描为零或只给 UNKNOWN 时，先核实源类型、转换和缺省分支，再按第 3 节定向补查。 |
| 未识别调用、标准函数包装 | 对照原文列出持有目标列或其派生槽的调用，与扫描读点取差。记录函数名、行号、实参、原始路径、实际注册与去向。若 `length(nvl(取键值,''))` 写入结果，核准内建函数及可达分支，能举出删键会改变长度的有效输入，即可给 KEEP；即便别处还有黑盒也采用该证据。唯一非字面量实参或布尔返回仅用于定位；需查同版契约或实现说明它如何影响结果。 |
| Hive SQL 宏、视图、Java UDF | 获取同版本定义、注册、实参与返回/筛行位置。视图先分析同版定义，再按调用点和输出槽接回当前任务。真实 Hive SQL 宏可传 `--udf-sql … --udf-ref …`。Java UDF 按生效注册、类和重载定位当次 JAR，以制品哈希、同版源码或有版本的函数契约核对相关分支，再用引擎验证外层调用。已覆盖该函数所有相关分支时，也可为其他显式候选签发 PRUNE。 |

## 5. 分歧裁决和一份报告

- **先核实是否同一项。** v0.6.5 按 `column/path` 文本比对。在 Agent 终稿中，仅当两种写法指向同一次读取（同源列、作用域、原文位置和操作链），或经独立材料证实表示同一逻辑键时，才合为一行，附双方原名、读点和通道。源表不同、键名大小写不同、二次解码与直接嵌套、切分段位与数组下标分别保留。若要跨表示认定同一物理成员，核实该版本实际输入为原生对象；编码字符串保留解码边界。已证实同键时，一处真实可达消费即可 KEEP；PRUNE 要覆盖其余所有读点。

- **KEEP（本范围不可裁剪）** 需一条可达的同源证据，表明该键可能改变受保护的输出值、行集、分组、顺序或窗口结果。原值作为受保护输出也满足。用 `basis=output_or_control`，写明输出槽或控制条件。反证该判断须驳倒它的实质依据，例如命中其他表列、仅属未引用 CTE 或不可达分支。一个仍然有效的使用点足以保留。若引擎的 KEEP 依据是“路径可能重叠”，报告保留该理由，并区分已定位的精确读点。
- **PRUNE（本范围可裁剪）** 沿目标列的全部相关消费者和受保护产出核对，包括整值透传及决定行集的条件。若均与该键无关，用 `basis=all_consumers`，注明覆盖的写入、分支及所查材料。一个真实可达的反例就改判 KEEP。目录缺这条键、片段里搜不到、引擎两次零命中，均只作为排查线索。
- **引擎漏项或给出相反标签时**，先用同表、列、任务与保护范围定向核验。局部引擎给出可采纳的确定结果时，机器可记为 `LOCAL_VERIFIED`。原文不透明调用已绑定、只替换该表达式且完整重放得到具体相反结果时，机器也可据此改判。SQLGlot 只核到绑定，另有材料支持语义时，可记为 `AGENT_EVIDENCE`。逐键核对 `comparison.json` 的 `engine_status/final_status/verdict` 与 `local_refs`。
- **机器仍记 `UNRESOLVED` 时**，分别核对基线、点名复核与新材料指向的源列、读点、可达性。采用有实证且同范围无有效反证的判断，包括引擎独有的读点。例如恒假分支是唯一消费者时可定 PRUNE。预检失败和超时记入证据。确有缺口会翻转结论时给 UNKNOWN，写明哪个键、缺口怎样影响判断、到哪里补哪份材料。未知具体键记入列级覆盖缺口。
- **登记实物材料。** `--checks` 接收数组。逐键项填 `bucket="已取得"`、请求里的 `context_sha256`、相同的 `column/path/line`、`decision`、`basis`、真实 `source` 和 `finding`。重放证据不足时，补一份确实独立取得的材料。待补项按实际情况填桶：A 是 Agent 有渠道可查，B 是已经查过仍缺材料，C 是需要用户提供材料或授权。同一渠道连续两次同类失败时，换有依据的入口或记录具体缺口。列事实与尚未解析为具体键的动态表达式另存为证据。
- **给用户的正文**按“源表列／路径（或单独的列级事实）／唯一最终判断／一句理由”输出，计数按最终逐键项重算。同一键多处消费合并列出证据，不重复计数。在摘要写“具体候选 C 个，已定 D 个（KEEP / PRUNE），待查 C−D 个”，有待查项就列明其键及原因。C 取双方发现、用户点名和可信目录中本范围的具体键并集；D 只含其中已定的键。对照逐行终态核数，将差集拆成显式 UNKNOWN 和仍缺结果的键。C 非零时判定可用率为 D/C；C 为零写“无具体候选”，交代已查范围。整列依赖、动态开放域和未覆盖的分支另列，差集或范围缺口存在时只给已覆盖部分的结论。附录保留原文行号、消费位置、验证方法和差异依据。原样保留 `agent-review.json`、`comparison.json` 和机器 `report.md`。遇到机器报告仍报 `REFUTED`、缺条目或预检提前退出时，用上述证据完成综合报告，注明机器原判及局部验证出处。

## 6. 批量回归怎样衡量准召

每个任务一份 SQL。评估盲判时先冻结预判，另跑 `python3 scripts/batch_check.py --sql-dir etl --dialect hive --table db.events --out-dir results/baseline` 取得引擎基线。批次候选存入 `known_keys.json`。自动从同表各任务原文汇集候选时，来源存入 `inventory-evidence.json`。已有清单可传 `--candidates … --candidate-ref …`。多源表可用 `review.py --tables db.a,db.b` 分表处理。

按 SQL 相对于 `etl/` 的路径在 `assessments/` 保存盲判，在 `follow-ups/` 保存补查，文件名再加 `.json`。例如 `etl/team/a.sql` 对应 `follow-ups/team/a.sql.json`。使用同一批候选文件与来源，有材料的目录才传相应参数。

```bash
python3 scripts/batch_check.py --sql-dir etl --dialect hive --table db.events \
  --assessments-dir assessments --follow-ups-dir follow-ups --gold gold.json \
  --out-dir results/combined
```

`summary.json` 按程序最终逐键结果计分。每项任务有 `review_mode`。提供了该任务预判或补查的任务使用 `AGENT_REVIEW`，其余使用 `ENGINE_ONLY`，两者同批时总模式为 `MIXED`。一次 batch 执行只给该次结果计分。需要三方对照时固定 SQL 哈希、任务清单、候选范围及金标，分别计冻结盲判、纯引擎、合并终稿。Agent 提交盲判前隔离本轮及历史引擎标签和金标。已经看过答案的判断走补查，另列辅助复核成绩。

- **有金标。** `--gold` 接受独立核实的 KEEP、PRUNE。新发现和双方一致项先入待标清单，按原文、消费位置和独立复核依据确认后再入金标；真值未知和列级事实单列。分别报告路径发现率、两类精确率和召回率、判定可用率及误剪数。各方法对同一批可判金标计分：各类召回用该类真值数作分母，精确率用已标注项中判为该类的数量作分母；UNKNOWN、漏项和任务失败都记该类漏判。保留原始机器分，用终稿另算已证实的路径对齐和改判，按场景与两条单独基线中较高值比较，回放退步项，记录每任务复核次数和耗时。
- **无金标。** 以 `comparison.json` 的实际 `difference` 逐行汇总 `AGENT_ONLY`、`ENGINE_ONLY`、`STATUS_CONFLICT`，并报原始一致率：`AGREEMENT / 双方均给出状态的项数`。其余类别（如 `GATED_BASELINE`、`EXTRA_CANDIDATE`）单列；分母为零写 N/A。注明盲判或补查口径，若做展示合并，另列合并前后计数。这些数用于定位待复核项；精确率和召回率留给独立金标。
