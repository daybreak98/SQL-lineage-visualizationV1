"""Run the bundled engine, audit independently observed paths and render a reproducible review."""
from __future__ import annotations

import argparse
from copy import copy
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import os
import tempfile
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
CLI = HERE / "cli"
sys.path[:0] = [str(CLI), str(CLI / "vendor"), str(CLI / "engine")]
from column_facts import column_facts
from render_report import render
from scan_sql import scan
from compare_agent import load_assessment, merge_follow_up, plan_diff, resolve_comparisons
from local_review import verify_probes
from prepare_input import prepare_input, stable_hash
from release_info import SQLGLOT_VERSION, VERSION
from review_health import review_status, run_engine
from sqlglot.errors import SqlglotError

def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))

def snapshot(path, destination):
    data = path.read_bytes()
    destination.write_bytes(data)
    return sha256(data).hexdigest(), data.decode("utf-8-sig")

def unique(values):
    return list(dict.fromkeys(values))

def add_candidates(source, origin, items):
    if not isinstance(source, dict):
        raise ValueError("候选文件格式应为 {列名: [JSON路径, ...]}")
    for col, paths in source.items():
        if not isinstance(col, str) or not col or not isinstance(paths, list):
            raise ValueError("请按列提供候选路径列表")
        for path in paths:
            if not isinstance(path, str) or not path.startswith("$"):
                raise ValueError("候选路径须使用原始 JSON 路径，以 $ 开头")
            items[(col, path)].append(origin)

def options():
    p = argparse.ArgumentParser(description="对一份 Hive/Spark SQL 的一张源表形成可重跑的亚字段评审")
    p.add_argument("--sql", required=True, type=Path, help="待分析 SQL。优先实际运行实例的渲染 SQL")
    p.add_argument("--original-sql", type=Path, help="渲染或格式还原前的原件")
    p.add_argument("--source-ref", help="任务版本、运行实例或文件来源")
    p.add_argument("--transform-ref", help="实际编译产物或可重复解码、渲染记录的来源")
    p.add_argument("--params", help="实例参数 JSON 文件路径或内联 JSON 对象")
    p.add_argument("--params-ref", help="实例参数取值的可回查来源")
    targets=p.add_mutually_exclusive_group(required=True)
    targets.add_argument("--table", help="指定一张实际读取的源表")
    targets.add_argument("--tables", help="逗号分隔的源表，逐表输出独立判定与总览")
    p.add_argument("--dialect", required=True, choices=["hive", "spark"])
    p.add_argument("--column", help="限定一列。不同列的独立候选可用 --candidates")
    p.add_argument("--path", action="append", default=[], help="用户点名的原始 JSON 路径，可重复，需 --column")
    p.add_argument("--candidates", type=Path, help="按源列提供有来源的候选，格式为 {列名: [路径,...]}")
    p.add_argument("--candidate-ref", help="候选清单的来源")
    p.add_argument("--schema", type=Path, help="经核对的表列元数据。json_paths 仅作候选")
    p.add_argument("--schema-ref", help="受信表结构的版本及来源")
    p.add_argument("--udf-sql", type=Path, help="经核验的真实 Hive 临时 SQL 宏定义")
    p.add_argument("--udf-ref", help="真实宏的注册、版本和取证来源")
    p.add_argument("--checks", type=Path, help="定向取证记录。带同一上下文、读点和结论依据的记录参与 Agent 复核")
    p.add_argument("--out-dir", required=True, type=Path)
    p.add_argument("--prepare-only",action="store_true",help="只生成清洗结果和盲判输入，不生成引擎逐键基线")
    p.add_argument("--engine-only",action="store_true",help="单看引擎，跳过 Agent 独立预判流程")
    p.add_argument("--assessment",type=Path,help="Agent 在看到本轮基线前写好的逐键预判")
    p.add_argument("--follow-up",type=Path,help="基线后追加的漏键或局部复核，与首次预判分开归档；沿用请求文件格式")
    p.add_argument("--agent-clean",type=Path,help="Agent 按原件整理的 SQL，和清洗凭据一起优先核验")
    p.add_argument("--clean-manifest",type=Path,help="Agent 清洗凭据")
    p.add_argument("--source-attestation",type=Path,help="来自独立可信渠道的调度编译制品记录")
    args = p.parse_args()
    if args.tables:
        args.tables=unique(t.strip() for t in args.tables.split(",") if t.strip())
        if not args.tables:
            p.error("--tables 至少需指定一张源表")
    if bool(args.agent_clean)!=bool(args.clean_manifest) or (args.agent_clean and args.original_sql):
        p.error("Agent 清洗需要 --agent-clean 与 --clean-manifest 配对，和 --original-sql 分开使用")
    if args.source_attestation and not (args.agent_clean or args.original_sql):
        p.error("制品记录须与待核验的编译 SQL 配套")
    if sum(map(bool,(args.engine_only,args.assessment or args.follow_up,args.prepare_only)))>1:
        p.error("准备输入、独立预判核验及仅看引擎三个模式请选择一个")
    if args.path and (not args.column or any(not x.startswith("$") for x in args.path)):
        p.error("--path 须以 $ 开头且与 --column 同用")
    if args.params and args.original_sql:
        p.error("实际编译结果和参数重放请选择一种输入方式")
    for file, ref in [(args.schema,args.schema_ref),(args.candidates,args.candidate_ref),(args.udf_sql,args.udf_ref),(args.original_sql,args.transform_ref),(args.params,args.params_ref)]:
        if bool(file) != bool(ref and ref.strip()):
            p.error("输入附件与对应的来源参数须成对提供，详见 --help")
    return args

def build(a, base):
    intake, sql, scan_text = prepare_input(a,base)
    original_hash, effective_hash = intake["original_sha256"], intake["sql_sha256"]
    engine_input = "analysis.sql"
    if intake["blocked"]:
        (base/"status.txt").write_text(intake["blocked"]+"\n",encoding="utf-8")
        if a.engine_only and a.agent_clean:
            flags=["--column",a.column] if a.column else []
            for path in a.path:
                flags.extend(["--path",path])
            diagnostic=subprocess.run([sys.executable,str(CLI/"run.py"),"--sql","agent-clean.sql",
                "--table",a.table,"--dialect",a.dialect,"--out","candidate-only.json","--quiet",*flags],
                cwd=base,capture_output=True,text=True)
            save(base/"candidate-only-scope.json",{"scope":"仅适用于 Agent 清洗副本。原任务未获核验",
                 "returncode":diagnostic.returncode,"stderr":diagnostic.stderr,"reason":intake["blocked"]})
        if not intake["local_review_available"]:
            return 3,"preflight.json"
    attachments = {}
    if a.params:
        attachments["parameters.json"] = sha256((base/"parameters.json").read_bytes()).hexdigest()
    supplied = defaultdict(list)
    if a.column:
        add_candidates({a.column:a.path}, "用户点名", supplied)
    extra_flags = []
    schemas = {}
    expanded_macros = set()
    checks_log = []
    if a.checks:
        attachments["checks.json"] = snapshot(a.checks, base/"checks.json")[0]
        checks_log = read_json(base/"checks.json")
        if not isinstance(checks_log,list) or not all(
                isinstance(row,dict) and row.get("bucket") in ("A","B","C","已取得")
                and all(isinstance(row.get(k),str) and row[k].strip() for k in ("source","finding"))
                for row in checks_log):
            raise ValueError("取证记录每项须含 bucket、source 和 finding")
    if a.candidates:
        attachments["candidates.json"] = snapshot(a.candidates, base/"candidates.json")[0]
        inventory=read_json(base/"candidates.json")
        if a.tables:
            if not isinstance(inventory,dict) or any(not isinstance(cols,dict) for cols in inventory.values()):
                raise ValueError("多表候选清单须按表名和列名分组")
            inventory=inventory.get(a.table,{})
        add_candidates(inventory, a.candidate_ref, supplied)
    if a.schema:
        attachments["schema-original.json"] = snapshot(a.schema, base/"schema-original.json")[0]
        schema = read_json(base/"schema-original.json")
        if not isinstance(schema, dict):
            raise ValueError("表结构文件应按表名组织")
        for rel, spec in schema.items():
            if not isinstance(spec,dict):
                raise ValueError("表结构声明应含 columns")
            schemas[rel] = {k:v for k,v in spec.items() if k != "json_paths"}
            schemas[rel].setdefault("version",a.schema_ref)
            schemas[rel].setdefault("evidence",a.schema_ref)
            if rel.casefold() == a.table.casefold():
                add_candidates(spec.get("json_paths", {}),"元数据附带候选（"+a.schema_ref+"）",supplied)
        save(base/"schema-columns.json",schemas)
        extra_flags += ["--schema","schema-columns.json"]
    if a.udf_sql:
        attachments["macros.sql"], macro = snapshot(a.udf_sql, base/"macros.sql")
        from app.services.subfield_result_parser import _read_external_macros
        from sqlglot import Dialect
        from sqlglot.tokens import TokenType
        reader = Dialect.get_or_raise("hive")
        verified_macros, parsed = _read_external_macros(macro, reader, True)
        statements = [[]]
        for token in reader.tokenize(sql):
            if token.token_type == TokenType.SEMICOLON:
                statements.append([])
            elif token.token_type not in (TokenType.STRING, TokenType.IDENTIFIER):
                statements[-1].append(token.text.casefold())
        rebinds = any(words and words[0] in ("create","drop","alter")
                      and ("function" in words or "macro" in words) for words in statements)
        if a.dialect!="hive" or not parsed or not verified_macros or rebinds:
            raise ValueError("外置定义只接受可解析的同版 Hive SQL 宏。脚本含函数或宏注册/变更时请按原件分析，保留注册顺序。")
        expanded_macros = set(verified_macros)
        extra_flags += ["--udf-sql","macros.sql"]

    input_evidence={name:sha256((base/name).read_bytes()).hexdigest()
                    for name in ("clean-manifest.json","source-attestation.json","parameters.json")
                    if (base/name).is_file()}
    supplied_digest = stable_hash(sorted(supplied))
    context = stable_hash({"source_ref":intake["source_ref"],"input_evidence":input_evidence,
                           "package_version":VERSION,"candidate_ref":a.candidate_ref,
                           "supplied_keys_sha256":supplied_digest,
                           "params_ref":a.params_ref,"transform_ref":a.transform_ref,"original":original_hash,"sql":effective_hash,
                           "schema":schemas,"udf":attachments.get("macros.sql"),"schema_ref":a.schema_ref,
                           "udf_ref":a.udf_ref,"column":a.column,"paths":sorted(set(a.path)),
                           "candidates":attachments.get("candidates.json"),"dialect":a.dialect,
                           "table":a.table,"scope":"ALL_TASK_OUTPUTS"})
    request={"task_ref":intake["source_ref"],"table":a.table,"dialect":a.dialect,"scope":"ALL_TASK_OUTPUTS",
             "package_version":VERSION,"supplied_keys_sha256":supplied_digest,
             "sql_sha256":effective_hash,"context_sha256":context,"requested_column":a.column,
             "requested_paths":list(a.path),"claims":[]}
    save(base/"assessment-request.json",request)
    (base/"next-step.txt").write_text(
        "Agent 先读 analysis.sql，根据自己的判断填写请求副本 claims，再以 --assessment 指向该副本。\n"
        "每项字段为 column、path、prediction（KEEP/PRUNE/UNKNOWN）、reason、evidence。"
        "每条 evidence 需给 line（从 1 开始）和 snippet（该行起始的真实片段）。"
        "已独立核实最终消费或全部消费者时，补充 basis（output_or_control / all_consumers）及可回查的 source。"
        "原文片段可独立运行时加 probe_sql: true；也可填还原了输入和消费位置的 SELECT。\n",
        encoding="utf-8")
    if intake["blocked"] and a.engine_only:
        return 3,"preflight.json"
    if a.prepare_only or (not a.engine_only and not a.assessment and not a.follow_up):
        if intake["blocked"]:
            return 3,"assessment-request.json"
        (base/"status.txt").write_text("AWAITING_AGENT_ASSESSMENT\n",encoding="utf-8")
        return 0,"assessment-request.json"
    def read_claims(path, filename):
        if a.tables:
            assessments=read_json(path)
            if not isinstance(assessments,dict) or a.table not in assessments:
                raise ValueError("多表预判文件缺少 "+a.table+" 的请求和 claims")
            save(base/filename,assessments[a.table])
        else:
            snapshot(path,base/filename)
        return load_assessment(base/filename,a.table,a.dialect,effective_hash,task_ref=intake["source_ref"],
                               column=a.column,sql_text=sql,context_sha256=context)
    assessment=read_claims(a.assessment,"assessment-frozen.json") if a.assessment else None
    if a.follow_up:
        assessment=merge_follow_up(assessment or request,read_claims(a.follow_up,"follow-up.json"))
    runs=[]
    gaps=[]
    observations={}
    origins=defaultdict(list)
    def invoke(label, flags, sql_input=engine_input):
        result_name=label+".json"
        argv=["--sql",sql_input,"--table",a.table,"--dialect",a.dialect,"--no-ingest",*extra_flags,*flags,"--out",result_name,"--quiet"]
        run, columns = run_engine(CLI,base,argv,result_name,a.table,a.dialect,intake,sql_input==engine_input)
        runs.append(run)
        gaps.extend(f"{label} {message}" for message in run["errors"])
        return columns

    def collect(results, label):
        for col, item in results.items():
            for index, entry in enumerate(item.get("entries",[])):
                if entry["source"].casefold()!=a.table.casefold() or entry["column"]!=col:
                    raise ValueError("引擎条目的来源与所属列不一致")
                observations[(col,entry["path"])]=(entry,label+".json",index)
    auto=invoke("observed",["--column",a.column,"--all-keys"] if a.column else ["--all-keys"])
    collect(auto,"observed")
    column_evidence={col:data["column_evidence"] for col,data in auto.items() if data.get("column_evidence")}
    for key in observations:
        origins[key].append("引擎自动发现")
    claim_columns={claim["column"] for claim in assessment["claims"]} if assessment else set()
    audit=scan(scan_text,a.dialect,a.table,schemas or None,review_columns=claim_columns)
    try:
        facts=column_facts(scan_text,a.dialect,a.table,schemas or None,native=column_evidence)
    except (SqlglotError, ValueError, RecursionError) as exc:
        facts={"facts":[],"known_columns":[],"bound_columns":[],"warnings":[f"整段源列定位失败：{type(exc).__name__}"]}
    mapping=intake.get("source_line_map")

    def original_line(line):
        return mapping[line-1] if mapping and type(line) is int and 1<=line<=len(mapping) else None

    for pos, raw in enumerate(audit["occurrences"], 1):
        raw["id"] = f"O{pos}"
        raw["original_line"] = original_line(raw.get("line"))
    for fact in facts["facts"]:
        fact["original_line"] = original_line(fact.get("line"))
    save(base/"scan.json",audit)
    save(base/"column-facts.json",facts)
    points=[]
    point_index=defaultdict(list)
    bound=set(facts["known_columns"])
    unbound=[]
    for p in audit["occurrences"]:
        if not p.get("source") or not p.get("column"):
            unbound.append(p)
        elif p["source"].casefold()==a.table.casefold() and (not a.column or a.column==p["column"]):
            bound.add(p["column"])
            points.append(p)
            if p.get("path"):
                key=(p["column"],p["path"])
                point_index[key].append(p)
                label="自定义函数的原文路径参数" if p.get("path_kind")=="written_argument" else "原文取键位置"
                origins[key].append(label)
    for key, labels in supplied.items():
        if not a.column or key[0]==a.column:
            origins[key].extend(labels)

    structural_template=any(task["structural_template"] for task in intake["task_ranges"])
    if structural_template:
        gaps.append("分析 SQL 含可影响结构或取键的模板，待实例输入核实")
    hard=["独立解析覆盖不足，按原文核对受影响的语句"] if audit["errors"] else []
    gaps.extend(hard)
    gaps.extend(facts.get("warnings",[]))
    if unbound:
        gaps.append("部分取键表达式的源列待核对，见 scan.json")
    source_present = a.table.casefold() in {rel.casefold() for rel in audit["tables"]}
    if not source_present:
        gaps.append("未确认目标源表在分析 SQL 中被读取，请核对库表名、视图及任务版本")
    whole_reads = {f["column"].casefold() for f in facts["facts"]
                   if f["kind"] in ("whole_output", "whole_with_default", "whole_usage")}
    keep_checks = {(r["column"].casefold(), r["path"]) for r in checks_log
                   if r["bucket"] == "已取得" and r.get("decision") == "KEEP"
                   and r.get("basis") == "output_or_control" and r.get("context_sha256") == context
                   and isinstance(r.get("column"), str) and isinstance(r.get("path"), str)
                   and type(r.get("line")) is int and r["line"] > 0}

    def gate(key, raw):
        col,path=key
        initial=raw.get("status")
        local=list(hard) if initial=="PRUNE" else []
        if initial in ("KEEP","PRUNE") and structural_template:
            local.append("存在可能改变取键或 SQL 结构的模板")
        if initial=="PRUNE":
            if any(r.get("unverified_scope") or (r["errors"] and r["engine_health"]=="FAIL")
                   or col in r.get("failed_columns", ()) for r in runs):
                local.append("该列的发现或复核未完整执行，待恢复后再判断剪枝")
            if (col.casefold(), path) in keep_checks:
                local.append("当前任务同一键有独立保留依据，请对照 checks.json 核对冲突")
            if col.casefold() in whole_reads:
                local.append("已定位同列的整值依赖，请核对逐键排除结论")
            catalogued = any(source != "用户点名" for source in supplied.get(key, ()))
            if col not in bound and not catalogued:
                local.append("缺少目标列归属或可核验的表结构")
            if not source_present:
                local.append("未确认目标源表在分析 SQL 中被读取")
        if not initial:
            local.append("未取得该路径的引擎条目")
        return ("UNKNOWN" if local else initial),local

    diff=plan_diff(assessment,observations,column=a.column,
                   gated_baseline={key: gate(key,value[0])[0] for key,value in observations.items()})
    for item in diff["rows"]:
        if item["agent_status"] is not None:
            origin="Agent 基线后补查" if item.get("phase")=="FOLLOW_UP" else "Agent 独立预判"
            origins[(item["column"],item["path"])].insert(0,origin)
    if assessment is not None:
        compared={(r["column"],r["path"]) for r in diff["rows"]}
        for (col,path),origin in origins.items():
            if (col,path) not in compared:
                diff["rows"].append({"column":col,"path":path,"agent_status":None,"baseline_status":None,
                                     "baseline_effective_status":None,"difference":"EXTRA_CANDIDATE",
                                     "reason":None,"evidence":[]})
                diff["by_column"].setdefault(col,[]).append(path)
        for row in diff["rows"]:
            baseline=observations.get((row["column"],row["path"]))
            row["baseline_run"]=baseline[1] if baseline else None
            row["baseline_index"]=baseline[2] if baseline else None
    checks=defaultdict(list)
    differences = {col:set(paths) for col,paths in diff["by_column"].items()}
    for key in origins:
        match=observations.get(key)
        difference = key[1] in differences.get(key[0], ())
        # Keep UNKNOWN agreement in statistics, but still resolve that key explicitly.
        if (difference or not match or match[0].get("status")=="UNKNOWN"
                or (assessment is None and key in supplied)):
            checks[key[0]].append(key[1])
    diff["explicit_checks"]=dict(checks)
    save(base/"difference-plan.json",diff)
    conflicts = {}
    if checks:
        save(base/"explicit-paths.json",dict(checks))
        label="explicit-001"
        updated=invoke(label,["--path-map","explicit-paths.json"])
        # In engine-only mode there are no comparison rows. Preserve the
        # first witness before replacing it with the explicit result.
        for col, item in updated.items():
            for row in item["entries"]:
                key = col, row["path"]
                old = observations.get(key)
                if old and {old[0]["status"], row["status"]} == {"KEEP", "PRUNE"}:
                    conflicts[key] = old
        if conflicts:
            message = f"自动发现与显式复核有 {len(conflicts)} 项保留和剪枝结论冲突，见逐键记录"
            gaps.append(message)
            runs[-1]["errors"].append(message)
            runs[-1]["engine_health"]="PARTIAL"
        # An explicit request must refer to this rerun, even when the rerun fails.
        for column, paths in checks.items():
            for path in paths:
                observations.pop((column,path),None)
        collect(updated,label)
    if runs[0]["returncode"]==2 and not origins:
        gaps.append("表级发现未定位源列，当前没有可回查的已绑定候选")
    if not origins and not a.column and not points:
        gaps.append("尚未发现已绑定的逐键读取。请核对目标 JSON 列及整列消费")

    entries=[]
    checked = {col:set(paths) for col,paths in checks.items()}
    for col,path in origins:
        raw,run,index=observations.get((col,path),({},None,None))
        status,local=gate((col,path),raw)
        entry={"id":"E"+str(len(entries)+1),"column":col,"path":path,"engine_status":raw.get("status"),"status":status,
               "reason":"。".join(local) if local else raw.get("reason","待核对"),
               "gaps":unique(local+list(raw.get("gaps",[]))),"evidence":raw.get("evidence",[]),
               "occurrence_ids":[p["id"] for p in point_index.get((col,path),())],
               "path_source":"、".join(unique(origins[(col,path)])),"run":run,"index":index}
        entry["evidence"]=[dict(e,original_line=original_line(e.get("line"))) for e in entry["evidence"]]
        if path in checked.get(col, ()):
            entry["attempted_run"]="explicit-001.json"
        if (col,path) in conflicts:
            baseline, file, ref = conflicts[(col,path)]
            entry.update(status="UNKNOWN", reason="自动发现与显式复核给出相反结论",
                         baseline_status=baseline["status"], baseline_run=file, baseline_index=ref)
            entry["gaps"].append("ENGINE_DECISION_CONFLICT")
        entry["allow_agent_review"]=bool(source_present and not structural_template and not hard and raw
                                         and (col in bound or (col,path) in supplied))
        entries.append(entry)
    verified_facts=[f for f in facts["facts"] if not a.column or f["column"]==a.column]
    verified_facts=[f for f in verified_facts if not (
        f["kind"] == "opaque" and f.get("function","").casefold() in expanded_macros)]
    if hard or structural_template:
        verified_facts=[]
    # Keep the exact spelling of each neighbouring column. A case variant
    # may block an absence claim without becoming a positive source witness.
    variants = [f for f in facts["facts"] if a.column and not hard and not structural_template
                and f["column"] != a.column and f["column"].casefold() == a.column.casefold()]
    sites=[*points,*verified_facts,*variants,*audit["source_anchors"]]
    probes=verify_probes(assessment,sql,a.table,a.dialect,schemas,sites,invoke,save,base) if assessment else {}
    comparisons=resolve_comparisons(diff,entries,context=context,checks=checks_log,sites=sites,probes=probes,
                                    allow_local_recovery=bool(intake["blocked"] and not any(r["errors"] for r in runs)))
    by_key={(e["column"],e["path"]):e for e in entries}
    for row in comparisons:
        if row["engine_conflict"]:
            e=by_key[(row["column"],row["path"])]
            e.update(status="UNKNOWN",reason=row["outcome"])
            e["gaps"].append(row["outcome"])
        elif row["verdict"] in ("AGENT_EVIDENCE","LOCAL_VERIFIED"):
            e=by_key[(row["column"],row["path"])]
            e.update(status=row["final_status"], reason=row["outcome"], decision_source=row["verdict"],
                     decision_ref=row["decision_ref"], evidence_source=row["evidence_source"],
                     engine_gaps=e["gaps"], gaps=[])
        if row.get("local_refs"):
            by_key[(row["column"],row["path"])]["local_refs"]=row["local_refs"]
        if row.get("consumer_gaps"):
            entry=by_key[(row["column"],row["path"])]
            entry["consumer_gaps"]=row["consumer_gaps"]
            if entry["status"]=="UNKNOWN":
                entry["gaps"].append("CONSUMER_COVERAGE_INCOMPLETE")
    save(base/"comparison.json",comparisons)
    skipped_carriers=[col for col,data in auto.items() if data.get("candidate_coverage",{}).get("omitted_reparse_carriers")]
    if skipped_carriers:
        gaps.append("部分额外候选未枚举，请核对再解析、数组与函数输入所在列 "+"、".join(skipped_carriers))
    table_sites=defaultdict(set)
    for p in audit["occurrences"]:
        if p.get("source") and p.get("column") and p.get("path"):
            table_sites[p["source"]].add((p["statement"],p["start"],p["slot"]))
    engine_health, review_health, recovered = review_status(
        intake, runs, entries, bool(hard or skipped_carriers or not source_present or (not origins and runs[0]["returncode"]==2)))
    review={"other_table_reads":{name:len(sites) for name,sites in sorted(table_sites.items())
                                 if name.casefold()!=a.table.casefold()},
            "native_column_evidence":column_evidence,"extra_carriers_omitted":skipped_carriers,"table":a.table,"dialect":a.dialect,"source_ref":intake["source_ref"],"sql_sha256":effective_hash,
            "original_sha256":original_hash,"columns_requested":[a.column] if a.column else [],
            "paths_requested":unique(a.path),"entries":entries,"occurrences":points,"column_facts":verified_facts,
            "gaps":unique(gaps),"runs":runs,"unbound":unbound,"checks":checks_log,
            "mode":"DUAL_REVIEW" if assessment is not None else "ENGINE_ONLY","comparison":comparisons,
            "preflight_health":intake["engine_health"],"engine_health":engine_health,
            "review_health":review_health,"local_recovery":recovered,"package_version":VERSION,
            "supplied_keys_sha256":supplied_digest,"context_sha256":context}
    provenance={"table":a.table,"dialect":a.dialect,"source_ref":review["source_ref"],"sql_sha256":effective_hash,
                "original_sha256":original_hash,"engine_input":engine_input,
                "engine_input_sha256":sha256((base/engine_input).read_bytes()).hexdigest(),
                "transform_ref":a.transform_ref,"params_ref":a.params_ref,"schema_ref":a.schema_ref,"udf_ref":a.udf_ref,
                "candidate_ref":a.candidate_ref,"attachment_sha256":attachments,
                "sqlglot":SQLGLOT_VERSION,"package_version":VERSION,"context_sha256":context,
                "supplied_keys_sha256":supplied_digest,"scope":"单任务此份 SQL 中引擎覆盖的产出","runs":runs}
    save(base/"provenance.json",provenance)
    save(base/"agent-review.json",review)
    (base/"report.md").write_text(render(review),encoding="utf-8")
    if any(run["errors"] for run in runs):
        (base/"status.txt").write_text("ENGINE_RUN_INCOMPLETE\n"+"\n".join(gaps)+"\n",encoding="utf-8")
        return 2,"report.md"
    if intake["blocked"]:
        (base/"status.txt").write_text("LOCAL_REVIEW_COMPLETED\n",encoding="utf-8")
    return 0,"report.md"

def main():
    args=options()
    target=args.out_dir.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ValueError("请指定新目录或空目录，当前目录已有运行材料")
    temp=Path(tempfile.mkdtemp(dir=target.parent,prefix="."+target.name+"-"))
    try:
        if args.tables:
            rc=0
            rows=[]
            for i,table in enumerate(args.tables,1):
                task=copy(args)
                task.table=table
                directory=temp/f"table-{i:03d}"
                directory.mkdir()
                code, result=build(task,directory)
                rc=max(code,rc)
                counts=None
                health=None
                if (directory/"agent-review.json").is_file():
                    report=read_json(directory/"agent-review.json")
                    health=report["review_health"]
                    counts={state:0 for state in ("KEEP","PRUNE","UNKNOWN")}
                    for entry in report["entries"]:
                        counts[entry["status"]]+=1
                rows.append({"table":table,"exit_code":code,"result":f"{directory.name}/{result}",
                             "review_health":health,"counts":counts})
            save(temp/"tables.json",rows)
            links=["# 多源表评审",""]+[f"- [{row['table']}]({row['result']})  "+(
                ", ".join(f"{k} {v}" for k,v in row["counts"].items()) if row["counts"] is not None
                else "详见预检" if row["exit_code"] else "等待独立预判") for row in rows]
            (temp/"index.md").write_text("\n".join(links)+"\n",encoding="utf-8")
            file="index.md"
        else:
            rc, file = build(args,temp)
        os.rename(temp,target)
    finally:
        if temp.exists():
            shutil.rmtree(temp)
    print(target/file)
    return rc

if __name__=="__main__":
    try:
        sys.exit(main())
    except (ValueError,OSError) as exc:
        sys.exit(str(exc))
