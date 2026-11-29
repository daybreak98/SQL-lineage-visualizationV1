# dev2 亚字段血缘：怎么用，怎么判断

把**完整 ETL SQL**、**主表名**和**要检查的 JSON 列**交给分析器。它判断哪些键可能影响最终查出的值，或影响哪些记录进入结果。分析器只读 SQL 和你提供的元数据，不连接数仓执行 SQL，也不会删键。

## 1. 快速上手

在仓库根目录启动：

```powershell
./tools/Start-SubfieldWorkbench.ps1 -Install
```

已安装依赖时可省略 `-Install`。打开 [亚字段血缘解析](http://127.0.0.1:5173/?view=subfield) 可以看血缘和原文证据。**要逐条获得「能否剪」的判断，用下面的 API**；页面里的「剪枝评审」和 API 返回的三态结论不是同一份结果。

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

逐条结果见 `pruning.entries`，包含 `status`、`reason`，有可定位证据时还包含 `evidence` 里的路径和原 SQL 行号。第三种结果 `UNKNOWN` 表示当前证据不足，**不要删**。如果某条路径有独立证据表明确实影响结果，即使其他部分还有未知，它仍可判为 `KEEP`。

## 2. 实际任务要给哪些材料

- **SQL 和方言**：传原样完整任务，保留前置临时视图、宏和执行设置，并按实际环境选 `spark` 或 `hive`。
- **主表和 JSON 列**：在 `pruning_targets` 填全限定物理表名和列名，不填 SQL 别名。可以传多个表列组合。遇到同名列或 `SELECT *`，补同版本的列目录；只有目录确实完整才设 `complete: true`。
- **待查键**：有明确范围就传 `paths`。常见写法包括 `$.item.id`、`$.items[0].id`、`$["带点的.键"]`。想检查该列的全部键，省略 `paths`，并提供完整键目录。没有目录时也能查，但只会列出从 SQL 识别到的键；未返回的键不等于可剪。
- **UDF**：能提供同版本的 SQL 宏定义时，把 `CREATE TEMPORARY MACRO ...` 放进 SQL 原文或 `udf_sql`；分析器从调用处识别实际入参。只给函数名或无法核对定义时，受该函数影响且无独立证据的路径保持 `UNKNOWN`。

例如，要用键目录检查上例的列，将下面两个字段放进上一个请求，保留原 `sql` 和 `dialect`：

```json
{
  "source_schemas": {
    "demo.events": {
      "columns": ["payload"],
      "complete": true,
      "json_paths": {"payload": ["$.item.id", "$.country", "$.debug"]}
    }
  },
  "pruning_targets": [{"source": "demo.events", "column": "payload"}]
}
```

`pruning.targets[].inventory_complete: false` 表示没有提供显式候选或键目录，只能检查从 SQL 中识别到的路径。为 `true` 也不表示系统已经核实目录真实、完整或同版。

## 3. 为什么这样判断

1. **先认清数据从哪来。** 按指定方言解析 SQL，把别名、临时视图、CTE、连接和联合分支的列尽量追到物理源表，避免把其他表同名 JSON 列里的键记到主表上。
2. **再从最终结果往回找。** 从最终查询返回或写入的值出发，回查能影响这些值和结果记录的条件，例如过滤、连接、分组及取前几条记录相关的排序。中间查询出现过的键，不会自动成为必须保留的键。
3. **最后核对候选路径。** 读取父包可能影响其子键，删除较早的数组元素也可能移动后续下标，不能只按路径字符串相等判断。有依赖就保留；追清且没有依赖才判可剪。动态路径、无法确认的表来源、缺 UDF 实现或未核实的配置，只要还能影响本键，就标为不确定。

**当前限制**：读出的 JSON 字符串再次解析时，普通血缘里的 `uses` 可能用 `::json` 标识二次解析。当前剪枝入口还没有完整接通这种路径表示。不要把它手工改写成普通点路径后据此删键；先保留，并用证据核对父包。剪枝结论也只针对本次传入的任务，不代表其他下游可以一起删。

更多启动和界面操作见 [亚字段血缘工作台](../SUBFIELD_WORKBENCH.md)。

设计细节见 [dev2 亚字段血缘架构与处理原理](dev2-subfield-architecture.md)。
