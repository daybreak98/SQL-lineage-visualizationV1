"""Spark's unresolved double-quote setting is a local ambiguity, not a string proof."""
from fastapi.testclient import TestClient

from app.main import app


def entries(sql):
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark",
            "pruning_targets": [{"source": "events", "column": "payload", "paths": ["$.used", "$.outside"]}],
        })
    assert response.status_code == 200, response.text
    return {row["path"]: row for row in response.json()["pruning"]["entries"]}


def states(rows):
    return {path: row["status"] for path, row in rows.items()}


def test_double_quoted_value_that_may_be_the_whole_json_column():
    assert states(entries('SELECT "payload" AS picked FROM events')) == {
        "$.used": "UNKNOWN", "$.outside": "UNKNOWN",
    }


def test_double_quoted_source_in_fixed_json_read_only_protects_the_read_key():
    rows = entries("""SELECT get_json_object("payload",'$.used') AS picked FROM events""")
    assert states(rows) == {"$.used": "UNKNOWN", "$.outside": "PRUNE"}
    assert rows["$.used"]["evidence"][0]["path"] == "$.used"
    assert "双引号" in rows["$.used"]["reason"]


def test_double_quoted_union_tag_cannot_rule_out_a_branch_as_a_constant():
    sql = """WITH u AS (
       SELECT "tag" AS kind, get_json_object(payload, '$.used') AS v FROM events
       UNION ALL SELECT 'clk' AS kind, 'other' AS v)
       SELECT if(u.kind='clk',u.v,NULL) AS picked FROM u"""
    rows = entries(sql)
    assert rows["$.used"]["status"] in {"KEEP", "UNKNOWN"}
    assert rows["$.outside"]["status"] == "PRUNE"


def test_consumer_traces_a_potential_quoted_column_through_a_cte_slot():
    sql = """WITH v AS (SELECT "payload" AS p FROM events)
             SELECT get_json_object(v.p,'$.used') FROM v"""
    assert states(entries(sql)) == {"$.used": "UNKNOWN", "$.outside": "PRUNE"}


def test_other_values_and_always_literal_strings_do_not_blanket_protect_the_json():
    for sql in ('SELECT "tag" AS picked FROM events', "SELECT 'payload' AS picked FROM events"):
        assert states(entries(sql)) == {"$.used": "PRUNE", "$.outside": "PRUNE"}


def test_bare_double_quoted_json_null_check_does_not_read_its_keys():
    sql = 'SELECT id FROM events WHERE "payload" IS NOT NULL'
    assert states(entries(sql)) == {"$.used": "PRUNE", "$.outside": "PRUNE"}


def test_qualified_quoted_name_still_binds_normally():
    sql = """SELECT get_json_object(e."payload",'$.used') FROM events e"""
    assert states(entries(sql)) == {"$.used": "KEEP", "$.outside": "PRUNE"}



def test_ambiguous_comparison_value_does_not_eliminate_a_reachable_branch():
    sql = """WITH u AS (
       SELECT 'clk' AS kind, 'clk' AS match_tag, get_json_object(payload, '$.used') AS v FROM events
       UNION ALL SELECT 'show' AS kind, 'clk' AS match_tag, 'other' AS v)
       SELECT if(u.kind="match_tag",u.v,NULL) AS picked FROM u"""
    result = states(entries(sql))
    assert result["$.used"] in {"KEEP", "UNKNOWN"}
    assert result["$.outside"] == "PRUNE"



def test_quoted_path_argument_can_read_the_actual_path_column():
    sql = """WITH v AS (
        SELECT get_json_object(payload,'$.used') AS path_column, '{}' AS p FROM events)
        SELECT get_json_object(v.p,"path_column") FROM v"""
    assert states(entries(sql)) == {"$.used": "UNKNOWN", "$.outside": "PRUNE"}



def test_empty_text_filter_requires_a_proven_literal_not_a_same_named_column():
    sql = """SELECT id FROM events WHERE payload <> {} AND get_json_object(payload,'$.used') IS NOT NULL"""
    ambiguous = states(entries(sql.format('"{}"')))
    assert ambiguous == {"$.used": "KEEP", "$.outside": "KEEP"}
    definite_literal = states(entries(sql.format("'{}'")))
    assert definite_literal == {"$.used": "KEEP", "$.outside": "PRUNE"}
