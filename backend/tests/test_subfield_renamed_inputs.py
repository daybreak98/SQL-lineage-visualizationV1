"""Positional contracts belong to each reference, including a star's exported slots."""

import pytest

from app.services.subfield import analyze_subfields
from app.services.subfield_local import analyze_local_bindings
from app.services.subfield_pruning import assess_pruning


def decisions(sql, schemas=None):
    targets = [{"source": "db.events", "column": "payload", "paths": ["$.pin", "$.spare"]}]
    result = assess_pruning(sql, "spark", targets, schemas or {}, {}, [])
    return {entry["path"]: entry["status"] for entry in result["entries"]}


@pytest.mark.parametrize("source, field, expected", [
    ("q(i,j) AS (SELECT * FROM s)", "j", "KEEP"),
    ("q(payload,id) AS (SELECT * FROM s)", "id", "KEEP"),
    ("q(payload,id) AS (SELECT * FROM s)", "payload", "PRUNE"),
    ("q(i,j) AS (SELECT t.* FROM s AS t(j,i))", "j", "KEEP"),
    ("q(i,j,k) AS (SELECT 1, s.* FROM s)", "k", "KEEP"),
    ("q(i,j,k) AS (SELECT s.*, 1 FROM s)", "k", "PRUNE"),
    ("q(i,j) AS (SELECT * FROM (SELECT * FROM s) x)", "j", "KEEP"),
    ("q(i,j,k) AS (SELECT * FROM s)", "j", "UNKNOWN"),
    ("q(j,j) AS (SELECT * FROM s)", "j", "UNKNOWN"),
])
def test_renamed_star_uses_producer_order(source, field, expected):
    sql = (f"WITH s AS (SELECT e.id, e.payload FROM db.events e), {source} "
           f"SELECT get_json_object(q.{field}, '$.pin') FROM q")
    assert decisions(sql) == {"$.pin": expected, "$.spare": "PRUNE"}


@pytest.mark.parametrize("field, expected", [
    ("t.j", "KEEP"), ("u.i", "KEEP"), ("u.j", "PRUNE"), ("t.i", "PRUNE"),
])
def test_two_namespaces_for_same_cte(field, expected):
    sql = ("WITH s AS (SELECT e.id,e.payload FROM db.events e) "
           f"SELECT get_json_object({field}, '$.pin') "
           "FROM s AS t(i,j) JOIN s AS u(j,i) ON t.i = u.j")
    assert decisions(sql) == {"$.pin": expected, "$.spare": "PRUNE"}


def test_two_references_using_identical_visible_name_in_one_projection():
    sql = ("WITH s AS (SELECT e.id,e.payload FROM db.events e) "
           "SELECT get_json_object(t.j, '$.pin'), get_json_object(u.j, '$.spare') "
           "FROM s AS t(i,j) JOIN s AS u(j,i) ON t.i = u.j")
    assert decisions(sql) == {"$.pin": "KEEP", "$.spare": "PRUNE"}


def test_physical_star_needs_same_version_order_even_with_column_names():
    sql = ("WITH q(i,j) AS (SELECT * FROM db.events) "
           "SELECT get_json_object(q.j, '$.pin') FROM q")
    spec = {"version": "v1", "evidence": "fixture", "columns": ["payload", "id"], "complete": True}
    assert decisions(sql, {"db.events": spec}) == {"$.pin": "UNKNOWN", "$.spare": "PRUNE"}
    spec["select_star_order"] = {
        "profile": "SPARK_VISIBLE_INPUT_ORDER", "column_count": 2, "version": "v1",
        "members": [{"name": "id", "source_ordinal": 1}, {"name": "payload", "source_ordinal": 2}],
    }
    assert decisions(sql, {"db.events": spec}) == {"$.pin": "KEEP", "$.spare": "PRUNE"}
    spec["version"] = "v2"
    assert decisions(sql, {"db.events": spec}) == {"$.pin": "UNKNOWN", "$.spare": "PRUNE"}


def test_projection_producers_and_json_reads_follow_each_reference_position():
    sql = ("WITH s AS (SELECT e.id,e.payload FROM db.events e) "
           "SELECT get_json_object(t.id,'$.pin'), get_json_object(u.id,'$.spare') "
           "FROM s AS t(payload,id) JOIN s AS u(id,payload) ON t.payload=u.id")
    analysis = analyze_local_bindings(sql, "spark")
    sites = [(r["column"], r["path"]) for r in analysis["facts"]["uses"] if r["path"] != "$"]
    assert sites == [("payload", "$.pin"), ("id", "$.spare")]
    assert [(r["expression"], r["binding"]["producer"]["slot"]) for r in analysis["column_bindings"]
            if r["clause"] == "SELECT" and r["binding"]["kind"] == "PROJECTION"] == [("t.id", 2), ("u.id", 1)]


def test_forward_star_reads_follow_cte_exported_positions():
    sql = ("WITH s AS (SELECT e.id,e.payload FROM db.events e), q(payload,id) AS (SELECT * FROM s) "
           "SELECT get_json_object(q.id, '$.pin') FROM q")
    facts = analyze_subfields(sql, "spark")
    assert [(r["column"], r["path"]) for r in facts["uses"] if r["path"] != "$"] == [("payload", "$.pin")]


def test_physical_order_does_not_claim_a_direct_physical_token():
    sql = "SELECT get_json_object(e.id, '$.pin') FROM db.events e(payload,id)"
    spec = {"version": "v1", "evidence": "fixture", "columns": ["payload", "id"], "complete": True,
            "select_star_order": {
                "profile": "SPARK_VISIBLE_INPUT_ORDER", "column_count": 2, "version": "v1",
                "members": [{"name": "id", "source_ordinal": 1}, {"name": "payload", "source_ordinal": 2}],
            }}
    facts = analyze_subfields(sql, "spark", {"db.events": spec})
    use, = facts["uses"]
    assert (use["column"], use["path"]) == ("payload", "$.pin")
    assert "named_source_binding" not in use
    spec["version"] = "v2"
    assert analyze_subfields(sql, "spark", {"db.events": spec})["uses"] == []


@pytest.mark.parametrize("expression", [
    "struct(e.*)", "to_json(struct(e.*))", "to_json(struct(*))", "count(DISTINCT e.*)",
])
def test_star_arguments_consume_visible_columns(expression):
    assert decisions(f"SELECT {expression} FROM db.events e") == {"$.pin": "KEEP", "$.spare": "KEEP"}


@pytest.mark.parametrize("expression", ["f(*)", "f(e.*)", "f(struct(e.*))", "f(to_json(struct(*)))"])
def test_star_arguments_of_opaque_functions_report_an_explicit_gap(expression):
    sql = f"SELECT {expression} FROM db.events e"
    target = {"source": "db.events", "column": "payload", "paths": ["$.pin"]}
    entry, = assess_pruning(sql, "spark", [target], {}, {}, [])["entries"]
    assert (entry["status"], entry["gaps"]) == ("UNKNOWN", ["OPAQUE_STAR_ARGUMENT"])


def test_visible_sources_and_projected_columns_limit_star_consumption():
    joined = " FROM db.events e JOIN db.dimension d ON e.id=d.id"
    for expr in ("count(*)", "struct(d.*)", "to_json(struct(d.*))", "f(d.*)"):
        assert decisions("SELECT " + expr + joined) == {"$.pin": "PRUNE", "$.spare": "PRUNE"}
    sql = ("WITH s AS (SELECT get_json_object(e.payload, '$.pin') AS value FROM db.events e) "
           "SELECT struct(s.*) FROM s")
    assert decisions(sql) == {"$.pin": "KEEP", "$.spare": "PRUNE"}


def test_shadowed_or_partially_observed_star_serializer_stays_uncertain():
    for sql in ("CREATE TEMPORARY FUNCTION to_json AS 'demo.Writer'; "
                "SELECT to_json(struct(e.*)) FROM db.events e",
                "SELECT get_json_object(to_json(struct(e.*)), '$.other') FROM db.events e"):
        assert decisions(sql) == {"$.pin": "UNKNOWN", "$.spare": "UNKNOWN"}


def test_order_by_known_prefix_before_unknown_star_preserves_read():
    sql = ("WITH s AS (SELECT get_json_object(e.payload, '$.pin') AS k, e.* "
           "FROM db.events e ORDER BY 1 LIMIT 1) SELECT count(*) FROM s")
    assert decisions(sql) == {"$.pin": "KEEP", "$.spare": "PRUNE"}
