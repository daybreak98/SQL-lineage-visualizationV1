"""Do not infer a tuple's key or its effect on rows from a function name."""
import json

import pytest
from fastapi.testclient import TestClient

from app.main import app


_REBIND = (
    "CREATE TEMPORARY FUNCTION json_tuple AS "
    "'org.apache.hadoop.hive.ql.udf.generic.GenericUDTFExplode'; "
)


def entries(sql, dialect, paths):
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": dialect,
            "pruning_targets": [{"source": "db.events", "column": "payload", "paths": paths}],
        })
    assert response.status_code == 200, response.text
    return {row["path"]: row for row in response.json()["pruning"]["entries"]}


def states(rows):
    return {path: row["status"] for path, row in rows.items()}


def quoted_key(value, parent="$"):
    return parent + "[" + json.dumps(value) + "]"


@pytest.mark.parametrize("projection", ["e.id", "g.item"])
def test_hive_same_name_table_function_can_change_rows_or_output(projection):
    sql = _REBIND + (f"SELECT {projection} FROM db.events e LATERAL VIEW "
                     "json_tuple(split(get_json_object(e.payload,'$.hidden'),',')) g AS item")
    rows = entries(sql, "hive", ["$.hidden", "$.outside"])
    assert states(rows) == {"$.hidden": "UNKNOWN", "$.outside": "PRUNE"}
    assert any(e["path"] == "$.hidden" and e["reason"] == "lateral_row_control"
               for e in rows["$.hidden"]["evidence"])


def test_native_tuple_without_consumed_slots_does_not_read_keys_for_row_count():
    sql = "SELECT e.id FROM db.events e LATERAL VIEW json_tuple(e.payload,'hidden') g AS item"
    for engine in ("hive", "spark"):
        assert states(entries(sql, engine, ["$.hidden", "$.outside"])) == {
            "$.hidden": "PRUNE", "$.outside": "PRUNE",
        }


@pytest.mark.parametrize("carrier, parent", [
    ("e.payload", "$"),
    ("get_json_object(e.payload,'$.scope')", "$.scope"),
])
def test_spark_native_tuple_does_not_guess_the_escape_mode(carrier, parent):
    value = r"""'foo\"bar'"""
    sql = f"SELECT g.item FROM db.events e LATERAL VIEW json_tuple({carrier},{value}) g AS item"
    decoded, preserved = (quoted_key(key, parent) for key in ('foo"bar', r'foo\"bar'))
    rows = entries(sql, "spark", [decoded, preserved, "$.outside"])
    assert states(rows) == {decoded: "UNKNOWN", preserved: "UNKNOWN", "$.outside": "PRUNE"}
    observed = quoted_key(r'foo\"bar', parent if parent == "$" else parent + "::json")
    assert rows[preserved]["evidence"][0]["path"] == observed
    assert "反斜杠" in rows[preserved]["reason"]


@pytest.mark.parametrize("mode", ["false", "true"])
def test_spark_native_tuple_uses_the_key_from_a_declared_mode(mode):
    sql = (f"SET spark.sql.parser.escapedStringLiterals={mode}; "
           r"""SELECT g.item FROM db.events e LATERAL VIEW json_tuple(e.payload,'foo\"bar') g AS item""")
    decoded, preserved = (quoted_key(key) for key in ('foo"bar', r'foo\"bar'))
    chosen, other = (preserved, decoded) if mode == "true" else (decoded, preserved)
    assert states(entries(sql, "spark", [chosen, other, "$.outside"])) == {
        chosen: "KEEP", other: "UNKNOWN", "$.outside": "UNKNOWN",
    }


def test_unused_uncertain_tuple_slot_does_not_hide_independent_safe_paths():
    sql = (r"""SELECT g.good FROM db.events e """
           r"""LATERAL VIEW json_tuple(e.payload,'keep','foo\"bar') g AS good, unused""")
    paths = ["$.keep", quoted_key(r'foo\"bar'), "$.outside"]
    assert states(entries(sql, "spark", paths)) == {
        paths[0]: "KEEP", paths[1]: "PRUNE", paths[2]: "PRUNE",
    }



def test_tuple_template_key_has_no_known_physical_name():
    value = "'" + chr(36) + "{which}'"
    sql = f"SELECT g.item FROM db.events e LATERAL VIEW json_tuple(e.payload,{value}) g AS item"
    rows = entries(sql, "spark", ["$.a", "$.b"])
    assert states(rows) == {"$.a": "UNKNOWN", "$.b": "UNKNOWN"}
    assert rows["$.b"]["evidence"][0]["path"] == "$"



def test_automatic_candidates_include_both_proven_written_key_options():
    sql = r"""SELECT g.item FROM db.events e LATERAL VIEW json_tuple(e.payload,'foo\"bar') g AS item"""
    rows = entries(sql, "spark", None)
    for key in ('foo"bar', r'foo\"bar'):
        assert rows[quoted_key(key)]["status"] == "UNKNOWN"


def test_ambiguous_slot_does_not_bypass_reparse_type_proof():
    sql = (r"""WITH v AS (SELECT g.item AS c FROM db.events e """
           r"""LATERAL VIEW json_tuple(e.payload,'foo\"bar') g AS item """
           "UNION ALL SELECT CAST(9 AS INT) AS c) SELECT get_json_object(v.c,'$.id') FROM v")
    key = quoted_key(r'foo\"bar')
    rows = entries(sql, "spark", [key + "::json.id", "$.outside"])
    assert states(rows) == {key + "::json.id": "UNKNOWN", "$.outside": "PRUNE"}
    assert rows[key + "::json.id"]["evidence"][0]["path"] == key
