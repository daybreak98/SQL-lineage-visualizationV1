"""End-to-end regressions for Agent-provided inputs and task-scoped local decisions."""
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]


def write(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def run(*args, code=0, cmd="scripts/review.py"):
    proc = subprocess.run([sys.executable, "-B", str(ROOT/cmd), *map(str, args)],
                          capture_output=True, text=True)
    assert proc.returncode == code, (args, proc.returncode, proc.stderr)


def test(work):
    src = work/"task.sql"
    src.write_text("SELECT get_json_object(t.j,'$.a'), get_json_object(t.other,'${key}') FROM db.t t")
    paths = {"j":["$.a","$.unused"], "other":["$.maybe"]}
    pathfile = write(work/"paths.json", paths)
    for dialect in ("hive","spark"):
        for kind in ("cli","review"):
            dest = work/(dialect+kind)
            base = ["--sql",src,"--table","db.t","--dialect",dialect]
            if kind == "cli":
                run(*base,"--path-map",pathfile,"--out",dest,"--quiet",cmd="scripts/cli/run.py")
                data = [r for group in read(dest)["columns"].values() for r in group["entries"]]
            else:
                run(*base,"--engine-only","--candidates",pathfile,"--candidate-ref","catalog v1","--out-dir",dest)
                data = read(dest/"agent-review.json")["entries"]
            assert {(e["column"],e["path"]):e["status"] for e in data} == {
                ("j","$.a"):"KEEP", ("j","$.unused"):"PRUNE", ("other","$.maybe"):"UNKNOWN"}, data
    print("PASS Hive and Spark keep a dynamic key on its own source column, through both CLIs")
    src.write_text("SELECT get_json_object(t.j,'$.a'),get_json_object(t.j,'${key}') FROM db.t t")
    run("--sql",src,"--dialect","hive","--table","db.t","--column","j","--path","$.a","--path","$.b",
        "--engine-only","--out-dir",work/"same")
    assert {e["path"]:e["status"] for e in read(work/"same/agent-review.json")["entries"]} == {"$.a":"KEEP","$.b":"UNKNOWN"}
    print("PASS a definite read survives a second dynamic read of the same column")
    src.write_text("SELECT get_json_object(t.other,concat('${key}',get_json_object(t.j,'$.id'))) FROM db.t t")
    for dialect in ("hive","spark"):
        out = work/("computed-"+dialect)
        run("--sql",src,"--dialect",dialect,"--table","db.t","--column","j","--path","$.id","--path","$.unused",
            "--engine-only","--out-dir",out)
        assert {e["path"]:e["status"] for e in read(out/"agent-review.json")["entries"]} == {"$.id":"KEEP","$.unused":"PRUNE"}
    print("PASS a computed key preserves the inputs used to calculate it")

    body = "SELECT get_json_object(t.j,'$.a') AS a FROM db.t t"
    marker = "@export@"
    def recover(name, sql, claims, expected_preflight=3):
        src.write_text(sql)
        args = ["--sql",src,"--table","db.t","--dialect","hive","--source-ref","fixture/v9"]
        pre, out = work/(name+"-prep"), work/name
        run(*args,"--prepare-only","--out-dir",pre,code=expected_preflight)
        request = read(pre/"assessment-request.json")
        request["claims"] = claims
        run(*args,"--assessment",write(work/(name+".json"),request),"--out-dir",out)
        return {e["path"]: e for e in read(out/"agent-review.json")["entries"]}, out

    def claim(path, prediction, snippet=body, line=2, probe=True, source=True, context=True):
        e = {"line":line, "snippet":snippet, "probe_sql":probe}
        if source:
            e.update(basis="output_or_control" if prediction=="KEEP" else "all_consumers",
                     source="fixture/v9 full output and consumer review")
        evidence = [e]
        if context:
            evidence.append({"line":1,"snippet":marker,"context_only":True,"source":"fixture/v9 export format"})
        return {"column":"j","path":path,"prediction":prediction,"reason":"Reviewed task output a and all reads of db.t.j",
                "evidence":evidence}

    rows, out = recover("recover",marker+"\n"+body+";",[claim("$.a","KEEP"),claim("$.b","PRUNE"),
                                                       claim("$.no-proof","PRUNE",source=False)])
    assert {k:v["status"] for k,v in rows.items()} == {"$.a":"KEEP","$.b":"PRUNE","$.no-proof":"UNKNOWN"}, rows
    for key in ("$.a","$.b"):
        entry = rows[key]
        assert entry["decision_source"]=="LOCAL_VERIFIED" and entry["engine_status"] in ("UNKNOWN",None)
        i = int(entry["local_refs"][0].split("/")[-1])
        proof = read(out/"local-probes.json")[i]
        raw = read(out/proof["run"])["columns"]["j"]["entries"][proof["index"]]
        assert raw["path"]==key and raw["status"]==entry["status"]
    assert len(list(out.glob("local-*.sql")))==1
    assert read(out/"preflight.json")["engine_health"]=="FAIL"
    print("PASS failed preflight recovers KEEP and PRUNE, groups replays and preserves raw records")

    opaque = "SELECT feature(t.j) AS flag FROM db.t t"
    material = [claim(key,state,snippet=opaque) for key,state in (("$.a","KEEP"),("$.b","PRUNE"))]
    for c in material:
        c["evidence"][0].update(verifier="sqlglot",source="fixture/v9 registered feature implementation, returns only j.a")
    rows, bound_out = recover("binding",marker+"\n"+opaque,material)
    assert {e["path"]:e["status"] for e in rows.values()}=={"$.a":"KEEP","$.b":"PRUNE"}
    assert all(e["decision_source"]=="AGENT_EVIDENCE" for e in rows.values())
    assert all(r["verification"]=="LOCAL_BINDING" for r in read(bound_out/"comparison.json"))
    print("PASS SQLGlot binding plus verified function semantics settles opaque KEEP and PRUNE")

    with_filter = marker+"\n"+body+"\nWHERE get_json_object(t.j,'$.filter')='yes'"
    rows, _ = recover("where",with_filter,[claim("$.filter","PRUNE"),claim("$.a","KEEP")])
    assert rows["$.filter"]["status"]=="UNKNOWN" and rows["$.a"]["status"]=="KEEP", rows
    rows, _ = recover("other-source",marker+"\n"+body.replace("db.t","db.other"),
                      [claim("$.a","KEEP",snippet="get_json_object(t.j,'$.a')",probe=body)])
    assert rows["$.a"]["status"]=="UNKNOWN", rows
    rows, _ = recover("comment",marker+"\n/* "+body+" */",
                      [claim("$.a","KEEP",snippet=body)])
    assert rows["$.a"]["status"]=="UNKNOWN",rows
    print("PASS omitted WHERE, invented source binding and SQL in comments stay unresolved")

    dead = marker+"\nWITH dead AS ("+body+") SELECT t.id FROM db.t t;"
    rows, _ = recover("dead-cte",dead,[claim("$.a","KEEP")])
    assert rows["$.a"]["status"]=="PRUNE",rows
    undecided = claim("$.a","KEEP")
    undecided["prediction"]="UNKNOWN"
    rows, _ = recover("open-prediction",marker+"\n"+body+";",[undecided])
    assert rows["$.a"]["status"]=="KEEP",rows
    print("PASS enclosing CTE consumption and an initially undecided claim are settled by replay")

    src.write_text("SELECT feature(t.j) AS a FROM db.t t")
    rows, out = recover("reconstructed",src.read_text(),[claim(key,state,snippet="feature(t.j)",line=1,
                                  probe=body,context=False) for key,state in (("$.a","KEEP"),("$.b","PRUNE"))],expected_preflight=0)
    for k,state in (("$.a","KEEP"),("$.b","PRUNE")):
        assert (rows[k]["decision_source"],rows[k]["status"])==("LOCAL_VERIFIED",state),rows
    print("PASS complete function-expression replay supports both KEEP and PRUNE")

    # New findings may arrive after the baseline, even when a blind prediction already exists.
    original = read(out/"assessment-frozen.json")
    initial = {**original,"claims":[{**original["claims"][0],"prediction":"UNKNOWN",
                                     "evidence":[{"line":1,"snippet":"feature(t.j)"}]}]}
    first = write(work/"first.json",initial)
    follow = write(work/"extra.json",original)
    result = work/"after-baseline"
    run("--sql",src,"--table","db.t","--dialect","hive","--source-ref","fixture/v9",
        "--assessment",first,"--follow-up",follow,"--out-dir",result)
    compare = {r["path"]:r for r in read(result/"comparison.json")}
    assert (compare["$.a"]["initial_prediction"],compare["$.a"]["final_status"])==("UNKNOWN","KEEP")
    assert compare["$.b"]["initial_prediction"] is None and compare["$.b"]["final_status"]=="PRUNE"
    assert all(row["decision_ref"].startswith("follow-up.json#/claims/") for row in compare.values())
    assert (result/"assessment-frozen.json").read_bytes()==first.read_bytes()
    print("PASS follow-up keys and amended predictions retain the original blind assessment")

    src.write_text("SELECT get_json_object(t.j,'$.old') FROM db.t t")
    compiled = work/"compiled.sql"
    compiled.write_text(body)
    digest = lambda p: sha256(p.read_bytes()).hexdigest()
    receipt = {"kind":"scheduler_compiled_sql","source_ref":"release/v9","task_id":"42","version":"9",
               "instance_id":"i7","artifact_ref":"scheduler/build/7","sha256":digest(compiled)}
    manifest = {**receipt,"mode":"source_attested","raw_sha256":digest(src),"clean_sha256":digest(compiled)}
    dest = work/"prepared-first"
    run("--sql",src,"--source-ref","release/v9","--agent-clean",compiled,"--clean-manifest",write(work/"manifest",manifest),
        "--source-attestation",write(work/"receipt",receipt),"--table","db.t","--dialect","hive","--engine-only","--out-dir",dest)
    assert {e["path"] for e in read(dest/"agent-review.json")["entries"]}=={"$.a"}
    print("PASS same-instance Agent input takes priority over an already parseable original")

    raw = "SELECT get_json_object(t.j,'@path@') AS a， t.id FROM db.t t\nWHERE ds='${day}'"
    cleaned = raw.replace("@path@","$.a").replace("，",",").replace("${day}","20261130")
    src.write_text(raw)
    compiled.write_text(cleaned)
    manifest = {"mode":"source_edits","source_ref":"release/v9","raw_sha256":digest(src),"clean_sha256":digest(compiled),
                "edits":[dict(line=n,before=b,after=a,kind=k,source="instance7/values-and-export") for n,b,a,k in (
                    (1,"@path@","$.a","scalar"), (1,"，",",","punctuation"), (2,"${day}","20261130","scalar"))]}
    args = ["--sql",src,"--source-ref","release/v9","--agent-clean",compiled,"--clean-manifest",write(work/"edits",manifest),
            "--table","db.t","--dialect","hive"]
    run(*args,"--engine-only","--out-dir",work/"edits-ok")
    assert (work/"edits-ok/analysis.sql").read_text()==cleaned
    assert read(work/"edits-ok/agent-review.json")["entries"][0]["status"]=="KEEP"
    compiled.write_text(cleaned.splitlines()[0])
    write(work/"edits",{**manifest,"clean_sha256":digest(compiled)})
    run(*args,"--prepare-only","--out-dir",work/"edits-refused",code=3)
    assert not (work/"edits-refused/assessment-request.json").exists()
    print("PASS exact Agent macro and punctuation edits preserve SQL clauses")

    jobs = work/"jobs"; jobs.mkdir()
    (jobs/"x.sql").write_text(marker+"\n"+body+";")
    batch = ["--sql-dir",jobs,"--dialect","hive","--table","db.t"]
    run(*batch,"--out-dir",work/"batch-engine",cmd="scripts/batch_check.py",code=2)
    req = read(work/"batch-engine/task-0001/assessment-request.json")
    req["claims"] = [claim("$.a","KEEP"),claim("$.b","PRUNE")]
    reports = work/"follow-ups"; reports.mkdir()
    write(reports/"x.sql.json",req)
    gold = [{"sql":"x.sql","column":"j","path":key,"status":state} for key,state in (("$.a","KEEP"),("$.b","PRUNE"))]
    run(*batch,"--follow-ups-dir",reports,"--out-dir",work/"batch-final",
        "--gold",write(work/"gold",gold),cmd="scripts/batch_check.py")
    metrics = read(work/"batch-final/summary.json")["metrics"]["classes"]
    assert all(x["recall"]==1 for x in metrics.values())
    print("PASS batch scoring includes the final Agent-assisted decisions")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="lineage-local-") as temporary:
        test(Path(temporary))
