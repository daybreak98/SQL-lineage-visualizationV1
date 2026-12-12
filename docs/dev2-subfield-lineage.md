# dev2 亚字段血缘：怎么用，怎么判断

把**完整 ETL SQL**、**主表名**和**要检查的 JSON 列**交给分析器。它判断哪些键可能影响最终查出的值，或影响哪些记录进入结果。分析器只读 SQL 和你提供的元数据，不连接数仓执行 SQL，也不会删键。

## 1. 快速上手

在仓库根目录启动：

```powershell
./tools/Start-SubfieldWorkbench.ps1 -Install
```

已安装依赖时可省略 `-Install`。打开 [亚字段血缘查询](http://127.0.0.1:5173/?view=subfield)，粘贴 ETL SQL、填写物理表和 JSON 字段，点击「查询」就能复制不可剪的亚字段及本次结果。想核对某一个键，在「待判定亚字段」填入路径；知道 UDF 用到了哪些输入时，可展开「UDF 字段」补充函数名、调用时的字段名及每行一个的亚字段路径。
判定覆盖率为本次已识别候选中能给出确定判断的比例。展开「评测（选填）」后，可粘贴人工确认的不可剪路径，每行一条；页面按命中数 ÷ 标注数计算召回率，无需再次发起分析。没有标注时显示「未评测」。原工作台可用 `?view=subfield&details=1` 打开。

同样的单键/多键判定也可直接调用 API。若要补 UDF 读取信息，可附 `"udf_field_usage": [{"name":"vendor.derive", "field":"payload", "paths":["$.item.id"]}]`。这里只补已知的读取，不会把未填写的键视为可剪。

```powershell
$body = @'
{
  "dialect": "spark",
  "sql": "WITH staged AS (SELECT get_json_object(e.payload, '$.item.id') AS id, get_json_object(e.payload, '$.debug') AS debug_text FROM demo.events e WHERE get_json_object(e.payload, '$.country') = 'CN') SELECT id FROM staged",
  "pruning_targets": [
    { "source": "demo.events", "column": "payload", "paths": ["$.item.id", "$.country", "$.debug"] }
  ]
}
'@
$result = Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/api/sql/subfield-lineage' -ContentType 'application/json' -Body $body
$result.pruning.entries | Select-Object path, status, reason
```

| 路径 | 结果 | 原因 |
|---|---|---|
| `$.item.id` | `KEEP` · 不可剪 | 最终查询返回了这个值。 |
| `$.country` | `KEEP` · 不可剪 | 虽未输出，但决定哪些记录进入结果。 |
| `$.debug` | `PRUNE` · 可剪 | 中间算过，最终输出和筛选都没用它。 |

逐条结果见 `pruning.entries`，包含 `status`、`reason`，有可定位证据时还包含 `evidence` 里的路径和原 SQL 行号。第三种结果 `UNKNOWN` 表示当前证据不足，**不要删**。 `gaps` 列出待补的信息，例如 `DYNAMIC_PATH` 要确认运行时实际取哪些键；待核对的 SQL 行不等于已确认的读取。如果某条路径有独立证据表明确实影响结果，即使其他部分还有未知，它仍可判为 `KEEP`。

### 多项任务导出文件：按任务批量分析

先启动本机分析服务，再在仓库的 `backend` 目录运行：

```powershell
.\.venv\Scripts\python.exe -m app.subfield_batch .\tasks.sql --dialect spark --port 8000 --output .\tasks-lineage.json
```

可选 `--source-schemas .\source-schemas.json`：文件内容是 API 的 `source_schemas` 对象本身。导出须为 UTF-8、最多 8 MiB；只在真正的注释中发现连续完整的任务编号（从 1/M 到 M/M），且标记前没有可执行 SQL 时切分。支持带 `dagId` 的头，也支持 `-- ##### 任务 N/M #####` 或只附 SQL 文件名的编号头；文件名和编号不当作 `dag_id`。每个任务原样带上自己的 SET、JAR、宏和查询，顺序调用本机普通血缘接口。单个任务默认受 65,536 字符限制。加 `--allow-long-reads` 后，可将不超过 524,288 字符的长任务原样送入普通血缘接口；短任务仍发原请求。超出所选上限会标 `SQL_TOO_LONG`，不会按分号拆任务，也不会改用只返回剪枝结果的请求。

每个任务报告保留任务号、可识别的 `dag_id` 和原文件起始位置。`analysis` 是服务原样回包；其中行号是任务内行号，**原文件行号 = `start_line` + 任务内行号 − 1**。受支持的转义与分析限制仍以各任务的 `coverage`、`analysis_status` 和未决项为准。退出码 2 表示至少一项未完整解析或请求失败；其他任务的已得结果仍保留。成功回包或切分数量不是识别准召。

**单列 CSV 行封装**：确认导出文件使用单列 CSV 行封装（可混有原样行）时，给上面的命令加 `--row-csv`。只还原能逐行重新编码成原文的外层引号和 CSV 转义；原样行、换行、SQL 语句不变。遇到不能确定的引号行会报原文件行号，不提交分析。报告保留文件原始 SHA、送检 SQL 的 SHA 和还原过的原文件行号；行号不变，字符偏移以送检 SQL 为准。普通 SQL 不开这个选项。

### 单个超长任务：保留整份 SQL 读取

普通血缘 API 默认仍限 65,536 字符。完整任务仍超过这一上限、且只需要读取证据时，
在 `POST /api/sql/subfield-lineage` 的原请求中加 `"allow_long_reads": true`；
最多 524,288 字符，保留原 SQL、语句顺序与证据行号，不按分号拆任务。
这个选项不做正式剪枝，不与剪枝目标、评审或模板/UDF 回执合用；其余调用照旧。

### 点名的键和整列键清单

- 在 `pruning_targets[].paths` 点名时，只对这些路径给结论；`decision_scope=EXPLICIT_PATHS` 不代表整列已检查。
- 不点名时，提供同版本的物理列和键清单，带 `complete: true`、`version` 和 `evidence`。没有完整清单只列已找到的键，不给这些自动候选「可剪」。
- 如果调用流程要求**未核对完整目录就不给任何可剪结论**，在请求加 `"require_complete_key_inventory": true`。缺目录时，原本可剪的点名键也返回 `UNKNOWN`；已证必保的键不受影响。
- `inventory_complete` 只表示提交并核对了完整清单，不能因为传了几个待查键就显示为真。

运行亚字段接口使用锁定的 SQLGlot 30.31.0。接口若返回 UNSUPPORTED_SQLGLOT_VERSION，请在后端实际使用的环境重新安装 backend/requirements.txt；此时不会把不兼容解析结果当成有效结论。

### 怎样核对自动发现的路径

未填写待查路径和键目录时，查询页将需要补证的键列在「待核对路径」中。展开后可看原因和已有的 SQL 行号。复制结果中的 `pending_subfields` 对应这个区域。判定覆盖率和标注召回率都按路径含义去重。例如 `$.a.b` 和 `$["a"]["b"]` 算一项，`$["a.b"]`、`$.a::json.b` 各算一项。同一路径有相互冲突的结果时，先列入待核对。

- 长 SQL 超过 65,536 字符时，剪枝接口只走最终结果回推。已经定位到源列的 UDF 实参取键也会进入自动候选。若只有实参位置，仍需核对函数实际怎样使用该值。没有其他证据时，状态为 `UNKNOWN`。
- 对 `$.items[*].id`，自动清单列出具体的数组路径 `$.items`，证据保留原选择器。直接返回取值时该数组为 `KEEP`，只有未知函数消费时为 `UNKNOWN`。根数组 `$[*].id` 没有可列出的具体父键。
- 已点名路径时按请求范围处理。有键目录时沿用已有目录逻辑。自动补充遵循现有 5,000 项上限，优先保留已识别的项目。

## 2. 实际任务要给哪些材料

- **SQL 和方言**：传原样完整任务，保留前置临时视图、宏和执行设置，并按实际环境选 `spark` 或 `hive`。
- **主表和 JSON 列**：在 `pruning_targets` 填全限定物理表名和列名，不填 SQL 别名。可以传多个表列组合。遇到同名列或 `SELECT *`，补实际运行版本的列目录。只有 `columns` 确实列齐了才设 `complete: true`，并填写非空的 `version`（版本）和 `evidence`（来源，如同版 DDL）；缺任一项，不能靠这份目录排除同名列的其他来源。
- **待查键**：有明确范围就传 `paths`。常见写法包括 `$.item.id`、`$.items[0].id`、`$["带点的.键"]`。想检查该列的全部键，省略 `paths`，并提供完整键目录。没有目录时也能查，但只会列出从 SQL 识别到的键；未返回的键不等于可剪。
- **UDF**：能提供同版本的 SQL 宏定义时，把 `CREATE TEMPORARY MACRO ...` 放进 SQL 原文或 `udf_sql`；分析器从调用处识别实际入参。只给函数名或无法核对定义时，受该函数影响且无独立证据的路径保持 `UNKNOWN`。如果能追到该路径给哪次调用供值，理由会标明原 SQL 行号、函数名和实参序号；补该运行版本中这个参数怎样影响返回值的说明，同名函数需按实际绑定核对。

Spark 直接引用物理表并按位置改列名时，例如 `FROM demo.events AS e(payload, extra)`，别名的第二列 `e.extra` 对应真实输入的第二列。若要判定它是否来自物理列 `payload`，可以在 `source_schemas` 提供已有的同版本列顺序声明。以下例子中第二列正是物理列 `payload`。

```json
{
  "source_schemas": {
    "demo.events": {
      "columns": ["payload", "extra"],
      "complete": true,
      "version": "v1",
      "evidence": "同版 DDL",
      "select_star_order": {
        "profile": "SPARK_VISIBLE_INPUT_ORDER",
        "version": "v1",
        "column_count": 2,
        "members": [
          {"name": "extra", "source_ordinal": 1},
          {"name": "payload", "source_ordinal": 2}
        ]
      }
    }
  }
}
```

顺序声明沿用现有的 64 列上限。缺少声明、版本过期或别名列表有歧义时，相关点名键返回 `SOURCE_BINDING_UNRESOLVED`，独立确认的读取仍然有效。

例如，要用键目录检查本文开头的列，将下面两个字段放进原请求，保留原 `sql` 和 `dialect`。

```json
{
  "source_schemas": {
    "demo.events": {
      "columns": ["payload"],
      "complete": true,
      "version": "demo-ddl-v1",
      "evidence": "示例表 DDL",
      "json_paths": {"payload": ["$.item.id", "$.country", "$.debug"]}
    }
  },
  "pruning_targets": [{"source": "demo.events", "column": "payload"}]
}
```

`pruning.targets[].inventory_complete` 只表示这次请求提供了该列的完整键目录声明、版本和来源，且能与目标表列对应；系统不替调用方到生产核实目录。`false` 不代表没检查：点名的键仍可单独判断，未点名的键没有完整目录则不会被判为可剪。用 `decision_scope` 区分这两种情况。

没传待查键或键目录时，若 SQL 确实沿 `$.exp_params::json.ad_placement_params::json.is_ad_photo` 读到最终结果，自动结果也会检查沿途已证的 `$.exp_params::json.ad_placement_params`。这不会补猜 SQL 没读过的键。传了 `paths` 则仍只检查指定项。

## 3. 为什么这样判断

1. **先认清数据从哪来。** 按指定方言解析 SQL，把别名、临时视图、CTE、连接和联合分支的列尽量追到物理源表，避免把其他表同名 JSON 列里的键记到主表上。
2. **再从最终结果往回找。** 从最终查询返回或写入的值出发，回查能影响这些值和结果记录的条件，例如过滤、连接、分组及取前几条记录相关的排序。中间查询出现过的键，不会自动成为必须保留的键。
3. **最后核对候选路径。** 读取父包可能影响其子键，删除较早的数组元素也可能移动后续下标，不能只按路径字符串相等判断。有依赖就保留；追清且没有依赖才判可剪。 Spark 的 `ORDER BY ALL` 先找实际叫 `ALL` 的列，找不到才按这层查询的输出列排序；排序列即使没有最终输出，也可能决定 `LIMIT` 留哪一行。 Spark 的 `GROUP BY ALL` 也可能是在按真实的同名输入列分组，即使最终只返回计数，分组用到的 JSON 键也不能剪。动态路径、无法确认的表来源、缺 UDF 实现或未核实的配置，只要还能影响本键，就标为不确定。

## 4. 容易误读的情况

**检查整列是不是 SQL `NULL`，不等于用到了每个键。** 如果 SQL 只写 `e.payload IS NOT NULL`，删掉一个无关键并保持外层 JSON（即使只剩 `{}`），不会改变这个条件。若查询还要返回完整 JSON，或用它去重、分组、连接、排序，就不能只按这个判空条件删键。 外层只写 `COUNT(*)` 也不代表所有键都可剪：如果内层用某 JSON 键决定展开几行，删键可能改变总行数；有证据确认每条记录生成固定数量的行时，再区分是否真的使用展开值。比如 `INLINE` 可能让每条记录变成多行，`STACK(2, ...)` 在内置绑定已核实时每条输入固定生成两行；只数行不等于读取它输出的每个值。 只读展开后的位置编号，并不等于读了元素值；但若读默认值列、显式起名的值列或按它筛选，即使固定只展开一行，也要保留决定该值的键。

同一个 `WHERE` 既要求内置 `get_json_object(e.payload, '$.id') IS NOT NULL`，又排除空字符串或 `{}` 时，取不到 `id` 的空输入本来就过不了筛选。排空条件不会让整列所有键都变成不可剪；`id` 仍不可剪。两个条件用 `OR` 连接、检查的是别的列、或提取函数不是已确认的内置函数时，不作这个推断。

**同一个 JSON 字符串再次解析。** 例如 `get_json_object(get_json_object(e.payload, '$.nested'), '$.k')`。将 `$.nested::json.k` 直接放入 `pruning_targets[].paths`；`::json` 表示真正的再次解析，不是普通对象的点号。上例的 `$.nested` 与 `$.nested::json.k` 不可剪，无关的 `$.unrelated` 可剪。可能同指一个成员的普通对象路径仍保守，不要手工抹掉 `::json` 来换取可剪结论。

Hive 和 Spark 的内置 `JSON_TUPLE` 也可返回一段以后再解析的文本。例如，`LATERAL VIEW json_tuple(e.payload, 'city') g AS city_json` 后面用 `get_json_object(g.city_json, '$.province')` 取结果时，可检查 `$.city::json.province`；本例判为不可剪。已确认的内置函数即使没取到键，也不会让输入行消失；同名自定义函数可能改变行数或输出，要按实际实参判断。Spark 会话转义方式未知时，键名有两种已证解释就分别标为不确定；没有用到的输出列不影响判定。 Spark 在 SELECT 中使用内置 `JSON_TUPLE` 时同样区分实际读取的输出列：只用默认 `c1` 或第二个显式别名，就追第二个键；只统计行数且没有按展开值筛选时，不因它保留未读键。

Hive 中，`get_json_object(e.payload, '$.groups.id')` 也可能从数组元素中取 `id`。如果后续再解析并取第一个值，这个下标不一定等于原数组下标。路径 `$.groups[0].id` 可能影响最终结果，不能因为原 SQL 没写 `[0]` 就判可剪；没法确定具体对应关系时返回 `UNKNOWN`。

数组也可能藏在更内层。若 SQL 先读取 `$.encoded`、再在其中读取 `$.groups.id`，请按键的实际存储形态传 `$.encoded.groups[0].id`（对象）或 `$.encoded::json.groups[0].id`（含 JSON 的字符串）。系统会保护可能供值的成员，并保留实际读取证据。

Hive 显式使用 `[*]` 时也一样：后面读到的 `[1]` 可能是展开后的位置，不是原表里第 2 个元素。如果展开只得到一个对象，后续也可能直接读它的命名键。候选仍填原表的实际路径，不能按展开后的下标删原数据。

**Hive 路径按原 SQL 判断。** 有服务端回执确认 Hive 3.1.3 原生 `get_json_object` 时，读取证据可把 `$.[0].key` 识别为 `$[0].key`，并保留原写法的定位。这不适用于 `$.items.[0].key`、Spark 或同名 UDF，也不自动给出可剪结论。 Hive 3.1.3 中，`$.obj["leaf"]` 可能返回整个 `obj`，并不等同于 `$.obj.leaf`；`$.a/b` 也可能读取键 `a`。如果不能确认其余路径，只把已能定位的那段 JSON 判为不确定，无关键仍可剪。填候选路径时仍按原表的实际键来写；例如含冒号的一个键写成 `$["ns:key"]`。参见 [Hive 原生实现](https://github.com/apache/hive/blob/rel/release-3.1.3/ql/src/java/org/apache/hadoop/hive/ql/udf/UDFJson.java#L123-L229)。

**Spark 也按实际路径判断，但不套用 Hive 的解释。** Spark 中 `$.obj:leaf` 读的是一个叫 `obj:leaf` 的键，不是 `obj` 下的 `leaf`；检查原表时用 `$["obj:leaf"]`。普通路径不受影响。路径含 SQL 转义而未确认 Spark 会话的转义方式时，不猜键名，只保护两种写法都能确认的那段 JSON；连父路径也无法确认时，保护实际输入的 JSON 列。显式设置可确认键名，但不是其他键可剪的证明。参见 [Spark 原生路径解析](https://github.com/apache/spark/blob/v3.5.5/sql/catalyst/src/main/scala/org/apache/spark/sql/catalyst/expressions/jsonExpressions.scala#L53-L96)。

**Spark SQL 的双引号不是固定的字符串写法。** 当 ANSI 与双引号列名两个开关同时开启，`"payload"` 可以指向一列。未确认会话设置时，系统保留实际可能影响结果的列和 JSON 键，不会把双引号的写法当成固定值而排除某个分支。确定是字符串时，SQL 建议写单引号。 `ORDER BY "ALL"` 也有这个区别：如果会话把它当列名且没有真实同名列，可能按全部输出列排序，影响 `LIMIT` 留哪一行；此时只把可能参与排序的 JSON 键标为不确定。参见 [Spark 双引号规则](https://github.com/apache/spark/blob/v3.5.5/sql/catalyst/src/main/scala/org/apache/spark/sql/internal/SQLConf.scala#L2894-L2899)。

**视图已存在时不会被替换。** `CREATE VIEW IF NOT EXISTS` 可能沿用已有定义，不一定执行写在这句里的查询。如果前面在同一次任务里已经确认创建了同一视图，继续按已有定义追踪；之后真的查这个视图、且不知道当时生效的定义时，不能仅凭这句 SQL 判键可剪。只提交建视图语句时，接口分析的是写在里面的查询，不代表它已经替换线上定义。 Spark 临时视图所依赖的另一个临时视图后来被替换时，保存 SQL 文本的视图按查询时的定义读取，保存已分析计划的视图则沿用创建时的依赖。未说明采用哪种方式时，仅把两种定义下可能受影响的键判为不确定；早于替换的查询不受后来语句影响。若临时视图名和读取时的拼写只差大小写，Spark 也可能改为读取库里的同名表；能确定表从哪来时，仅保护可能被读取的键；没有当前库信息、没法确认裸表指向时，仍不能直接判可剪。参见 [Spark 创建视图](https://spark.apache.org/docs/3.5.6/sql-ref-syntax-ddl-create-view.html)与 [Hive 创建视图](https://hive.apache.org/docs/latest/language/languagemanual-ddl/#create-view)。

**展开列没有出现在最终 SELECT。** 例如：

```sql
SELECT e.id
FROM db.events e
LATERAL VIEW EXPLODE(SPLIT(GET_JSON_OBJECT(e.payload, '$.items'), ',')) x AS item;
```

即使只输出 `id`，`$.items` 仍决定普通内展开会不会产出行，所以本例该键不可剪。此证据只覆盖能确认原生绑定的 Spark 非 OUTER 展开：两参逗号 `SPLIT`，或无选项的固定 `ARRAY<STRING>` / `ARRAY<MAP<STRING,STRING>>` 的 `FROM_JSON`。不会把变换后的子路径当成原表字段；动态参数、未知函数、同名重绑定或无法辨认的来源继续保守。

**展开函数的输入是一条子查询时，也要往里追。** Spark 的 `FROM explode((SELECT ...))` 和 `CROSS JOIN LATERAL explode((SELECT ...))` 都是这样：如果子查询用 `$.items` 决定展开哪些元素，即使外层只写 `COUNT(*)`，删掉 `$.items` 也可能改变行数。分析结果会标出子查询里的读取证据；同列不影响结果的键不会因此一并保留。

**不确定原因列出了 SET。** 当未核实的活跃设置阻碍判定，`pruning.entries[].reason` 可能给出原 SQL 行号和键名（最多 3 项，不返回值）。先核对实际运行版本中的配置作用。列出该键不是说它一定改变结果，也不表示缺口只有这一个；不要为了得到可剪结论先临时删掉配置。

只安排读取、写出或执行等待方式的标准 Spark 设置，不会凭空多读一个 JSON 键；如果 SQL 本身观察文件或执行次序，仍保守。见 [支持的 Spark 标准执行设置](dev2-spark-standard-settings.md)。

剪枝结论只针对本次输入，不代表其他下游也能一起删。

更多启动和界面操作见 [亚字段血缘工作台](../SUBFIELD_WORKBENCH.md)。

设计细节见 [dev2 亚字段血缘架构与处理原理](dev2-subfield-architecture.md)。
