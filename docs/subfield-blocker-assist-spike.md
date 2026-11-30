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
