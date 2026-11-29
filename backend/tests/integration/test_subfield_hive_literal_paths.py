"""Official pruning API uses only original, verified Hive path steps."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


def entries(sql, paths, dialect="hive", udf_sql=None):
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": dialect, "udf_sql": udf_sql,
            "pruning_targets": [{"source": "db.events", "column": "payload", "paths": paths}],
        })
    assert response.status_code == 200, response.text
    return {row["path"]: row for row in response.json()["pruning"]["entries"]}


def states(sql, paths, dialect="hive"):
    return {path: entry["status"] for path, entry in entries(sql, paths, dialect).items()}


@pytest.mark.parametrize("suffix", ('["leaf"]', r"[\'leaf\']"))
def test_hive_quoted_brackets_cannot_exclude_a_sibling_of_the_written_object(suffix):
    sql = f"SELECT get_json_object(e.payload, '$.obj{suffix}') FROM db.events e"
    rows = entries(sql, ["$.obj.leaf", "$.obj.hidden", "$.outside"])
    assert {path: row["status"] for path, row in rows.items()} == {
        "$.obj.leaf": "UNKNOWN", "$.obj.hidden": "UNKNOWN", "$.outside": "PRUNE",
    }
    assert rows["$.obj.hidden"]["evidence"][0]["path"] == "$.obj"


def test_canonical_hive_path_and_existing_spark_parse_stay_narrow():
    sql = "SELECT get_json_object(payload, '$.obj.leaf') FROM db.events"
    paths = ["$.obj.leaf", "$.obj.hidden", "$.outside"]
    wanted = {"$.obj.leaf": "KEEP", "$.obj.hidden": "PRUNE", "$.outside": "PRUNE"}
    assert states(sql, paths) == wanted
    assert states(sql.replace(".obj.leaf", '.obj["leaf"]'), paths, "spark") == wanted


def test_hive_can_read_a_real_index_hidden_inside_a_quoted_bracket():
    sql = """SELECT get_json_object(payload, '$.obj["a[0]"]') FROM db.events"""
    rows = entries(sql, ["$.obj[0].hidden", "$.outside"])
    assert rows["$.obj[0].hidden"]["status"] == "UNKNOWN"
    assert rows["$.obj[0].hidden"]["evidence"][0]["path"] == "$.obj"
    assert rows["$.outside"]["status"] == "PRUNE"


def test_quoted_bracket_keeps_the_gap_inside_the_reparsed_parent():
    sql = '''SELECT get_json_object(get_json_object(payload, '$.root'), '$.obj["leaf"]') FROM db.events'''
    paths = ["$.root::json.obj.hidden", "$.root.obj.hidden", "$.root.outside"]
    rows = entries(sql, paths)
    assert {path: row["status"] for path, row in rows.items()} == {
        "$.root::json.obj.hidden": "UNKNOWN", "$.root.obj.hidden": "UNKNOWN", "$.root.outside": "PRUNE",
    }
    assert rows["$.root.obj.hidden"]["evidence"][0]["path"] == "$.root::json.obj"


def test_partial_path_does_not_drop_hive_array_projection_safety():
    sql = '''SELECT get_json_object(payload, '$.groups.obj["leaf"]') FROM db.events'''
    assert states(sql, ["$.groups[0].obj.hidden", "$.groups[0].peer", "$.outside"]) == {
        "$.groups[0].obj.hidden": "UNKNOWN", "$.groups[0].peer": "PRUNE", "$.outside": "PRUNE",
    }


def test_same_named_custom_function_cannot_prove_a_parent_prefix():
    sql = ("""CREATE TEMPORARY FUNCTION get_json_object AS 'example.Custom'; """
           '''SELECT get_json_object(payload, '$.obj["leaf"]') FROM db.events''')
    assert states(sql, ["$.obj.hidden", "$.outside"]) == {
        "$.obj.hidden": "UNKNOWN", "$.outside": "UNKNOWN",
    }


def test_path_punctuation_is_not_a_standard_jsonpath_key_or_separator():
    rows = entries(
        "SELECT get_json_object(payload, '$.a/b'), get_json_object(payload, '$.ns:key'),"
        " get_json_object(payload, '$.a-b') FROM db.events",
        ["$.a", '$["a/b"]', '$["ns:key"]', "$.ns.key", '$["a-b"]', "$.outside"],
    )
    assert {path: row["status"] for path, row in rows.items()} == {
        "$.a": "UNKNOWN", '$["a/b"]': "PRUNE", '$["ns:key"]': "KEEP",
        "$.ns.key": "PRUNE", '$["a-b"]': "KEEP", "$.outside": "PRUNE",
    }
    assert rows["$.a"]["evidence"][0]["path"] == "$.a"


def test_unverified_literal_escape_cannot_complete_an_unfinished_key():
    rows = entries(
        r"SELECT get_json_object(payload, '$.root.a\u0062') FROM db.events",
        ["$.root.a", "$.root.ab", "$.outside"],
    )
    assert {path: row["status"] for path, row in rows.items()} == {
        "$.root.a": "UNKNOWN", "$.root.ab": "UNKNOWN", "$.outside": "PRUNE",
    }
    assert rows["$.root.ab"]["evidence"][0]["path"] == "$.root"


def test_macro_actual_path_checks_its_own_written_literal():
    sql = """SELECT pick(payload, '$.obj["leaf"]'), pick(payload, '$.other.used') FROM db.events"""
    rows = entries(sql, ["$.obj.hidden", "$.other.used", "$.other.unused"], udf_sql=(
        "CREATE TEMPORARY MACRO pick(doc STRING, path STRING) get_json_object(doc, path);"
    ))
    assert {path: row["status"] for path, row in rows.items()} == {
        "$.obj.hidden": "UNKNOWN", "$.other.used": "KEEP", "$.other.unused": "PRUNE",
    }


def test_automatic_paths_include_the_proven_hive_scope_not_only_the_legacy_parse():
    rows = entries("SELECT get_json_object(payload, '$.a/b') FROM db.events", None)
    assert rows["$.a"]["status"] == "UNKNOWN"
