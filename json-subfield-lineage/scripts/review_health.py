"""Keep execution failures separate from semantic UNKNOWNs and verified local recovery."""
import json
import subprocess
import sys

from release_info import SQLGLOT_VERSION, VERSION


def _validated_output(path, table, dialect):
    output = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(output, dict) or output.get("table") != table
            or output.get("dialect") != dialect or output.get("sqlglot") != SQLGLOT_VERSION
            or output.get("package_version") != VERSION
            or output.get("engine_health") not in ("OK", "PARTIAL", "FAIL")
            or not isinstance(output.get("columns"), dict)):
        raise ValueError("引擎结果身份、版本或格式与请求不符")
    for col, item in output["columns"].items():
        if (not isinstance(item, dict) or ("entries" not in item and "error" not in item)
                or not isinstance(item.get("entries", []), list)):
            raise ValueError(f"{col} 缺少逐键结果")
        seen = set()
        for entry in item.get("entries", []):
            if (not isinstance(entry, dict) or entry.get("column") != col
                    or not isinstance(entry.get("source"), str) or entry["source"].casefold() != table.casefold()
                    or entry.get("status") not in ("KEEP", "PRUNE", "UNKNOWN")
                    or not isinstance(entry.get("path"), str) or entry["path"] in seen):
                raise ValueError(f"{col} 的逐键条目重复或格式异常")
            seen.add(entry["path"])
    return output


def run_engine(cli, base, argv, result_name, table, dialect, intake, full_task):
    run = {"file":result_name, "argv":argv, "returncode":None, "stderr":"",
           "engine_health":"FAIL", "errors":[]}
    errors = run["errors"]
    try:
        proc = subprocess.run([sys.executable, str(cli/"run.py"), *argv], cwd=base,
                              capture_output=True, text=True)
        run.update(returncode=proc.returncode, stderr=proc.stderr)
        if not (base/result_name).is_file():
            errors.append(f"未产生引擎结果（退出 {proc.returncode}）")
            return run, {}
        output = _validated_output(base/result_name, table, dialect)
    except (OSError, ValueError) as exc:
        errors.append(f"执行或读取引擎结果失败，{exc}")
        return run, {}
    if proc.returncode not in (0, 2) or output["engine_health"] == "FAIL":
        if intake["blocked"] and full_task and proc.returncode == 3 and output["engine_health"] == "FAIL":
            run["preflight_blocked"] = True
        else:
            errors.append(f"引擎分析失败（退出 {proc.returncode}）")
        return run, {}
    if output["engine_health"] == "PARTIAL" and (not full_task or intake["engine_health"] == "OK"):
        errors.append("实际执行仅部分完成，请查看本轮引擎诊断")
    columns = output["columns"]
    if "--column" in argv:
        named = argv[argv.index("--column")+1]
        if named not in columns:
            errors.append(f"缺少点名列 {named} 的分析结果")
    elif proc.returncode == 0 and not columns:
        errors.append("引擎返回成功但缺少所有列结果")
    for col, item in columns.items():
        if "error" in item:
            errors.append(f"{col} 列分析失败，{item['error']}")
    if "--path-map" in argv:
        path_map = base / argv[argv.index("--path-map")+1]
        for col, paths in json.loads(path_map.read_text(encoding="utf-8")).items():
            returned = {e["path"] for e in columns.get(col, {}).get("entries", [])}
            missing = [path for path in paths if path not in returned]
            if missing:
                run.setdefault("missing_paths", {})[col] = missing
                errors.append(f"{col} 缺少 {len(missing)} 条点名结果")
    run["engine_health"] = "PARTIAL" if errors else output["engine_health"]
    return run, {col:item for col,item in columns.items() if "error" not in item}


def review_status(intake, runs, entries, incomplete):
    states = {intake["engine_health"], *(run["engine_health"] for run in runs)}
    health = "OK" if states == {"OK"} else "FAIL" if states == {"FAIL"} else "PARTIAL"
    errors = any(run["errors"] for run in runs)
    recovered = (intake["blocked"] and entries and not errors
                 and all(e.get("local_refs") and e["status"] in ("KEEP", "PRUNE")
                         and e.get("decision_source") in ("LOCAL_VERIFIED", "AGENT_EVIDENCE")
                         for e in entries))
    if recovered:
        return health, "OK", True
    failed = errors and not any(e["status"] != "UNKNOWN" for e in entries)
    status = ("FAIL" if failed or health == "FAIL" else
              "PARTIAL" if health != "OK" or incomplete or errors else "OK")
    return health, status, False
