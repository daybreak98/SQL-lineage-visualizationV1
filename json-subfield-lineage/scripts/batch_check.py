"""Build a source-specific candidate inventory and measure final task/key decisions offline."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from review import HERE, add_candidates, read_json, save
from engine_request import load_request
from review_health import _validated_output
from release_info import VERSION
from prepare_input import stable_hash
from ingest_audit import clean_for_review
from parameters import replay
from scan_sql import scan
from app.services.subfield_pruning import decode_candidate, render_path
from app.services.subfield_result_demands import JSON_REPARSE, collect_result_demands
from app.services.subfield_result_parser import parse_result_statements
from sqlglot.errors import SqlglotError

AUTO_CANDIDATE_REF = "本批次同一源表的原文取键，见 inventory-evidence.json"


def discover(path, args):
    source_ref = path.relative_to(args.sql_dir).as_posix()
    digest = None
    found = []
    issues = []
    try:
        original = path.read_bytes()
        digest = sha256(original).hexdigest()
        intake = clean_for_review(original.decode("utf-8-sig"), args.dialect)
        if source_ref in args.parameter_sets:
            values=args.parameter_sets[source_ref]["values"]
            intake=clean_for_review(replay(intake["sql"],args.dialect,values),args.dialect)
        if intake["engine_health"] == "FAIL" or len(intake["task_ranges"]) != 1:
            issues = intake["notes"] or ["需要单任务 SQL"]
        else:
            audit = scan(intake["scan_sql"], args.dialect, args.table)
            issues = audit["errors"]
            for row in audit["occurrences"]:
                if ((row.get("source") or "").casefold() == args.table.casefold() and row.get("column")
                        and row.get("path_kind") != "written_argument" and decode_candidate(row.get("path"))):
                    found.append((row["column"], row["path"], row["line"]))
            if found and any(not row.get("source") and row.get("input_path") for row in audit["occurrences"]):
                # A CTE may name the intermediate split part. Follow the output backwards
                # for these carriers so subsequent tasks also receive its derived keys.
                statements, complete = parse_result_statements(intake["sql"], args.dialect)
                for column in sorted({col for col,_,_ in found}):
                    demands=collect_result_demands(statements,args.table,column,source_schemas={},
                                                   script_complete=complete,spark=args.dialect=="spark")
                    for read in demands["reads"]:
                        if JSON_REPARSE in read["path"]:
                            spelling=render_path(read["path"])
                            if decode_candidate(spelling):
                                found.append((column,spelling,read.get("line")))
    except (ValueError, OSError, RecursionError, SqlglotError) as exc:
        issues = [str(exc)]
    return source_ref, digest, found, issues


def score(gold, decisions, hashes=None, instances=None):
    """Gold labels are supplied independently; missing keys and failed tasks stay in the denominator."""
    if not isinstance(gold, list):
        raise ValueError("金标须为逐项记录的 JSON 数组")
    seen = set()
    counts = {label:Counter() for label in ("KEEP", "PRUNE")}
    misses = []
    for row in gold:
        key = row["sql"], row["column"], row["path"]
        label = row["status"]
        if key in seen or label not in counts:
            raise ValueError(f"重复金标或无效标签 {key!r}")
        seen.add(key)
        result = decisions.get(key, "MISSING")
        if hashes is not None and row.get("sha256") and key[0] in hashes and row["sha256"] != hashes[key[0]]:
            result = "VERSION_MISMATCH"
        # An unchanged SQL template alone cannot identify a rendered instance.
        # Retain legacy labels for ordinary non-parameterized tasks.
        if instances is not None and key[0] in instances and result not in ("VERSION_MISMATCH", "MISSING"):
            task = instances[key[0]]
            extra = task.get("supplement", {})
            if key[2] in extra.get("accepted_keys", {}).get(key[1], ()):
                task = extra
            fields = ("sql_sha256", "params_ref", "params_sha256", "instance_sha256", "context_sha256",
                      "table", "dialect", "scope")
            if any(field in row and row[field] != task.get(field) for field in fields):
                result = "VERSION_MISMATCH"
            elif task.get("params_ref") and not (
                    row.get("instance_sha256") or row.get("context_sha256") or
                    (row.get("sql_sha256") and row.get("params_ref"))):
                result = "INSTANCE_UNVERIFIED"
            elif task.get("review_health") == "FAIL":
                result = "FAILED"
            elif result == "PRUNE" and task.get("review_health", "OK") != "OK":
                result = "UNVERIFIED_PRUNE"
        counts[label][result] += 1
        if result != label:
            misses.append({**row, "actual":result})
    metrics = {}
    for label, matrix in counts.items():
        n = sum(matrix.values())
        predicted = sum(c[label] for c in counts.values())
        metrics[label] = {"gold":n,"correct":matrix[label],"recall":matrix[label]/n if n else None,
                          "precision_on_labeled":matrix[label]/predicted if predicted else None,
                          "outcomes":dict(matrix)}
    return {"classes":metrics, "misses":misses}


def group_keys(keys):
    grouped = defaultdict(list)
    for column, path in sorted(keys):
        grouped[column].append(path)
    return dict(grouped)


def verify_report(directory, data, args, source_ref, path, inventory, candidate_ref):
    """Bind decisions used for coverage and scoring to this invocation and its saved evidence."""
    provenance = read_json(directory/"provenance.json")
    original = sha256(path.read_bytes()).hexdigest()
    params = args.parameter_sets.get(source_ref, {})
    expected = {"source_ref":source_ref, "table":args.table, "dialect":args.dialect,
                "package_version":VERSION, "original_sha256":original,
                "sql_sha256":sha256((directory/"analysis.sql").read_bytes()).hexdigest(),
                "supplied_keys_sha256":stable_hash(sorted({(c,p) for c,paths in inventory.items() for p in paths}))}
    if (not isinstance(provenance,dict) or not data.get("context_sha256")
            or data["context_sha256"] != provenance.get("context_sha256")
            or any(data.get(k) != v or provenance.get(k) != v for k,v in expected.items())
            or sha256((directory/"original.sql").read_bytes()).hexdigest() != original
            or provenance.get("candidate_ref") != (candidate_ref if inventory else None)
            or provenance.get("params_ref") != params.get("source")
            or (params and stable_hash(read_json(directory/"parameters.json")) != stable_hash(params["values"]))):
        raise ValueError("任务报告、原文或参数与本次输入不符")
    if not isinstance(data.get("runs"),list) or not data["runs"] or data["runs"] != provenance.get("runs"):
        raise ValueError("引擎调用清单缺失或与存档不符")
    records = {run["file"]:run for run in data["runs"]}
    if data["engine_health"] != "OK" and data["review_health"] == "OK" and not data.get("local_recovery"):
        raise ValueError("引擎降级且缺少局部核验")
    runs = {}
    comparisons = None
    for entry in data["entries"]:
        status = entry["status"]
        if status == "UNKNOWN" or (status == "PRUNE" and data["review_health"] != "OK"):
            continue
        col, key = entry["column"], entry["path"]
        if entry.get("decision_source") in ("AGENT_EVIDENCE", "LOCAL_VERIFIED"):
            if comparisons is None:
                saved = read_json(directory/"comparison.json")
                if not isinstance(saved,list) or saved != data["comparison"]:
                    raise ValueError("复核结论与存档不符")
                comparisons = {(row["column"],row["path"]):row for row in saved}
            row = comparisons.get((col,key), {})
            if (row.get("entry_id") != entry["id"] or row.get("final_status") != status
                    or row.get("verdict") != entry["decision_source"] or not entry.get("decision_ref")
                    or row.get("decision_ref") != entry["decision_ref"]):
                raise ValueError(f"{col} {key} {status} 缺少对应的独立核验记录")
        else:
            name, index = entry.get("run"), entry.get("index")
            if (name not in ("observed.json", "explicit-001.json") or type(index) is not int or index < 0
                    or entry.get("engine_status") != status or (status == "PRUNE" and data["engine_health"] != "OK")):
                raise ValueError(f"{col} {key} {status} 缺少有效引擎记录")
            if name not in runs:
                runs[name] = _validated_output(directory/name,args.table,args.dialect)
                flags = ["--all-keys"] if name == "observed.json" else ["--path-map","explicit-paths.json"]
                argv = ["--sql","analysis.sql","--table",args.table,"--dialect",args.dialect,"--no-ingest",*flags]
                try:
                    digest = load_request(argv, directory)[4]
                except SystemExit as exc:
                    raise ValueError("无法核对引擎输入与候选范围") from exc
                if records[name].get("input_sha256") != digest or runs[name].get("input_sha256") != digest:
                    raise ValueError("引擎输入摘要缺失或与本次分析范围不符，请用同版引擎重新生成报告")
            run = runs[name]
            raw = run["columns"][col]["entries"][index]
            if (run["engine_health"] == "FAIL" or (status == "PRUNE" and run["engine_health"] != "OK")
                    or raw["path"] != key or raw["status"] != status):
                raise ValueError(f"{col} {key} {status} 与引擎记录不符")


def run_task(job, args, base, inventory, *, supplement=False):
    i, path = job
    source_ref = path.relative_to(args.sql_dir).as_posix()
    directory = base / f"task-{i:04d}"
    candidates = base / "known_keys.json"
    candidate_ref = args.candidate_ref or AUTO_CANDIDATE_REF
    if supplement:
        # Replay only the delta against the frozen input. Never rebind a blind
        # assessment to a different candidate inventory, or overwrite its files.
        path = directory / "original.sql"
        candidates = base / (directory.name + "-delta.json")
        directory = base / (directory.name + "-supplement")
        save(candidates, inventory)
        candidate_ref = "本批次逐任务发现的补充候选，见 effective_keys.json"
    cmd = [sys.executable, "-B", str(HERE/"review.py"), "--sql", str(path), "--table", args.table,
           "--dialect", args.dialect, "--source-ref", source_ref, "--out-dir", str(directory)]
    claim_files = [(flag, root / (source_ref+".json")) for flag,root in (
        ("--assessment",args.assessments_dir),("--follow-up",args.follow_ups_dir)) if root]
    mode = "ENGINE_ONLY"
    for flag, claim_file in claim_files:
        if not supplement and claim_file.is_file():
            cmd.extend([flag,str(claim_file)])
            mode = "AGENT_REVIEW"
    if mode=="ENGINE_ONLY":
        cmd.append("--engine-only")
    if inventory:
        cmd.extend(["--candidates",str(candidates),"--candidate-ref",candidate_ref])
    if source_ref in args.parameter_sets:
        params=args.parameter_sets[source_ref]
        cmd.extend(["--params",json.dumps(params["values"],ensure_ascii=False),"--params-ref",params["source"]])
    # One interrupted subprocess or malformed report should not discard the
    # other jobs' completed artifacts when the temporary batch directory closes.
    done = None
    try:
        done = subprocess.run(cmd, capture_output=True, text=True)
        report = directory/"agent-review.json"
        data = read_json(report) if report.is_file() else {}
        preflight = directory/"preflight.json"
        metadata = data or (read_json(preflight) if preflight.is_file() else {})
        if not isinstance(data,dict) or not isinstance(metadata,dict):
            raise ValueError("任务报告必须是 JSON 对象")
        entries = data["entries"] if data else []
        if not isinstance(entries,list) or (data and any(
                data.get(field) not in ("OK","PARTIAL","FAIL") for field in ("review_health","engine_health"))):
            raise ValueError("任务报告逐键结果或健康状态无效")
        decisions = {}
        for item in entries:
            key = source_ref, item["column"], item["path"]
            if (not all(isinstance(part,str) and part for part in key) or key in decisions
                    or not key[2].startswith("$") or item["status"] not in ("KEEP","PRUNE","UNKNOWN")):
                raise ValueError("任务报告包含重复键、无效路径或无效状态")
            decisions[key] = item["status"]
        if data and (data["review_health"] == "OK" or "KEEP" in decisions.values()):
            verify_report(directory,data,args,source_ref,path,inventory,candidate_ref)
        if done.returncode:
            status = directory/"status.txt"
            error = (status.read_text(encoding="utf-8", errors="replace") if status.is_file() else done.stderr)[-2000:]
    except (OSError,ValueError,KeyError,TypeError,IndexError,RecursionError) as exc:
        return {"sql":source_ref,"sha256":None,"instance_sha256":None,"directory":directory.name,
                "exit_code":done.returncode if done else None,"review_mode":mode,
                "review_health":"FAIL","engine_health":"FAIL","counts":{},
                "error":f"{type(exc).__name__}: {exc}"}, {}
    counts = Counter(decisions.values())
    params = args.parameter_sets.get(source_ref, {})
    identity = {"sql":source_ref, "table":args.table, "dialect":args.dialect, "scope":"ALL_TASK_OUTPUTS",
                "sha256":metadata.get("original_sha256"), "sql_sha256":metadata.get("sql_sha256"),
                "params_ref":params.get("source"), "params_sha256":stable_hash(params["values"]) if params else None}
    engine_health = data.get("engine_health", "FAIL")
    health = data.get("review_health", engine_health)
    if not data or health not in {"OK", "PARTIAL", "FAIL"} or (done.returncode and health == "OK"):
        health = "FAIL"
    row = {**identity,"directory":directory.name,"exit_code":done.returncode,
           "instance_sha256":stable_hash(identity) if identity["sql_sha256"] else None,
           "context_sha256":data.get("context_sha256"), "review_health":health,
           "engine_health":engine_health,"review_mode":mode,"counts":dict(counts)}
    if done.returncode:
        row["error"] = error
    elif not data:
        row["error"] = "未取得逐任务复核报告"
    return row, decisions


def complete_task(job, first, expected, args, base):
    row, decisions = first
    ref = row["sql"]
    missing = expected - {(col, path) for _, col, path in decisions}
    # Keep original statuses for scoring/audit. Only a healthy run can
    # contribute negative evidence to the cross-task reduction.
    blocked = {(c,p) for (_,c,p),s in decisions.items() if s == "PRUNE" and row["review_health"] != "OK"}
    if missing and row["review_health"] != "FAIL":
        extra, replayed = run_task(job, args, base, group_keys(missing), supplement=True)
        row["supplement"] = extra
        if extra["review_health"] != "FAIL" and (
                not row["instance_sha256"] or row["instance_sha256"] != extra["instance_sha256"]):
            extra.update(review_health="FAIL", error="补查输入与首轮实例不一致")
        if extra["review_health"] != "FAIL":
            # A fresh review may also enumerate old keys automatically. Accept
            # only the requested missing cells, including explicit UNKNOWNs.
            accepted = set()
            for col, path in missing:
                key = ref, col, path
                if key in replayed:
                    decisions[key] = replayed[key]
                    accepted.add((col,path))
                    if replayed[key] == "PRUNE" and extra["review_health"] != "OK":
                        blocked.add((col,path))
            extra["accepted_keys"] = group_keys(accepted)
        row["baseline_counts"] = row["counts"]
        row["counts"] = dict(Counter(decisions.values()))
    row["missing_keys"] = len(expected) - len(decisions)
    if blocked:
        row["unverified_prunes"] = group_keys(blocked)
    health = row["review_health"]
    if health == "OK" and (row["missing_keys"] or row.get("supplement", {}).get("review_health", "OK") != "OK"):
        health = "PARTIAL"
    row["delivery_health"] = health
    return row, decisions


def coverage(expected, rows, decisions):
    """Reduce within the submitted tasks only. A missing task is never a negative witness."""
    blocked = {(col,path) for row in rows for col,paths in row.get("unverified_prunes",{}).items()
               for path in paths}
    results = []
    for col, path in sorted(expected):
        tasks = defaultdict(list)
        for row in rows:
            key = row["sql"], col, path
            tasks[decisions.get(key, "MISSING")].append(row["sql"])
        status = "UNKNOWN"
        if tasks.get("KEEP"):
            status = "KEEP"
        elif rows and (col,path) not in blocked and len(tasks.get("PRUNE", ())) == len(rows):
            status = "PRUNE"
        results.append({"column":col,"path":path,"status":status,"tasks":dict(tasks)})
    return results


def main():
    ap = argparse.ArgumentParser(description="批量取正式引擎结果。输入单任务 SQL 目录，自动收集同表键并逐任务复判。")
    ap.add_argument("--sql-dir",type=Path,required=True)
    ap.add_argument("--table",required=True)
    ap.add_argument("--dialect",choices=["hive","spark"],required=True)
    ap.add_argument("--out-dir",type=Path,required=True)
    ap.add_argument("--candidates",type=Path,help="使用已有同表候选清单，可省去发现遍历")
    ap.add_argument("--candidate-ref")
    ap.add_argument("--params-by-task",type=Path,help="按 SQL 相对路径提供实例参数，每项含 source 和 values")
    ap.add_argument("--assessments-dir",type=Path,help="逐任务首次预判目录，例如 jobs/a.sql 对应 jobs/a.sql.json")
    ap.add_argument("--follow-ups-dir",type=Path,help="逐任务后续复核目录，命名同 --assessments-dir")
    ap.add_argument("--gold",type=Path,help="金标含 sql（相对路径）、column、path、status。参数任务需 instance_sha256 或 sql_sha256 和 params_ref")
    ap.add_argument("--inventory-only",action="store_true")
    ap.add_argument("--jobs",type=int,default=2)
    a = ap.parse_args()
    if any(path and not path.is_dir() for path in (a.assessments_dir, a.follow_ups_dir)):
        ap.error("逐任务预判或补查目录不存在")
    a.parameter_sets=read_json(a.params_by_task) if a.params_by_task else {}
    if (not isinstance(a.parameter_sets,dict) or any(not isinstance(row,dict)
            or not isinstance(row.get("source"),str) or not row["source"].strip()
            or not isinstance(row.get("values"),dict) or not row["values"] for row in a.parameter_sets.values())):
        ap.error("每份 SQL 的参数需包含实例来源 source 和非空参数映射 values")
    if a.jobs < 1 or bool(a.candidates) != bool(a.candidate_ref):
        ap.error("并发数须为正整数，外部候选与 --candidate-ref 需配对")
    out = a.out_dir.resolve()
    files = sorted(p for p in a.sql_dir.rglob("*.sql") if p.is_file() and out not in p.resolve().parents)
    if not files:
        ap.error("输入目录中需要单任务 *.sql 文件，输出目录请与输入根目录分开")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        ap.error("结果目录须为空或尚未创建")
    gold = read_json(a.gold) if a.gold else None
    if gold is not None:
        score(gold, {})
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent, prefix=".batch-") as tmp:
        base = Path(tmp) / "results"
        base.mkdir()
        evidence = []
        if a.candidates:
            inventory = read_json(a.candidates)
            add_candidates(inventory, a.candidate_ref, defaultdict(list))
        else:
            inventory = defaultdict(set)
            for path in files:
                source_ref, digest, found, issues = discover(path,a)
                for column, key, _ in found:
                    inventory[column].add(key)
                evidence.append({"sql":source_ref,"sha256":digest,"reads":found,"issues":issues})
            save(base/"inventory-evidence.json",evidence)
            inventory = {column:sorted(keys) for column,keys in sorted(inventory.items())}
        save(base/"known_keys.json",inventory)
        failed = 0
        if not a.inventory_only:
            rows, decisions = [], {}
            jobs = list(enumerate(files,1))
            expected = {(col, path) for col, paths in inventory.items() for path in paths}
            with ThreadPoolExecutor(max_workers=a.jobs) as pool:
                first = list(pool.map(lambda job:run_task(job,a,base,inventory), jobs))
                # The SQL scan intentionally skips some paths (e.g. UDF arguments).
                # Only include claims that reached a task report with matching input.
                for _, statuses in first:
                    expected.update((col, path) for _, col, path in statuses)
                save(base/"effective_keys.json",group_keys(expected))
                for row, statuses in pool.map(
                        lambda job, initial: complete_task(job,initial,expected,a,base), jobs, first):
                    rows.append(row)
                    decisions.update(statuses)
                    failed += row["delivery_health"] != "OK"
            modes = {row["review_mode"] for row in rows}
            reduced = coverage(expected,rows,decisions)
            save(base/"coverage.json",{"table":a.table,"dialect":a.dialect,
                                       "scope":"SUBMITTED_TASKS_ONLY","keys":reduced})
            summary = {"mode":next(iter(modes)) if len(modes)==1 else "MIXED",
                       "table":a.table,"dialect":a.dialect,"tasks":rows,
                       "task_count":len(rows),"failed_tasks":failed,
                       "candidate_ref":(a.candidate_ref or AUTO_CANDIDATE_REF) if inventory else None,
                       "delivery_counts":dict(Counter(row["delivery_health"] for row in rows)),
                       "degraded_engine_tasks":sum(row["engine_health"] != "OK" or
                                                   row.get("supplement",{}).get("engine_health","OK") != "OK" for row in rows),
                       "discovery_issues":[item["sql"] for item in evidence if item["issues"]],
                       "effective_inventory_keys":len(expected),
                       "supplemented_tasks":sum("supplement" in row for row in rows),
                       "missing_task_keys":sum(row["missing_keys"] for row in rows),
                       "coverage_counts":dict(Counter(item["status"] for item in reduced)),
                       "inventory_keys":sum(map(len,inventory.values()))}
            if gold is not None:
                summary["metrics"] = score(gold, decisions, {row["sql"]:row["sha256"] for row in rows},
                                           {row["sql"]:row for row in rows})
            save(base/"summary.json",summary)
        os.rename(base,out)
    print(out/("known_keys.json" if a.inventory_only else "summary.json"))
    return 2 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
