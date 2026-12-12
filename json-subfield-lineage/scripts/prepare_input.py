"""Prepare the exact input for two independent assessments, retaining ingestion evidence."""
from hashlib import sha256
import json
import re
from pathlib import Path

from agent_clean import verify_agent_clean
from ingest_audit import clean_for_review
from parameters import replay

def digest(data):
    return sha256(data).hexdigest()

def stable_hash(obj):
    return digest(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",",":")).encode())

def write_json(path, value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")

def archive(path, destination):
    data=Path(path).read_bytes()
    destination.write_bytes(data)
    return data

def summary(report):
    return {k:v for k,v in report.items() if k not in ("sql","scan_sql")}

def prepare_input(args, dest):
    raw=archive(args.original_sql or args.sql, dest/"original.sql")
    original=raw.decode("utf-8-sig")
    ref=args.source_ref or (args.original_sql or args.sql).name
    macro=args.udf_sql.read_text(encoding="utf-8") if args.udf_sql else None
    history=[]
    source_map=None
    blocked=None
    if args.agent_clean:
        candidate=archive(args.agent_clean,dest/"agent-clean.sql")
        manifest=json.loads(archive(args.clean_manifest,dest/"clean-manifest.json").decode("utf-8-sig"))
        identity=ref
        if args.source_attestation:
            receipt=json.loads(archive(args.source_attestation,dest/"source-attestation.json").decode("utf-8-sig"))
            identity={"source_ref":ref,"attestation":receipt}
        if isinstance(manifest,dict):
            manifest.setdefault("dialect",args.dialect)
        result=verify_agent_clean(raw,candidate,manifest,identity)
        if isinstance(manifest,dict) and manifest.get("dialect")!=args.dialect:
            result.update(accepted=False,reason="清洗记录的 SQL 方言与请求不一致",mode="diagnostic")
        if not result["accepted"]:
            blocked=result["reason"]
        history.append({"step":"AGENT_INPUT","verification":result,"diagnostic_only":bool(blocked)})
        effective=original if blocked else candidate.decode("utf-8-sig")
        source_map=result.get("line_map") if not blocked else None
    elif args.original_sql:
        compiled=archive(args.sql,dest/"supplied-effective.sql")
        effective=compiled.decode("utf-8-sig")
        history.append({"step":"SUPPLIED_VERSIONED_INPUT","source":args.transform_ref})
        if not args.engine_only and raw!=compiled:
            # A free-form description cannot authenticate Agent-produced SQL as a runtime export.
            if args.source_attestation:
                receipt=json.loads(archive(args.source_attestation,dest/"source-attestation.json").decode("utf-8-sig"))
                attested={"mode":"source_attested","dialect":args.dialect,"source_ref":ref,"raw_sha256":digest(raw),"clean_sha256":digest(compiled)}
                if isinstance(receipt,dict):
                    attested.update({k:receipt.get(k) for k in ("task_id","version","instance_id","artifact_ref")})
                check=verify_agent_clean(raw,compiled,attested,{"source_ref":ref,"attestation":receipt})
                history[-1]["verification"]=check
                if not check["accepted"]:
                    blocked=check["reason"]
            else:
                blocked="原件与所提供的编译文件内容不同，请附同实例的独立制品记录，或以编译文件本身作为本次唯一输入。"
    else:
        effective=original
    if args.params and not blocked:
        if str(args.params).lstrip().startswith("{"):
            params=json.loads(args.params)
            write_json(dest/"parameters.json",params)
        else:
            params=json.loads(archive(args.params,dest/"parameters.json").decode("utf-8-sig"))
        try:
            effective=replay(effective,args.dialect,params)
        except ValueError:
            # Older callers also pass a quoted CSV transport directly with instance values.
            decoded=clean_for_review(effective,args.dialect,udf_sql=macro)
            if decoded["sql"]==effective:
                raise
            effective=replay(decoded["sql"],args.dialect,params)
        history.append({"step":"INSTANCE_PARAMETER_REPLAY","source":args.params_ref})
    last=clean_for_review(effective,args.dialect,udf_sql=macro)
    history.append({"step":"ENGINE_PREFLIGHT","diagnostic_only":bool(blocked),**summary(last)})
    if source_map:
        source_map=[source_map[n-1] if n<=len(source_map) else None for n in last["line_map"]]
    elif not args.agent_clean and not args.original_sql:
        source_map=last["line_map"]
    sql=last["sql"]
    (dest/"analysis.sql").write_bytes(sql.encode())
    (dest/"scan-input.sql").write_bytes(last["scan_sql"].encode())
    ranges=last.get("task_ranges",[])
    if not blocked and len(ranges)>1:
        (dest/"tasks").mkdir()
        for i,r in enumerate(ranges,1):
            rel="tasks/task-%03d.sql"%i
            task_text=sql[r["start"]:r["end"]]
            # Each exported task now has its own file. Blank its heading in place;
            # a singleton "2/2" header would otherwise request a missing first task.
            task_text=re.sub(r"(?m)^--[ \t]+#+[ \t]+任务[ \t]+\d+/\d+[^\n]*",
                             lambda m:" "*len(m[0]),task_text,count=1)
            (dest/rel).write_bytes(task_text.encode())
            r["input_file"]=rel
        blocked="已拆出多个独立任务。逐个提交 tasks/ 中的文件并引用对应任务版本，保持各任务的预判和复核独立。"
    local_available=not blocked and len(ranges)==1 and ranges[0]["id"]!="unresolved"
    if not blocked and last["engine_health"]=="FAIL":
        blocked=("整段预检失败。可凭 assessment-request.json 填写原文证据与 probe_sql，使用 --assessment 局部复核。"
                 if local_available else "导出任务边界待核实，请先取得单个任务的原件。")
    public={"original_sha256":digest(raw),"sql_sha256":digest(sql.encode()),"source_ref":ref,
            "engine_health":last["engine_health"],"blocked":blocked,"source_line_map":source_map,
            "local_review_available":bool(local_available),
            "freemarker":last.get("freemarker"),"steps":history,"task_ranges":ranges}
    write_json(dest/"preflight.json",public)
    return public,sql,last["scan_sql"]
