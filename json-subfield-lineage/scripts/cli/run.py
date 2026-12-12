#!/usr/bin/env python3
"""亚字段血缘独立分析器（零服务依赖）。

只依赖标准库 + 随包附带的 sqlglot。不需要 FastAPI、不需要起服务、不需要前端。

用法：
  python3 run.py --sql etl.sql --table db.tbl [--column c1 --column c2] [--path '$.k1']
  python3 run.py --sql etl.sql --table db.tbl                  # 查该表在 SQL 中用到的全部字段
  python3 run.py --sql etl.sql --table db.tbl --all-keys       # 每个字段列出全部已观察键
  echo "$SQL" | python3 run.py --stdin --table db.tbl

参数：
  --sql PATH | --stdin        ETL SQL（文件或标准输入）
  --table A.B                 主表，必须与 SQL 中的写法一致
  --column NAME               只查这个字段；可重复；省略则查该表用到的全部字段
  --path PATH                 待判定亚字段；可重复；支持 "col.key" / "key" / "$.key"
  --all-keys                  每个字段都输出全部已观察键的结论（不只是点名路径）
  --dialect hive|spark        默认 hive
  --no-ingest                 跳过严格 CSV 容器解码（始终保留语句及任务边界）
  --schema PATH               完整目录需要 columns、complete、version、evidence 和对应列的 json_paths
  --out PATH                  结果写入 JSON 文件
  --quiet                     只输出结果，不输出进度
"""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "vendor"))
sys.path.insert(0, os.path.join(HERE, "engine"))
sys.path.insert(1, os.path.dirname(HERE))

import logging  # noqa: E402

import sqlglot  # noqa: E402
from ingest_audit import clean_for_review  # noqa: E402
from release_info import SQLGLOT_VERSION, VERSION

# sqlglot 会对 Hive 不支持的写法打 warning；那不影晌结果，默认压掉
logging.getLogger("sqlglot").setLevel(logging.ERROR)

SUPPORTED_SQLGLOT = SQLGLOT_VERSION


def analyse(sql, dialect, schemas):
    from app.services.subfield import analyze_subfields
    return analyze_subfields(sql, dialect, schemas)


def columns_of(result, table):
    inputs = [item for m in result.get("mappings", []) for item in m.get("inputs", [])]
    return list(dict.fromkeys(
        row["column"] for row in inputs + result.get("uses", []) + result.get("selector_inputs", [])
        if (row.get("source") or "").casefold() == table.casefold()
        and isinstance(row.get("column"), str) and row["column"]
    ))


def _assessment(sql, scanned, dialect, targets, schemas, facts, inventories, udf_sql, require_complete):
    from app.services.subfield_pruning import assess_pruning, opaque_path_sites
    return assess_pruning(sql, dialect, targets, schemas, inventories, facts.get("uses", []),
                          udf_sql=udf_sql, require_complete_key_inventory=require_complete,
                          source_facts=facts if sql == scanned else None,
                          written_path_sites=opaque_path_sites(scanned, dialect, facts))


def _file_positions(data, task):
    """Map local line, byte-independent character offsets and human-facing line references."""
    if isinstance(data, list):
        return [_file_positions(x,task) for x in data]
    if not isinstance(data, dict):
        return data
    out={}
    for key,value in data.items():
        if key in ("line", "line_start", "line_end") and type(value) is int:
            out[key]=value+task["line_start"]-1
        elif key in ("start", "end") and type(value) is int:
            out[key]=value+task["start"]
        elif key=="reason" and isinstance(value,str) and task["line_start"]>1:
            out[key]=re.sub(r"第 ?([0-9]+) ?行",lambda m:"第 %d 行" % (int(m[1])+task["line_start"]-1),value)
        else:
            out[key]=_file_positions(value,task)
    return out


def _summary(records, meta):
    return {"candidate_count":len(records), "inventory_complete":meta.get("inventory_complete",False),
            "decision_scope":meta["decision_scope"], "note":meta.get("note"), "entries":records,
            "column_evidence":meta.get("column_evidence",[]),
            "candidate_coverage":meta.get("candidate_coverage",{}),
            **{status.lower():[e["path"] for e in records if e["status"]==status]
               for status in ("KEEP","PRUNE","UNKNOWN")}}


def _execution_replay(sql):
    """Isolate physical execution settings while retaining every data-producing expression."""
    from app.services.subfield_result_parser import _observes_execution_layout, _statement_slices, parse_result_statements
    from sqlglot import Dialect
    from sqlglot.errors import SqlglotError
    try:
        slices = list(_statement_slices(sql, Dialect.get_or_raise("hive")))
    except (SqlglotError, ValueError):
        return None
    neutral = re.compile(r"SET\s+(?:(?:hive\.specify\.execution\.engine\.enforce\.name|hive\.execution\.engine)"
                         r"\s*=\s*(?:spark|hive|mr|tez)|spark\.sql\.parquet\.enableVectorizedReader\s*=\s*(?:true|false)"
                         r"|(?:mapreduce\.input\.fileinputformat\.split\.maxsize|spark\.sql\.adaptive\.shuffle\.targetPostShuffleInputSize"
                         r"|spark\.sql\.broadcastTimeout)\s*=\s*[1-9][0-9]{0,18})", re.I)
    parts = list(sql)
    changed = False
    for start, end in slices:
        if neutral.fullmatch(sql[start:end].strip()):
            parts[start:end] = [c if c in "\r\n" else " " for c in sql[start:end]]
            changed = True
    if not changed:
        return None
    normalized = "".join(parts)
    for dialect in ("hive", "spark"):
        statements, complete = parse_result_statements(normalized, dialect)
        if not complete or any(_observes_execution_layout(statement) for statement in statements):
            return None
    return normalized


def _task_results(a, task, text, scanned, schemas, inventories, udf_sql, facts, names):
    targets=[{"source":a.table,"column":name,"paths":a.path_map[name] if a.path_map else resolve_paths(a.path,name) or None}
             for name in names]
    if task["engine_health"]=="FAIL":
        return {t["column"]:_summary([
            {"source":a.table,"column":t["column"],"path":path,"status":"UNKNOWN","evidence":[],
             "reason":"未取得可评审的输出语句或任务边界，需恢复原始输入。","gaps":["INPUT_NOT_EVALUABLE"]}
            for path in (t["paths"] or [])],
            {"decision_scope":"EXPLICIT_PATHS" if t["paths"] else "OBSERVED_PATHS"}) for t in targets}
    def batch(ts):
        assessment=_assessment(text,scanned,a.dialect,ts,schemas or {},facts,inventories,udf_sql,
                               bool(a.require_complete_inventory))
        if a.all_keys and any(t["paths"] is not None for t in ts):
            # Preserve the automatic inventory gate for extra keys. Combining
            # targets before assessment would treat all observed paths as named.
            automatic = _assessment(text, scanned, a.dialect, [dict(t, paths=None) for t in ts],
                                    schemas or {}, facts, inventories, udf_sql, True)
            explicit = {(e["column"], e["path"]) for e in assessment["entries"]}
            assessment["entries"].extend(e for e in automatic["entries"]
                                         if (e["column"], e["path"]) not in explicit)
            for target, extra in zip(assessment["targets"], automatic["targets"]):
                target.update(decision_scope="EXPLICIT_AND_OBSERVED", note=extra.get("note"),
                              candidate_coverage=extra.get("candidate_coverage", {}))
        replayed = {}
        replay_gaps={"SESSION_SETTING_UNVERIFIED","ANALYSIS_INCOMPLETE"}
        if (a.path or a.path_map) and not udf_sql and not task["unresolved_template"] and any(
                replay_gaps.intersection(e.get("gaps", ())) for e in assessment["entries"]):
            replay_sql = _execution_replay(text)
            if replay_sql:
                for dialect in ("hive", "spark"):
                    try:
                        checked = _assessment(replay_sql, replay_sql, dialect, ts, schemas or {}, {},
                                              inventories, None, bool(a.require_complete_inventory))
                    except (sqlglot.errors.SqlglotError, ValueError, RecursionError):
                        break
                    replayed[dialect] = {(e["column"], e["path"]) for e in checked["entries"] if e["status"] == "PRUNE"}
        rows={}
        for e in assessment["entries"]:
            key = (e["column"], e["path"])
            if (e["status"]=="UNKNOWN" and replay_gaps.intersection(e.get("gaps", ())) and len(replayed) == 2
                    and all(key in keys for keys in replayed.values())):
                e = dict(e, status="PRUNE", reason="保留所有业务语句，Hive、Spark 分别回溯均排除该候选。",
                         decision_basis="DIALECT_REPLAY", replay_dialects=["hive", "spark"],
                         replay_sql_sha256=sha256(replay_sql.encode()).hexdigest(), gaps=[])
            elif task["structural_template"] and e["status"] in ("KEEP","PRUNE"):
                e = dict(e, provisional_status=e["status"], provisional_reason=e["reason"],
                         status="UNKNOWN", reason="存在未实例化的输入模板，须用该实例的编译 SQL 或实际参数复核。",
                         gaps=list(dict.fromkeys([*e.get("gaps", []), "UNRESOLVED_TEMPLATE"])))
            elif task["engine_health"] == "PARTIAL" and e["status"] == "PRUNE" and not (
                    task["unresolved_template"] and not task["structural_template"]):
                e = dict(e, status="UNKNOWN", reason="任务输入仅部分覆盖，须补全后复核该路径。",
                         gaps=list(dict.fromkeys([*e.get("gaps", []), "ANALYSIS_INCOMPLETE"])))
            rows.setdefault(e["column"],[]).append(e)
        results = {}
        for meta in assessment["targets"]:
            result = _summary(rows.get(meta["column"], []), meta)
            if task["structural_template"]:
                result["column_evidence"] = [
                    dict(fact, provisional_status=fact["status"], status="UNKNOWN")
                    if fact.get("status") in ("KEEP","PRUNE") else fact
                    for fact in result["column_evidence"]]
            results[meta["column"]] = _file_positions(result,task)
        return results
    if not targets:
        return {}
    try:
        return batch(targets)
    except Exception as exc:
        if len(targets)==1:
            return {names[0]:{"error":f"{type(exc).__name__}: {exc}"}}
    recovered={}
    for target in targets:
        try:
            recovered.update(batch([target]))
        except Exception as exc:
            recovered[target["column"]]={"error":f"{type(exc).__name__}: {exc}"}
    return recovered


def _multi_summary(reports):
    names=dict.fromkeys(name for task in reports for name in task["columns"])
    merged={}
    for name in names:
        by_path={}
        column_evidence=[]
        omitted=False
        for task in reports:
            result=task["columns"].get(name,{})
            column_evidence.extend(dict(e,task_id=task["id"]) for e in result.get("column_evidence",[]))
            omitted |= bool(result.get("candidate_coverage",{}).get("omitted_reparse_carriers"))
            for e in result.get("entries",[]):
                by_path.setdefault(e["path"],[]).append((task["id"],e))
        entries=[]
        for path, items in by_path.items():
            keeps=[(tid,e) for tid,e in items if e["status"]=="KEEP"]
            selected=keeps or [(tid,e) for tid,e in items if e["status"]=="UNKNOWN"]
            row=dict((selected or items)[0][1])
            row["evidence"]=[dict(proof,task_id=tid) for tid,e in selected for proof in e["evidence"]]
            if not keeps:
                row.update(status="UNKNOWN",reason="独立任务的阴性结论按 task_reports 分别查看。",
                           gaps=list(dict.fromkeys(g for _,e in items for g in e.get("gaps",[])))+["MULTI_TASK_SCOPE"])
            entries.append(row)
        merged[name]=_summary(entries,{"decision_scope":"MULTI_TASK_REVIEW","column_evidence":column_evidence,
                                       "candidate_coverage":{"omitted_reparse_carriers":omitted}})
    return merged


def resolve_paths(values, column):
    out = []
    for v in values or []:
        t = (v or "").strip()
        if not t:
            continue
        if column and (t.startswith(column + ".") or t.startswith(column + "[")):
            t = t[len(column):]
        if not t.startswith("$"):
            t = "$" + t if re.match(r"^[.\[]", t) else "$." + t
        if t not in out:
            out.append(t)
    return out


def main(argv=None):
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
        with open(a.path_map, encoding="utf-8") as stream:
            a.path_map = json.load(stream)
        if (not isinstance(a.path_map, dict) or not a.path_map
                or any(not col or not isinstance(paths, list) or not paths
                       or any(not isinstance(p, str) or not p.startswith("$") for p in paths)
                       for col,paths in a.path_map.items())):
            ap.error("--path-map 应为非空的 {列名: [路径,...]}")
        a.column = list(a.path_map)

    if sqlglot.__version__ != SUPPORTED_SQLGLOT:
        sys.exit(f"sqlglot 版本不符：需要 {SUPPORTED_SQLGLOT}，实际 {sqlglot.__version__}")

    if a.stdin:
        raw = sys.stdin.read()
    elif a.sql:
        try:
            raw = open(a.sql, encoding="utf-8", newline="").read()
        except OSError as exc:
            sys.exit(f"读不到 SQL 文件：{a.sql}（{exc.strerror}）")
        except UnicodeError as exc:
            sys.exit(f"SQL 文件无法按 UTF-8 解码：{a.sql}（{exc}）")
    else:
        sys.exit("需要 --sql 或 --stdin")

    schemas = json.load(open(a.schema, encoding="utf-8")) if a.schema else None
    # 键目录：{表: {列: [路径...]}}，来自 --schema 里每个表的 json_paths
    inventories = {}
    if schemas:
        for rel, spec in schemas.items():
            if not isinstance(spec, dict):
                continue
            paths = spec.get("json_paths")
            if isinstance(paths, dict):
                inventories[rel] = {k: v for k, v in paths.items() if isinstance(v, list)}
    udf_sql = open(a.udf_sql, encoding="utf-8").read() if a.udf_sql else None

    inspection=clean_for_review(raw,a.dialect,decode_container=not a.no_ingest,udf_sql=udf_sql)
    tasks=inspection["task_ranges"]
    report={"tool":"subfield-lineage-cli","package_version":VERSION,
            "sqlglot":sqlglot.__version__,"dialect":a.dialect,"table":a.table,
            "blocks":len(tasks),"ingest":inspection["strategies"],"columns":{},
            "notes":list(inspection["notes"]),"engine_health":inspection["engine_health"],
            "statement_count":inspection["statement_count"],"complete":inspection["complete"],
            "needs_agent_cleaning":inspection["needs_agent_cleaning"],
            "unresolved_template":inspection["unresolved_template"],
            "template_sites":[site for task in tasks for site in task["template_sites"]],
            "line_map":inspection["line_map"], "freemarker":inspection["freemarker"]}
    if not a.quiet:
        print(f"# 引擎健康状态 {report['engine_health']}，输入处理 {report['ingest'] or ['原文']}，任务数 {len(tasks)}",
              file=sys.stderr)
    blocks=[]
    for task in tasks:
        lo,hi=task["start"],task["end"]
        text=inspection["sql"][lo:hi]
        scanned=inspection["scan_sql"][lo:hi]
        try:
            facts=analyse(scanned,a.dialect,schemas) if task["engine_health"]!="FAIL" else {}
        except Exception as exc:
            facts={}
            report["notes"].append(f"任务 {task['id']} 的原文读点发现失败：{type(exc).__name__}")
            if report["engine_health"]=="OK":
                report["engine_health"]="PARTIAL"
        if (("[*]" in scanned or (re.search(r"\bjoin\b", scanned, re.I)
                                  and re.search(r"\bget_json_object\b", scanned, re.I)))
                and (a.all_keys or not (a.path_map or a.path)) and task["engine_health"] != "FAIL"):
            # Discover omitted wildcard and JOIN predicate source columns,
            # then ask the normal demand walker to decide the live paths.
            from scan_sql import scan
            try:
                audit = scan(scanned, a.dialect, a.table, schemas, facts=facts)
                facts["selector_inputs"] = [p for p in audit["occurrences"]
                                            if p.get("path") and (p.get("selector_path") or p.get("role")=="ON")]
                if audit["errors"]:
                    report["notes"].extend(audit["errors"])
                    report["engine_health"] = "PARTIAL"
            except (sqlglot.errors.SqlglotError, ValueError, RecursionError) as exc:
                report["notes"].append(f"任务 {task['id']} 的通配符或关联条件列发现失败，{type(exc).__name__}")
                report["engine_health"] = "PARTIAL"
        blocks.append((task,text,scanned,facts))
    known=list(dict.fromkeys(name for *_,result in blocks for name in columns_of(result,a.table)))
    names=list(dict.fromkeys(a.column)) if a.column else known
    if a.path and not a.column:
        prefixes={v.strip().split(".")[0].split("[")[0] for v in a.path}
        inferred=[n for n in known if n in prefixes]
        if len(inferred)!=1:
            sys.exit("无法从路径前缀唯一确定目标列，请显式指定 --column。")
        names=inferred
    task_reports=[]
    for task,text,scanned,facts in blocks:
        # A table-wide scan discovers each independent task's own columns.
        picked=names if (a.column or a.path) else columns_of(facts,a.table)
        cols=_task_results(a,task,text,scanned,schemas,inventories,udf_sql,facts,picked)
        public={k:task[k] for k in ("id","line_start","line_end","engine_health","statement_count","unresolved_template","template_sites","notes")}
        failed=[name for name,col in cols.items() if "error" in col]
        if failed:
            public["engine_health"]="FAIL" if len(failed)==len(cols) else "PARTIAL"
            public["notes"]=public["notes"]+["逐列评审失败："+"、".join(failed)]
            report["notes"].append(f"任务 {task['id']} 的逐列评审失败："+ "、".join(failed))
        for name,col in cols.items():
            if col.get("candidate_coverage",{}).get("omitted_reparse_carriers"):
                report["notes"].append(f"任务 {task['id']} 的 {name} 有额外候选未枚举，请核对再解析、数组与函数输入")
        task_reports.append(dict(public,columns=cols))
    if task_reports and all(task["engine_health"]=="FAIL" for task in task_reports):
        report["engine_health"]="FAIL"
    elif any(task["engine_health"]!="OK" for task in task_reports):
        report["engine_health"]="PARTIAL"
    report["complete"] &= report["engine_health"]=="OK"
    if len(task_reports)>1:
        report["task_reports"]=task_reports
        report["columns"]=_multi_summary(task_reports)
    else:
        report["columns"]=task_reports[0]["columns"]
    if not names:
        report["notes"].append(f"当前解析未绑定到 {a.table} 的源列，核对任务原文或显式指定源列复核")
    exit_status=3 if report["engine_health"]=="FAIL" else 0 if names else 2
    if report["engine_health"]!="OK" or not names:
        for note in report["notes"]:
            print(note,file=sys.stderr)

    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2)

    if not a.quiet:
        print(f"\n表 {a.table}（方言 {a.dialect}）")
        for name, data in report["columns"].items():
            if "error" in data:
                print(f"  {name:<24} 失败：{data['error']}")
                continue
            print(f"  {name:<24}候选 {data['candidate_count']:<3}"
                  f"不可剪 {len(data['keep']):<3}可剪 {len(data['prune']):<3}不确定 {len(data['unknown'])}"
                  f"  [{data['decision_scope']}]")
            if data.get("note"):
                print(f"      ⚠ {data['note']}")
            for kind, lab in (("keep", "不可剪"), ("prune", "可剪"), ("unknown", "不确定")):
                for p in data[kind]:
                    print(f"      {lab:<4}{p}")
    return exit_status


if __name__ == "__main__":
    raise SystemExit(main())
