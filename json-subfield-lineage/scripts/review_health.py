"""Keep execution failures separate from semantic UNKNOWNs and verified local recovery."""
from hashlib import sha256
import json
import subprocess
import sys

from engine_request import load_request
from release_info import SQLGLOT_VERSION, VERSION


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("引擎结果含重名字段")
    return result


def _valid_proof(proof):
    return (isinstance(proof, dict) and isinstance(proof.get("reason"), str)
            and (proof.get("line") is None or type(proof["line"]) is int))


def _validated_output(path, table, dialect):
    output = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_fields)
    if (not isinstance(output, dict) or output.get("tool") != "subfield-lineage-cli"
            or output.get("table") != table
            or output.get("dialect") != dialect or output.get("sqlglot") != SQLGLOT_VERSION
            or output.get("package_version") != VERSION
            or output.get("engine_health") not in ("OK", "PARTIAL", "FAIL")
            or not isinstance(output.get("columns"), dict)):
        raise ValueError("引擎结果身份、版本或格式与请求不符")
    for col, item in output["columns"].items():
        if (not isinstance(item, dict) or ("entries" not in item and "error" not in item)
                or not isinstance(item.get("entries", []), list)):
            raise ValueError(f"{col} 缺少逐键结果")
        if "error" in item:
            if item.get("entries") or not isinstance(item["error"], str):
                raise ValueError(f"{col} 的列错误信息与返回记录不符")
            continue
        if (not isinstance(item.get("candidate_coverage"), dict)
                or not isinstance(item.get("column_evidence"), list)
                or not all(_valid_proof(proof) and isinstance(proof.get("kind"), str)
                           and "status" in proof and proof["status"] in (None, "KEEP", "PRUNE", "UNKNOWN")
                           for proof in item["column_evidence"])):
            raise ValueError(f"{col} 的列证据格式异常")
        seen = set()
        for entry in item.get("entries", []):
            if (not isinstance(entry, dict) or entry.get("column") != col
                    or not isinstance(entry.get("source"), str) or entry["source"].casefold() != table.casefold()
                    or entry.get("status") not in ("KEEP", "PRUNE", "UNKNOWN")
                    or not isinstance(entry.get("reason"), str)
                    or not isinstance(entry.get("evidence"), list)
                    or not all(_valid_proof(proof) for proof in entry["evidence"])
                    or not isinstance(entry.get("gaps", []), list)
                    or not all(isinstance(code, str) for code in entry.get("gaps", []))
                    or not isinstance(entry.get("path"), str) or entry["path"] in seen):
                raise ValueError(f"{col} 的逐键条目重复或格式异常")
            seen.add(entry["path"])
        if (item.get("candidate_count") != len(seen)
                or any(item.get(status.lower()) != [e["path"] for e in item["entries"] if e["status"] == status]
                       for status in ("KEEP", "PRUNE", "UNKNOWN"))):
            raise ValueError(f"{col} 汇总与逐键结果不符")
    return output


def run_engine(cli, base, argv, result_name, table, dialect, intake, full_task):
    run = {"file":result_name, "argv":argv, "returncode":None, "stderr":"",
           "engine_health":"FAIL", "errors":[]}
    errors = run["errors"]
    try:
        try:
            request, raw, _, _, run["input_sha256"] = load_request(argv, base)
            if full_task and sha256(raw.encode()).hexdigest() != intake["sql_sha256"]:
                raise ValueError("整段 SQL 已偏离本次预检快照")
        except SystemExit as exc:
            raise ValueError("引擎请求无效或输入不可读") from exc
        proc = subprocess.run([sys.executable, str(cli/"run.py"), *argv], cwd=base,
                              capture_output=True, text=True)
        run.update(returncode=proc.returncode, stderr=proc.stderr)
        if not (base/result_name).is_file():
            errors.append(f"未产生引擎结果（退出 {proc.returncode}）")
            return run, {}
        output = _validated_output(base/result_name, table, dialect)
        if output.get("input_sha256") != run["input_sha256"]:
            raise ValueError("引擎结果与本轮 SQL、参数或评审范围不匹配")
        if request.column and set(output["columns"]) - set(request.column):
            raise ValueError("引擎返回了请求范围外的列")
    except (OSError, ValueError, RecursionError) as exc:
        errors.append(f"执行或读取引擎结果失败，{exc}")
        return run, {}
    if proc.returncode not in (0, 2) or output["engine_health"] == "FAIL":
        if intake["blocked"] and full_task and proc.returncode == 3 and output["engine_health"] == "FAIL":
            run["preflight_blocked"] = True
        else:
            errors.append(f"引擎分析失败（退出 {proc.returncode}）")
        return run, {}
    columns = output["columns"]
    if proc.returncode == 2 and columns:
        errors.append("引擎退出码与返回的列结果不符")
        return run, {}
    if output["engine_health"] == "PARTIAL" and (not full_task or intake["engine_health"] == "OK"):
        errors.append("实际执行仅部分完成，请查看本轮引擎诊断")
        # If no individual column failed, the impact is not localized.
        if not any("error" in item for item in columns.values()):
            run["unverified_scope"] = True
    if request.column and not request.path_map:
        named = request.column[0]
        if named not in columns:
            run.setdefault("failed_columns", []).append(named)
            errors.append(f"缺少点名列 {named} 的分析结果")
    elif proc.returncode == 0 and not columns:
        run["unverified_scope"] = True
        errors.append("引擎返回成功但缺少所有列结果")
    for col, item in columns.items():
        if "error" in item:
            run.setdefault("failed_columns", []).append(col)
            errors.append(f"{col} 列分析失败，{item['error']}")
    if request.path_map:
        for col, paths in request.path_map.items():
            returned = {e["path"] for e in columns.get(col, {}).get("entries", [])}
            if returned - set(paths):
                errors.append(f"{col} 返回了点名范围外的键")
                columns.pop(col)
                continue
            missing = [path for path in paths if path not in returned]
            if missing:
                run.setdefault("missing_paths", {})[col] = missing
                errors.append(f"{col} 缺少 {len(missing)} 条点名结果")
    run["engine_health"] = "PARTIAL" if errors else output["engine_health"]
    if not full_task and run.get("unverified_scope"):
        return run, {}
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
