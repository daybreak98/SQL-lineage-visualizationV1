# DataAgent JSON 亚字段血缘 · v0.6.5

用于在隔离环境中审查 Hive 和 Spark SQL。输入为 SQL 文本，输出为来源、路径、实际使用位置和逐键判断。运行期间只需 Python 和 SQLGlot 30.31.0。代码只做静态分析，数据库写入、任务调度和实际删键均由外部流程负责。

## 开始使用

沙箱中解压离线 ZIP，进入 `json-subfield-lineage/`，其中已包含 SQLGlot。若从 Git 源码目录运行，可先在虚拟环境里执行 `python -m pip install -r requirements.txt`。下面是可直接执行的合成例子，每次运行使用一个新目录。

```bash
printf '%s\n' "SELECT get_json_object(t.j, '$.active') FROM db.t t" > example.sql
python scripts/review.py --sql example.sql --dialect spark --table db.t \
  --column j --path '$.active' --path '$.unused' --engine-only --out-dir outputs/example
```

打开 `outputs/example/report.md`。应看到 active 保留，unused 为当前任务的可剪候选。实际交给 DataAgent 时，使用 [SKILL.md](SKILL.md) 里的预判与补查流程，先运行 `--prepare-only`，再用相同输入和范围执行 `--assessment`。升级后请重新生成请求，旧版指纹刻意失效。原有报告和审查证据应保留。

## 如何读取结果

- 先看 `agent-review.json` 的 `review_health` 和 `runs[].errors`。预检、整段执行和局部恢复分别记录。退出 2 时仍可查看完整部分的证据。
- 逐轮检查 `runs[].input_sha256` 与该轮结果同名字段。遇到 `ENGINE_DECISION_CONFLICT` 先查自动发现和点名复核的同一键。更换版本、候选或实例后重新准备输入。
- 对照 `comparison.json` 和 `local-probes.json` 的 `consumer_gaps`，逐个补充遗漏的调用位置。读取函数源码时确认其版本和实际参数。
- 批量任务先看 `summary.json` 和 `coverage.json`。后者只覆盖本次提交的任务；有遗漏的下游需继续补齐。冻结清单保存在 `known_keys.json`，合并后的清单保存在 `effective_keys.json`。
- 精确参数与示例见 [输入与产物](references/inputs.md) 和 [工作流程](references/workflow.md)。

## 回归与打包

在本目录执行 `python tests/run_all.py`。每份脚本单独启动进程，兼容原有脚本式断言和新增的 unittest。若从仓库根目录打包，使用安装了锁定依赖的解释器执行 `python tools/build_dataagent_package.py`，随后解压 ZIP 并在干净的 Python 环境再运行一次用例。包内 SHA256SUMS 列出全部随包文件的摘要。
