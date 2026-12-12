"""Exercise the shipped CLI and the two-step Agent workflow in a temporary directory."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

def dump(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

def load(path):
    return json.loads(path.read_text(encoding="utf-8"))

def check(root):
    root = Path(root).resolve()
    script = root / "scripts/review.py"
    cli = root / "scripts/cli/run.py"
    with TemporaryDirectory(prefix="subfield-v05-") as tmp:
        work = Path(tmp)
        def run(files, expected=0):
            done = subprocess.run([sys.executable, *map(str, files)], capture_output=True, text=True)
            if done.returncode != expected:
                raise AssertionError(f"{files}: exit {done.returncode} (expected {expected})\n{done.stdout}\n{done.stderr}")
            return done

        def write(name, value):
            p = work / name
            p.write_bytes(value.encode())
            return p

        def claim(key, status, line, text):
            return dict(column="j", path=key, prediction=status,
                        reason="预先指定的测试判断，用于检查独立核验流程",
                        evidence=[dict(line=line, snippet=text)])

        def prepare(name, src, extra=(), expected=0):
            path = work / (name + "-prepared")
            args = [script, "--sql", src, "--dialect", "hive", "--table", "db.t",
                    "--source-ref", name, "--column", "j", *extra]
            run([*args, "--prepare-only", "--out-dir", path], expected)
            assert not (path / "observed.json").exists()
            return args, path

        def adjudicate(name, src, claims, extra=()):
            args, prep = prepare(name, src, extra)
            request = load(prep / "assessment-request.json")
            request["claims"] = claims
            frozen = work / (name + "-claims.json")
            dump(frozen, request)
            dest = work / (name + "-done")
            run([*args, "--assessment", frozen, "--out-dir", dest])
            rows = load(dest / "comparison.json")
            out = {r["path"]: r for r in rows}
            for row in rows:
                if row["run"] is not None:
                    ptr = load(dest / row["run"])["columns"][row["column"]]["entries"][row["index"]]
                    assert (ptr["path"],ptr["status"]) == (row["path"],row["engine_status"])
            for row in claims:
                assert row["path"] in out
            return out, dest, frozen

        def raw(name, sql, *paths):
            path = write(name + ".sql", sql)
            out = work / (name + ".json")
            targets = [a for p in paths for a in ("--path",p)]
            run([cli, "--sql", path, "--dialect", "hive", "--table", "db.t", "--column", "j",
                 "--out", out, "--quiet", *targets])
            return load(out)

        fm = write("fm.sql", """<#assign target = "${db['warehouse']}.out">
WITH s AS (SELECT j FROM db.t)
INSERT OVERWRITE TABLE ${target}
-- get_json_object(s.j,'$.old') with '{{ ds_nodash -1}}'
/* {{ hourmin }} */
SELECT get_json_object(s.j,'$.x') AS x FROM s WHERE '{{ ds_nodash-146098 }}' != '{{ hour }}';
""")
        rows, dest, _ = adjudicate("fm",fm,[claim("$.x","KEEP",6,"get_json_object(s.j,'$.x')")])
        assert rows["$.x"]["verdict"] == "CONFIRMED" and rows["$.x"]["final_status"]=="KEEP", rows
        assert set(rows) == {"$.x"}
        pre=load(dest/"preflight.json")
        assert pre["engine_health"]=="OK" and pre["freemarker"]["status"]=="ok", pre
        assert (dest/"analysis.sql").read_bytes() == fm.read_bytes()
        assert pre["source_line_map"][:6] == list(range(1, 7))
        for idx, macro in enumerate(["{{ variable }}", "{{ ds_nodash -}}", "{% if earlier %}"]):
            variant = write(f"unsafe-comment-{idx}.sql", fm.read_text().replace("{{ ds_nodash -1}}", macro))
            _, refused = prepare(f"unsafe-comment-{idx}", variant, expected=3)
            assert load(refused/"preflight.json")["freemarker"]["status"] == "failed"
        print("PASS FreeMarker target, CTE, and known scalar comments; unknown or structural comments remain blocked")

        union = write("union.sql", """<#assign target = "${db['warehouse']}.out">
ADD JAR viewfs:///shared/functions.jar;
CREATE TEMPORARY FUNCTION helper AS 'toy.Helper';
INSERT OVERWRITE TABLE ${target}
SELECT get_json_object(p.doc,'$.flag') AS flag, p.raw AS raw_out, p.fallback, p.encoded, p.tail
FROM (
    SELECT doc, raw, nvl(doc,'{}') AS fallback,
           vendor.encode(a.j) AS encoded, json_path(a.j,'$.[-1].v') AS tail
    FROM (SELECT t.j AS doc, t.j AS raw, t.j, t.id FROM db.t t) a
    LEFT JOIN (SELECT d.id FROM db.dim d) b ON a.id = b.id
    UNION ALL
    SELECT r.other, r.keep, r.keep, NULL, NULL FROM db.other r
) p WHERE '{{ hour }}' = '01';
""")
        rows, dest, _ = adjudicate("union", union, [claim("$.flag", "KEEP", 5, "get_json_object(p.doc,'$.flag')")])
        assert rows["$.flag"]["verdict"] == "CONFIRMED", rows
        scan=load(dest/"scan.json")
        flag_sites = [r for r in scan["occurrences"] if r["path"] == "$.flag"]
        assert [(r["source"],r["column"],r["union_branch"],r["original_line"]) for r in flag_sites] == [
            ("db.t","j",[1],5),("db.other","other",[2],5)],flag_sites
        result = load(dest/"observed.json")["columns"]["j"]
        tail = next(e for e in result["entries"] if e["path"]=="$.[-1].v")
        assert tail["status"] == "UNKNOWN" and "NEGATIVE_ARRAY_INDEX_UNVERIFIED" in tail["gaps"],tail
        assert tail["written_path_uses"][0]["line"] == 8,tail
        assert any(o.get("output") == "tail" and o.get("path_kind") == "written_argument"
                   for o in scan["occurrences"])
        facts = load(dest/"agent-review.json")["column_facts"]
        kinds = {f["kind"] for f in facts}
        assert {"whole_output","whole_with_default","opaque"} <= kinds,facts
        assert any(f.get("function")=="vendor.encode" and f["original_line"]==8 for f in facts)
        assert "整列经缺省值处理" in (dest/"report.md").read_text()
        print("PASS separate UNION ALL branch slots, root column evidence with preamble, and opaque negative path discovery")

        gated = write("gated.sql", """WITH x AS (SELECT j, get_json_object(j,'$.seen') AS ignored FROM db.t)
SELECT x.j FROM x WHERE '{{ hour }}' = '01';
""")
        rows, dest, _ = adjudicate("gated", gated, [claim("$.seen", "KEEP", 1, "get_json_object(j,'$.seen')")])
        gated_row=rows["$.seen"]
        assert (gated_row["baseline_status"],gated_row["baseline_effective_status"],gated_row["difference"],
                gated_row["verification"],gated_row["final_status"]) == (
                    "KEEP","KEEP","AGREEMENT","BASELINE","KEEP"),gated_row
        assert gated_row["evidence"][0]["line"]==1
        print("PASS whole-column output keeps its keys across scalar date parameters")

        lines=["SELECT get_json_object(t.j,'$.a') AS a, get_json_object(t.j,'$.b') AS b",
               "FROM db.t t", "WHERE get_json_object(t.j,'$.filter')='keep'"]
        src = write("queries.json",json.dumps(lines,indent=2))
        sql = "\n".join(lines)
        fixed = write("agent.sql",sql)
        ref="dirty"
        _, badpre=prepare(ref,src,expected=3)
        assert load(badpre/"preflight.json")["engine_health"]=="FAIL"
        def manifest(name, candidate):
            f=work/(name+".json")
            dump(f,dict(mode="json_lines",source_ref=ref,raw_sha256=hashlib.sha256(src.read_bytes()).hexdigest(),
                        clean_sha256=hashlib.sha256(candidate.read_bytes()).hexdigest()))
            return f
        # The first failed preflight used a separate command/output folder.
        args = [script,"--sql",src,"--dialect","hive","--table","db.t","--source-ref",ref,"--column","j"]
        accepted=["--agent-clean",fixed,"--clean-manifest",manifest("good",fixed)]
        after=work/"clean-prepare"; run([*args,*accepted,"--prepare-only","--out-dir",after])
        request=load(after/"assessment-request.json")
        claims=[claim("$.a","KEEP",1,"get_json_object(t.j,'$.a')"),
                claim("$.b","PRUNE",1,"get_json_object(t.j,'$.b')"),
                claim("$.absent","PRUNE",2,"FROM db.t t")]
        request["claims"]=claims
        frozen=work/"dirty-predictions.json";dump(frozen,request)
        out=work/"dirty-complete";run([*args,*accepted,"--assessment",frozen,"--out-dir",out])
        inspection=load(out/"preflight.json")
        assert [s["step"] for s in inspection["steps"]]==["AGENT_INPUT","ENGINE_PREFLIGHT"]
        assert inspection["steps"][0]["verification"]["accepted"] and inspection["source_line_map"][:3]==[2,3,4]
        assert (out/"analysis.sql").read_bytes()==fixed.read_bytes()
        rows={e["path"]:e for e in load(out/"comparison.json")}
        checks={"$.a":("AGREEMENT","CONFIRMED","KEEP","BASELINE"),
                "$.b":("STATUS_CONFLICT","REFUTED","KEEP","EXPLICIT_RECHECK"),
                "$.absent":("AGENT_ONLY","CONFIRMED","PRUNE","EXPLICIT_RECHECK"),
                "$.filter":("ENGINE_ONLY","NO_AGENT_CLAIM","KEEP","EXPLICIT_RECHECK")}
        for path,want in checks.items():
            row=rows[path]
            assert tuple(row[k] for k in ("difference","verdict","final_status","verification"))==want,(row,want)
        plan=load(out/"difference-plan.json")
        assert set(plan["by_column"]["j"])=={"$.b","$.absent","$.filter"}
        print("PASS reversible Agent clean + source lines + agreement/refutation + two-sided missing paths")

        edited=write("omitted-where.sql","\n".join(lines[:2]))
        denied=work/"refused"
        run([*args,"--agent-clean",edited,"--clean-manifest",manifest("bad",edited),
             "--prepare-only","--out-dir",denied],3)
        failed=load(denied/"preflight.json")
        assert failed["blocked"] and failed["steps"][-1]["diagnostic_only"]
        assert (denied/"original.sql").read_bytes()==src.read_bytes() and not (denied/"agent-review.json").exists()
        diag=work/"candidate-diagnostic"
        run([*args,"--agent-clean",edited,"--clean-manifest",manifest("diagnostic-manifest",edited),
             "--engine-only","--out-dir",diag],3)
        assert (diag/"candidate-only.json").is_file() and (diag/"candidate-only-scope.json").is_file()
        assert not (diag/"agent-review.json").is_file()
        print("PASS rejected removed WHERE; preserved original and diagnostic preflight")
        stale=dict(request,sql_sha256="f"*64)
        badhash=work/"stale.json";dump(badhash,stale)
        result=run([*args,*accepted,"--assessment",badhash,"--out-dir",work/"stale-result"],1)
        assert "SHA-256" in result.stderr and not (work/"stale-result").exists()
        print("PASS mismatched prior SQL hash")

        source=write("opaque.sql","SELECT legacy(t.j) AS val FROM db.t t")
        rows,_,_=adjudicate("opaque",source,[claim("$.foo","KEEP",1,"legacy(t.j)")])
        assert (rows["$.foo"]["verdict"],rows["$.foo"]["final_status"])==("UNRESOLVED","UNKNOWN")
        print("PASS unknown UDF remains unresolved")
        multi="-- ##### 任务 1/2 | dagId: 41 #####\nSELECT\n  get_json_object(t.j,'$.a') AS a FROM db.t t;\n\n-- ##### 任务 2/2 | dagId: 42 #####\nSELECT\n  get_json_object(t.j,'$.b') AS b FROM db.t t;"
        results=raw("multi",multi)
        hits={e["path"]:(e["status"],[x["line"] for x in e["evidence"]]) for e in results["columns"]["j"]["entries"]}
        assert hits["$.a"]==("KEEP",[3]) and hits["$.b"]==("KEEP",[7]),hits
        assert len(results["task_reports"])==2 and results["engine_health"]=="OK"
        print("PASS multiple task reports and original line 3/7")
        for name,sql,kind,expect in [
            ("whole","SELECT t.j AS val FROM db.t t","WHOLE_OUTPUT","KEEP"),
            ("root_null","SELECT t.j IS NULL AS val FROM db.t t","ROOT_NULL_TEST","PRUNE")
        ]:
            no_paths=raw(name,sql)["columns"]["j"]
            assert no_paths["candidate_count"]==0
            assert kind in {f['kind'] for f in no_paths["column_evidence"]},no_paths
            assert raw(name+"-explicit",sql,"$.foo")["columns"]["j"]["entries"][0]["status"]==expect
        print("PASS full-column return vs root NULL test; no invented concrete keys")
        result=raw("negative","SELECT get_json_object(t.j,'$[0].v') AS a FROM db.t t","$[-1].v","$.[-1].v","$.[0].v")
        out={e["path"]:e for e in result["columns"]["j"]["entries"]}
        for path in ["$[-1].v","$.[-1].v"]:
            assert out[path]["status"]=="UNKNOWN" and "NEGATIVE_ARRAY_INDEX_UNVERIFIED" in out[path]["gaps"],out[path]
        assert out["$.[0].v"]["status"]=="KEEP"
        print("PASS negative index diagnosis and Hive dotted nonnegative index")

if __name__=="__main__":
    check(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).resolve().parents[1])
