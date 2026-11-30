# 可选大模型卡点助手（试做）

先照常运行亚字段血缘分析，将正式 API 或批量命令的 JSON 回包保存为文件。
卡点助手只读这个文件，不改 SQL、不重发分析、不改变可剪／必保／不确定。正式 API 不调用助手。

在 `backend` 目录运行：

```powershell
python -m app.subfield_blocker_assist "C:/temp/analysis.json"
```

不需要 API Key；本地按已识别的卡点生成下一步清单。没有具体卡点时返回空清单，
不会把一般的“分析未完成”猜成某个原因。

要试模型排序，仅在本机通过环境配置：
- `LINEAGE_ASSIST_ENDPOINT`：供应商的 HTTPS Chat Completions 兼容接口完整地址
- `LINEAGE_ASSIST_MODEL`：供应商的模型名
- `LINEAGE_ASSIST_API_KEY`：密钥，只设在本机进程环境，不放进命令、聊天或仓库

```powershell
python -m app.subfield_blocker_assist "C:/temp/analysis.json" --use-model
```

只有明确启用、三项已配置且同时有至少两种已知卡点时，才发一次请求。
请求只带固定诊断代码和次数，不发 SQL、表名、字段名、路径、行号或原始错误。
模型只决定清单顺序；建议内容和行号来自本地。超时、鉴权失败或无效排序均使用本地清单。
现在用模拟供应商验证了协议，未验证真实供应商或生产数据。

## 主动恢复一类卡点：多任务导出超限

保留原请求 JSON 和服务返回的 422 错误 JSON。两份文件都留在本机。
从 `backend` 目录运行，端口默认 8000：

```powershell
python -m app.subfield_blocker_assist "C:/temp/error-response.json" --recover-export "C:/temp/original-request.json"
```

只在错误确为 SQL 超限、原请求是普通血缘请求、任务标记完整可核，且每个任务都未超限时才重试。
保留每段原文及其既有设置、宏和查询，不改原请求或原回包；分别调用本机正式接口，
在新报告的 `recovery` 中列出各任务回包。有的任务失败时单独标明，不冒充都恢复成功。
这一步不需要 API Key，也不让模型参与拆分；单任务超限、标记不明或正式剪枝请求只给提示。

## UDF 不知道用了哪些键：用同次运行的源码补证

主流程先照常分析。有 UDF 不确定时，在本地准备该任务同版本的函数绑定及源码目录。
例如 `C:/temp/udf-catalog.json` 内容：

```json
[{"name":"extract_id","registered_class":"example.Udf","version":"当前任务的实际部署版本","file":"functions.sql"}]
```

`file` 相对清单目录；必须是你核对过的该任务实际实现或等价的 SQL 定义，不填猜测版本。
原请求保留完整 Hive SQL（含函数注册和剪枝目标），不必另列 UDF 依赖键。

```powershell
python -m app.subfield_udf_fallback "C:/temp/original-request.json" "C:/temp/udf-catalog.json"
```

助手用正式回包定位未解析函数，再核对实际注册类、查原定义。找到同版 SQL 宏时只取原文，
使用原 SQL 和正式接口的 `udf_sql` 重算，报告 `recovered_keep`、来源与新回包。
如果实现是 Java 等非 SQL 文件，加 `--use-model` 可让配置好的模型从源码定位入参、路径和源码行，
并结合原 SQL 的实参绑定列出物理表列；这部分暂作补证线索，不伪装成经引擎验证的正式判定。
没有同版实现时保持不确定；不会从函数名猜键或生成 SQL 实现后直接采信。
