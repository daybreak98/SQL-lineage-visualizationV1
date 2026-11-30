"""Run ordinary subfield analysis for each task in an exported SQL file."""
from __future__ import annotations

import argparse
import csv
from hashlib import sha256
import http.client
import io
import json
from pathlib import Path
import re

from sqlglot import Dialect
from sqlglot.errors import SqlglotError

from app.api.subfield_controller import MAX_PRUNING_SQL_CHARS as MAX_LONG_READ_SQL_CHARS
from app.middleware.local_delivery import MAX_SQL_CHARS, SQL_TIMEOUT_SECONDS
from app.services.subfield_result_parser import _EXPORTED_TASK, _LEXICAL


MAX_EXPORT_BYTES = 8 * 1024 * 1024


_ORDINAL_TASK = re.compile(
    r"--[ \t]+#{5,}[ \t]+任务[ \t]+([1-9][0-9]{0,2})/([1-9][0-9]{0,2})"
    r"(?:[ \t]*\|[ \t]*[^#|\r\n]+\.(?i:sql|hql))?[ \t]+#{5,}[ \t\r]*"
)


def _batch_headers(sql: str, dialect: str) -> list[tuple[int, str | None]]:
    if "任务" not in sql:
        return []
    markers = []
    for span in _LEXICAL.finditer(sql):
        if span.lastgroup != "comment" or (span.start() and sql[span.start()-1] != "\n"):
            continue
        dag_header = _EXPORTED_TASK.fullmatch(span.group())
        header = dag_header or _ORDINAL_TASK.fullmatch(span.group())
        if header:
            markers.append((span.start(), int(header[1]), int(header[2]), dag_header[3] if dag_header else None))
    if not markers or any((number, total) != (ordinal, len(markers))
                          for ordinal, (_, number, total, _) in enumerate(markers, 1)):
        return []
    ids = [dag.lstrip("0") for _, _, _, dag in markers if dag is not None]
    if ids and (len(ids) != len(markers) or len(set(ids)) != len(ids)):
        return []
    try:
        if Dialect.get_or_raise(dialect).tokenize(sql[:markers[0][0]]):
            return []
    except SqlglotError:
        return []
    return [(offset, dag) for offset, _, _, dag in markers]


def _task_slices(sql: str, dialect: str):
    headers = _batch_headers(sql, dialect)
    bounds = [0, *(offset for offset, _ in headers[1:]), len(sql)]
    total, start_line = len(bounds) - 1, 1
    for number, (start, end) in enumerate(zip(bounds, bounds[1:]), 1):
        text = sql[start:end]
        task = {
            "task": number, "total": total,
            "start_line": start_line, "start_offset": start, "end_offset": end,
            "sql_chars": len(text),
        }
        if headers:
            mark, dag_id = headers[number - 1]
            task["header_line"] = start_line + sql.count("\n", start, mark)
            if dag_id is not None:
                task["dag_id"] = dag_id
        yield task, text
        start_line += text.count("\n")


def analyze_export(sql: str, dialect: str, post, *, source_schemas: dict | None = None,
                   allow_long_reads: bool = False) -> dict:
    """Submit original task slices; each analysis keeps the ordinary API's local coordinates."""
    if len(sql) > MAX_EXPORT_BYTES or len(sql.encode("utf-8")) > MAX_EXPORT_BYTES:
        raise ValueError("输入文件超过 8 MiB。请使用更小的任务导出文件。")
    if not sql.strip():
        raise ValueError("输入文件没有 SQL。")

    tasks = []
    limit = MAX_LONG_READ_SQL_CHARS if allow_long_reads else MAX_SQL_CHARS
    for task, text in _task_slices(sql, dialect):
        tasks.append(task)
        if len(text) > limit:
            task.update(status="SQL_TOO_LONG", reason=f"单个任务超过普通血缘接口的 {limit} 字符上限，未提交。")
            continue
        payload = {"sql": text, "dialect": dialect}
        if len(text) > MAX_SQL_CHARS:
            payload["allow_long_reads"] = True
        if source_schemas is not None:
            payload["source_schemas"] = source_schemas
        try:
            status, body = post(payload)
        except (OSError, http.client.HTTPException, ValueError) as error:
            task.update(status="REQUEST_FAILED", reason=f"普通血缘接口请求失败：{error}")
            continue
        task["http_status"] = status
        if status != 200:
            task.update(status="HTTP_ERROR", response=body)
            continue
        if (not isinstance(body, dict) or not isinstance(body.get("coverage"), dict)
                or not isinstance(body.get("uses"), list) or not isinstance(body.get("mappings"), list)):
            task.update(status="NO_LINEAGE_RESPONSE", reason="接口没有返回普通血缘结果。", response=body)
            continue
        coverage = body["coverage"]
        outcome = ("NOT_PARSED" if coverage.get("parsed") is not True else
                   "PARTIAL" if coverage.get("partial") is True else "ANALYZED")
        task.update(status=outcome, analysis=body)
    return {"split": len(tasks) > 1, "dialect": dialect, "tasks": tasks}


def _post_lineage(port: int, payload: dict):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=SQL_TIMEOUT_SECONDS + 5)
    try:
        connection.request("POST", "/api/sql/subfield-lineage",
                           body=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                           headers={"Content-Type": "application/json"})
        response = connection.getresponse()
        raw = response.read()
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        return response.status, body
    finally:
        connection.close()


def _decode_row_csv(sql: str) -> tuple[str, list[int]]:
    """Decode only canonical, quoted one-field records on individual lines."""
    restored, decoded_lines = [], []
    for number, physical in enumerate(io.StringIO(sql, newline=""), 1):
        if not physical.startswith('"'):
            restored.append(physical)
            continue
        line = physical.rstrip("\r\n")
        ending = physical[len(line):]
        try:
            row = next(csv.reader([line], strict=True))
        except csv.Error as error:
            raise ValueError(f"原文件第 {number} 行不能按单列 CSV 还原。") from error
        replay = io.StringIO(newline="")
        csv.writer(replay, quoting=csv.QUOTE_ALL, lineterminator="").writerow(row)
        if len(row) != 1 or replay.getvalue() != line:
            raise ValueError(f"原文件第 {number} 行不是可逐字往返的单列 CSV，未提交分析。")
        restored.append(row[0] + ending)
        decoded_lines.append(number)
    return "".join(restored), decoded_lines


def _read_file(path: Path) -> bytes:
    with path.open("rb") as file:
        data = file.read(MAX_EXPORT_BYTES + 1)
    if len(data) > MAX_EXPORT_BYTES:
        raise ValueError(f"{path} 超过 8 MiB。")
    return data


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="按导出任务标记逐块调用本机普通亚字段血缘接口。")
    parser.add_argument("sql_file", type=Path, help="UTF-8 SQL 导出文件")
    parser.add_argument("--dialect", choices=["spark", "hive"], default="spark")
    parser.add_argument("--port", type=int, default=8000, help="本机分析服务的 API 端口")
    parser.add_argument("--allow-long-reads", action="store_true", help="按完整任务分析最多 512 Ki 字符的长 SQL，仅返回普通血缘")
    parser.add_argument("--row-csv", action="store_true", help="已确认是单列 CSV 行封装时才使用")
    parser.add_argument("--source-schemas", type=Path, help="可选的 source_schemas JSON 文件")
    parser.add_argument("--output", type=Path, help="另存 UTF-8 JSON；省略则打印 JSON")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 到 65535 之间。")
    try:
        if args.output and args.output.resolve() in {
            path.resolve() for path in (args.sql_file, args.source_schemas) if path
        }:
            raise ValueError("输出路径不能覆盖输入文件。")
        schemas = json.loads(_read_file(args.source_schemas).decode("utf-8-sig")) if args.source_schemas else None
        if args.source_schemas and not isinstance(schemas, dict):
            raise ValueError("源列清单须为以表名为键的 JSON 对象。")
        raw = _read_file(args.sql_file)
        sql = raw.decode("utf-8-sig")
        decoded_lines = []
        if args.row_csv:
            sql, decoded_lines = _decode_row_csv(sql)
        report = analyze_export(sql, args.dialect, lambda payload: _post_lineage(args.port, payload),
                                source_schemas=schemas, allow_long_reads=args.allow_long_reads)
        report.update(source_file=str(args.sql_file), raw_sha256=sha256(raw).hexdigest(),
                      effective_sql_sha256=sha256(sql.encode("utf-8")).hexdigest())
        if args.row_csv:
            report["csv_decoded_lines"] = decoded_lines
        if args.output:
            args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        else:
            print(json.dumps(report, indent=2))
    except (OSError, ValueError) as error:
        parser.error(str(error))
    return 0 if all(task["status"] == "ANALYZED" for task in report["tasks"]) else 2


if __name__ == "__main__":
    raise SystemExit(main())
