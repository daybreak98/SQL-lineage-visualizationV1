from fastapi.testclient import TestClient

from app.main import app


def analyze(sql):
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={"sql": sql, "dialect": "hive"})
    assert response.status_code == 200, response.text
    return response.json()


ARG = "get_json_object(e.payload,'$.id')"


def test_consumed_macro_argument_keeps_the_original_read_and_definition():
    sql = ("CREATE TEMPORARY MACRO has_key(x STRING) IF(x IS NULL,0,1);\n"
           f"SELECT has_key({ARG}) AS hit FROM db.events e")
    facts = analyze(sql)
    [read] = [r for r in facts["uses"] if r["kind"] == "EXTRACT"]
    assert (read["source"], read["column"], read["path"], read["statement"]) == ("db.events", "payload", "$.id", 2)
    assert read["position"]["line"] == 2
    p = read["position"]
    assert sql[p["start"]:p["end"]] == "get_json_object"
    [bound] = [r for r in facts["uses"] if r["kind"] == "BOUND_READ"]
    assert bound["macro"]["definition"]["statement"] == 1
    assert bound["macro"]["call"]["statement"] == 2


def test_unused_and_dead_macro_arguments_do_not_create_reads():
    facts = analyze(
        "CREATE TEMPORARY MACRO ignore_key(x STRING) IF(TRUE,0,1); "
        "CREATE TEMPORARY MACRO dead_key(x STRING) IF(FALSE,x,'unused'); "
        "CREATE TEMPORARY MACRO opaque_key(x STRING) other_function(x); "
        f"SELECT ignore_key({ARG}) AS a, dead_key({ARG}) AS b, opaque_key({ARG}) AS c FROM db.events e"
    )
    assert not any(r["kind"] == "EXTRACT" for r in facts["uses"])


def test_a_nested_macro_relay_records_each_original_argument_once():
    facts = analyze(
        "CREATE TEMPORARY MACRO has_key(x STRING) IF(x IS NULL,0,1); "
        "CREATE TEMPORARY MACRO relay_key(x STRING) IF(has_key(x)=1 AND has_key(x)=1,1,0); "
        f"SELECT relay_key({ARG}) AS hit FROM db.events e"
    )
    [read] = [r for r in facts["uses"] if r["kind"] == "EXTRACT"]
    assert (read["column"], read["path"]) == ("payload", "$.id")
