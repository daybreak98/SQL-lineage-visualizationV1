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
from ingest_audit import clean_for_review
from parameters import replay
from scan_sql import scan
from app.services.subfield_pruning import decode_candidate, render_path
from app.services.subfield_result_demands import JSON_REPARSE, collect_result_demands
from app.services.subfield_result_parser import parse_result_statements


def discover(path, args):
    original = path.read_bytes()
    source_ref = path.relative_to(args.sql_dir).as_posix()
    found = []
    issues = []
    try:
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
    except (ValueError, OSError, RecursionError) as exc:
        issues = [str(exc)]
    return source_ref, sha256(original).hexdigest(), found, issues


def score(gold, decisions, hashes=None):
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


def run_task(job, args, base, inventory):
    i, path = job
    source_ref = path.relative_to(args.sql_dir).as_posix()
    directory = base / f"task-{i:04d}"
    cmd = [sys.executable, "-B", str(HERE/"review.py"), "--sql", str(path), "--table", args.table,
           "--dialect", args.dialect, "--source-ref", source_ref, "--out-dir", str(directory)]
    claim_files = [(flag, root / (source_ref+".json")) for flag,root in (
        ("--assessment",args.assessments_dir),("--follow-up",args.follow_ups_dir)) if root]
    mode = "ENGINE_ONLY"
    for flag, claim_file in claim_files:
        if claim_file.is_file():
            cmd.extend([flag,str(claim_file)])
            mode = "AGENT_REVIEW"
    if mode=="ENGINE_ONLY":
        cmd.append("--engine-only")
    if inventory:
        cmd.extend(["--candidates",str(base/"known_keys.json"),"--candidate-ref",
                    args.candidate_ref or "本批次同一源表的原文取键，见 inventory-evidence.json"])
    if source_ref in args.parameter_sets:
        params=args.parameter_sets[source_ref]
        cmd.extend(["--params",json.dumps(params["values"],ensure_ascii=False),"--params-ref",params["source"]])
    done = subprocess.run(cmd, capture_output=True, text=True)
    report = directory/"agent-review.json"
    data = read_json(report) if report.is_file() else {}
    counts = Counter(entry["status"] for entry in data.get("entries", ()))
    preflight=directory/"preflight.json"
    digest=data.get("original_sha256") or (read_json(preflight)["original_sha256"] if preflight.is_file() else None)
    row = {"sql":source_ref,"sha256":digest,"directory":directory.name,"exit_code":done.returncode,
           "engine_health":data.get("engine_health","FAIL"),"review_mode":mode,"counts":dict(counts)}
    if done.returncode:
        row["error"] = ((directory/"status.txt").read_text() if (directory/"status.txt").is_file() else done.stderr)[-2000:]
    decisions = {(source_ref,e["column"],e["path"]):e["status"] for e in data.get("entries", ())}
    return row, decisions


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
    ap.add_argument("--gold",type=Path,help="独立人工金标，每项含 sql（相对路径）、column、path、status")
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
    files = sorted(p for p in a.sql_dir.rglob("*.sql") if out not in p.resolve().parents)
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
        if a.candidates:
            inventory = read_json(a.candidates)
            add_candidates(inventory, a.candidate_ref, defaultdict(list))
        else:
            inventory = defaultdict(set)
            evidence = []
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
            with ThreadPoolExecutor(max_workers=a.jobs) as pool:
                for row, statuses in pool.map(lambda job:run_task(job,a,base,inventory),enumerate(files,1)):
                    rows.append(row)
                    decisions.update(statuses)
                    failed += bool(row["exit_code"])
            modes = {row["review_mode"] for row in rows}
            summary = {"mode":next(iter(modes)) if len(modes)==1 else "MIXED",
                       "table":a.table,"dialect":a.dialect,"tasks":rows,
                       "task_count":len(rows),"failed_tasks":failed,"candidate_ref":a.candidate_ref,
                       "inventory_keys":sum(map(len,inventory.values()))}
            if gold is not None:
                summary["metrics"] = score(gold, decisions, {row["sql"]:row["sha256"] for row in rows})
            save(base/"summary.json",summary)
        os.rename(base,out)
    print(out/("known_keys.json" if a.inventory_only else "summary.json"))
    return 2 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
