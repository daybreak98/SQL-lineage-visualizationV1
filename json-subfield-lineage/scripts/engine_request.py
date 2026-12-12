"""Read each CLI input once and bind its effective content and analysis scope."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys


def load_request(argv, base=Path(".")):
    ap = argparse.ArgumentParser(description="亚字段血缘独立分析器（零服务依赖）")
    ap.add_argument("--sql")
    ap.add_argument("--stdin", action="store_true")
    ap.add_argument("--table", required=True)
    ap.add_argument("--column", action="append", default=[])
    ap.add_argument("--path", action="append", default=[])
    ap.add_argument("--path-map", help="按列一次评审多组显式候选的 JSON 文件")
    ap.add_argument("--all-keys", action="store_true")
    ap.add_argument("--dialect", default="hive", choices=["hive", "spark"])
    ap.add_argument("--no-ingest", action="store_true")
    ap.add_argument("--schema")
    ap.add_argument("--require-complete-inventory", action="store_true",
                    help="没有完整键目录时直接判为不确定（不做部分结论）")
    ap.add_argument("--udf-sql")
    ap.add_argument("--out")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)
    if a.path_map:
        if a.path or a.column:
            ap.error("--path-map 使用文件内逐列范围，请单独提供")
        with (base/a.path_map).open(encoding="utf-8") as stream:
            a.path_map = json.load(stream)
        if (not isinstance(a.path_map, dict) or not a.path_map
                or any(not col or not isinstance(paths, list) or not paths
                       or any(not isinstance(p, str) or not p.startswith("$") for p in paths)
                       for col,paths in a.path_map.items())):
            ap.error("--path-map 应为非空的 {列名: [路径,...]}")
        a.column = list(a.path_map)

    if a.stdin:
        raw = sys.stdin.read()
    elif a.sql:
        try:
            raw = (base/a.sql).read_bytes().decode("utf-8")
        except OSError as exc:
            sys.exit(f"读不到 SQL 文件：{a.sql}（{exc.strerror}）")
        except UnicodeError as exc:
            sys.exit(f"SQL 文件无法按 UTF-8 解码：{a.sql}（{exc}）")
    else:
        sys.exit("需要 --sql 或 --stdin")

    schemas = json.loads((base/a.schema).read_text(encoding="utf-8")) if a.schema else None
    udf_sql = (base/a.udf_sql).read_text(encoding="utf-8") if a.udf_sql else None
    # Bind the values actually read. File names, output location and verbosity
    # may vary across workspaces without changing the request.
    scope = {key: val for key, val in vars(a).items()
             if key not in {"sql", "stdin", "schema", "udf_sql", "out", "quiet"}}
    scope.update(sql_sha256=sha256(raw.encode()).hexdigest(), schema=schemas, udf_sql=udf_sql)
    digest = sha256(json.dumps(scope, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return a, raw, schemas, udf_sql, digest
