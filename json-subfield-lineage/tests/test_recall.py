"""Offline release checks through the same CLI, batch and dual-review entry points used by DataAgent."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"


def run(script, *args, expected=0):
    completed = subprocess.run([sys.executable, "-B", str(SCRIPTS/script), *map(str,args)],
                               capture_output=True, text=True)
    assert completed.returncode == expected, (args,completed.returncode,completed.stderr)


def put(path, obj):
    path.write_text(json.dumps(obj),encoding="utf-8")
    return path


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def check(work):
    sql=work/"task.sql"
    def review(name, sql_text, *args, dialect="hive"):
        sql.write_text(sql_text,encoding="utf-8")
        out=work/name
        out.mkdir()
        run("review.py","--sql",sql,"--dialect",dialect,"--table","db.t","--out-dir",out,"--engine-only",*args)
        return read(out/"agent-review.json")

    def states(result):
        return {(r["column"],r["path"]):r["status"] for r in result["entries"]}

    recipe='$.pack::split("[|]")[4]::json.biz'
    query="""SELECT CAST(get_json_object(split(get_json_object(a.j,'$.pack'),'[|]')[4],'$.biz') AS INT)
FROM db.t a JOIN db.other b ON get_json_object(b.j,'$.elsewhere')='1'
WHERE a.d='{{ ds_nodash - 30 }}'"""
    for engine in ("hive","spark"):
        result=review("chain-"+engine,query,"--column","j","--path","$.unused",dialect=engine)
        labels=states(result)
        assert labels["j",recipe]=="KEEP" and labels["j","$.pack"]=="KEEP" and labels["j","$.unused"]=="PRUNE",labels
        assert ("j","$.elsewhere") not in labels and result["other_table_reads"]=={"db.other":1},result
        site=next(p for p in result["occurrences"] if p["path"]==recipe)
        assert site["line"]==1 and site["operations"][0]["value"]==["[|]",4],site
    print("PASS Hive/Spark split, CAST, operands, source identity and scalar date")

    alias_query="""WITH parts AS (SELECT split(get_json_object(t.j,'$.pack'),'[|]')[4] AS part FROM db.t t)
SELECT get_json_object(part,'$.biz') AS val FROM parts"""
    assert states(review("alias",alias_query))["j",recipe]=="KEEP"
    dead="WITH s AS (SELECT get_json_object(split(get_json_object(j,'$.pack'),'[|]')[4],'$.biz') unused, id FROM db.t) SELECT id FROM s"
    assert states(review("dead",dead,"--column","j","--path",recipe))["j",recipe]=="PRUNE"
    dynamic=query.replace("[4]","[a.i]")
    dyn=review("dynamic",dynamic,"--column","j","--path",recipe)
    assert states(dyn)["j",recipe]=="UNKNOWN" and states(dyn)["j","$.pack"]=="KEEP",states(dyn)
    raw=review("double",'''SELECT get_json_object(split(get_json_object(j,"$.pack"),'[|]')[4],"$.biz") FROM db.t''')
    assert states(raw)["j",recipe]=="KEEP",states(raw)
    print("PASS alias, dead result, dynamic index and Hive double-quoted paths")

    params=review("inline","SELECT get_json_object(j,'$.x') FROM db.t WHERE d='{{ ds_nodash - 1 }}'",
                  "--params",json.dumps({"{{ ds_nodash - 1 }}":"20261129"}),"--params-ref","instance/44")
    assert states(params)["j","$.x"]=="KEEP"
    u=review("unknown-key","SELECT get_json_object(a.j,concat('$.',a.k)),get_json_object(a.other,'$.y') FROM db.t a",
             "--column","j","--path","$.x")
    assert states(u)["j","$.x"]=="UNKNOWN",states(u)
    scalar_key="SELECT get_json_object(a.j,'{{ ds }}'), get_json_object(a.other,'$.yes') FROM db.t a"
    r=review("separate",scalar_key,"--column","other","--path","$.unused")
    assert states(r)["other","$.yes"]=="KEEP" and states(r)["other","$.unused"]=="PRUNE",states(r)
    print("PASS parameter replay, unresolved computed key and unrelated key scope")

    # Single key through an unknown implementation, then an independently obtained same-version contract.
    sql.write_text("SELECT feature(t.j) AS flag FROM db.t t",encoding="utf-8")
    base=["--sql",sql,"--table","db.t","--dialect","hive","--source-ref","fixture/v1","--column","j"]
    prep=work/"prepare"
    run("review.py",*base,"--prepare-only","--out-dir",prep)
    frozen=read(prep/"assessment-request.json")
    def claim(path, status, reason, **site):
        return {"column":"j","path":path,"prediction":status,"reason":reason,
                "evidence":[{"line":1,"snippet":"feature(t.j)",**site}]}
    frozen["claims"]=[claim("$.a","KEEP","这个实现将 a 返回到 flag",basis="output_or_control",source="fixture:v1/features.py#L6"),
                      claim("$.b","PRUNE","函数只取 a，任务只有这一个消费者",basis="all_consumers",source="fixture:v1/features.py#L6"),
                      claim("$.c","KEEP","单独一条调用没有函数内部事实"),
                      claim("$.d","PRUNE","待从制品取证"),
                      claim("$.e","KEEP","记录属于另一个任务"),
                      claim("$.f","KEEP","来源之间有冲突",basis="output_or_control",source="fixture:v1/features.py#L6")]
    checks=[{"bucket":"已取得","column":"j","path":key,"source":"fixture:v1/features.py#L6",
             "line":1,"decision":"PRUNE","basis":"all_consumers","finding":"本任务所有输出仅依赖 a",
             "context_sha256":ctx} for key,ctx in [("$.d",frozen["context_sha256"]),("$.e","0"*64),
                                                   ("$.f",frozen["context_sha256"])]]
    dual=work/"dual"
    run("review.py",*base,"--assessment",put(work/"agent.json",frozen),"--checks",put(work/"checks.json",checks),"--out-dir",dual)
    rows={r["path"]:r for r in read(dual/"comparison.json")}
    for path,expected in (("$.a","KEEP"),("$.b","PRUNE"),("$.d","PRUNE")):
        assert (rows[path]["engine_status"],rows[path]["final_status"],rows[path]["verdict"])==("UNKNOWN",expected,"AGENT_EVIDENCE"),rows[path]
    for path in ("$.c","$.e","$.f"):
        assert rows[path]["final_status"]=="UNKNOWN",rows[path]
    print("PASS independent evidence accepts KEEP and PRUNE, rejects stale or conflicting material")

    sql.write_text(query,encoding="utf-8")
    multi=work/"multi"
    run("review.py","--sql",sql,"--dialect","hive","--tables","db.t,db.other","--engine-only","--out-dir",multi)
    table_reports=[read(multi/row["result"].replace("report.md","agent-review.json")) for row in read(multi/"tables.json")]
    assert states(table_reports[0])["j",recipe]=="KEEP" and states(table_reports[1])=={("j","$.elsewhere"):"KEEP"}
    print("PASS per-table review with isolated candidate sets")

    lateral=review("lateral","""SELECT get_json_object(j,'$.from_base'), k1
FROM db.t t LATERAL VIEW json_tuple(nvl(t.j,''),'one','two') lv AS k1,k2""")
    locations={(r["path"],r["column"]) for r in lateral["occurrences"]}
    assert {("$.one","j"),("$.two","j"),("$.from_base","j")}<=locations,locations
    print("PASS LATERAL VIEW input, literal NVL fallback and named generator columns")

    corpus=work/"sql"; corpus.mkdir()
    (corpus/"one.sql").write_text("SELECT get_json_object(j,'$.a') FROM db.t",encoding="utf-8")
    (corpus/"two.sql").write_text("SELECT get_json_object(j,'$.b') FROM db.t",encoding="utf-8")
    (corpus/"broken.sql").write_text("SELECT (",encoding="utf-8")
    (corpus/"cte.sql").write_text(alias_query,encoding="utf-8")
    gold=[{"sql":s,"column":"j","path":k,"status":v} for s,k,v in (
        ("one.sql","$.a","KEEP"),("one.sql","$.b","PRUNE"),("two.sql","$.b","KEEP"),
        ("two.sql","$.a","PRUNE"),("broken.sql","$.a","KEEP"),("one.sql","$.missing","PRUNE"))]
    output=work/"batch"
    run("batch_check.py","--sql-dir",corpus,"--table","db.t","--dialect","hive","--out-dir",output,
        "--jobs","2","--gold",put(work/"gold.json",gold),expected=2)
    summary=read(output/"summary.json")
    assert set(read(output/"known_keys.json")["j"])=={"$.a","$.b","$.pack",recipe}
    assert summary["failed_tasks"]==1 and all(m["recall"]==2/3 for m in summary["metrics"]["classes"].values()),summary
    print("PASS corpus inventory, candidate PRUNE and scoring with failed SQL and missing keys")


if __name__=="__main__":
    with TemporaryDirectory() as temp:
        check(Path(temp))
