"""Use the actual Spark key and path spellings to classify deletion."""
import json

import pytest
from fastapi.testclient import TestClient

from app.main import app


def entries(value, paths, udf_sql=None, prefix=""):
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": f"{prefix}SELECT {value} FROM db.events e",
            "dialect": "spark", "udf_sql": udf_sql,
            "pruning_targets": [{"source": "db.events", "column": "payload", "paths": paths}],
        })
    assert response.status_code == 200, response.text
    return {row["path"]: row for row in response.json()["pruning"]["entries"]}


def states(rows):
    return {path: row["status"] for path, row in rows.items()}


@pytest.mark.parametrize("value, actual, decoy", [
    ("get_json_object(e.payload,'$.obj:leaf')", '$["obj:leaf"].hidden', "$.obj.leaf.hidden"),
    ("get_json_object(e.payload,'$. key')", "$.key", '$[" key"]'),
    ("get_json_object(e.payload,'$.key ')", '$["key "]', "$.key"),
])
def test_spark_only_keeps_the_key_its_native_lookup_can_read(value, actual, decoy):
    assert states(entries(value, [actual, decoy, "$.outside"])) == {
        actual: "KEEP", decoy: "PRUNE", "$.outside": "PRUNE",
    }


def test_a_second_extraction_keeps_the_literal_carrier_after_normalization():
    rows = entries("get_json_object(get_json_object(e.payload,'$.obj:path'),'$.key')",
                   ['$["obj:path"]::json.key', "$.obj.path::json.key", '$["obj:path"]::json.peer'])
    assert states(rows) == {'$["obj:path"]::json.key': "KEEP",
                            "$.obj.path::json.key": "PRUNE", '$["obj:path"]::json.peer': "PRUNE"}
    assert rows['$["obj:path"]::json.key']["evidence"][0]["path"] == '$["obj:path"]::json.key'


@pytest.mark.parametrize("suffix", ['["leaf"]', "[ * ].leaf"])
def test_unverified_suffix_does_not_certify_a_narrow_read(suffix):
    rows = entries(f"get_json_object(e.payload,'$.obj{suffix}')",
                   ["$.obj.leaf", "$.obj.hidden", "$.outside"])
    assert states(rows) == {"$.obj.leaf": "UNKNOWN", "$.obj.hidden": "UNKNOWN", "$.outside": "PRUNE"}
    assert rows["$.obj.hidden"]["evidence"][0]["path"] == "$.obj"


def test_bound_macro_preserves_the_written_actual_literal():
    rows = entries("pick(e.payload,'$.obj:path')", ['$["obj:path"]', "$.obj.path", "$.other"],
                   "CREATE TEMPORARY MACRO pick(doc STRING, path STRING) get_json_object(doc,path);")
    assert states(rows) == {'$["obj:path"]': "KEEP", "$.obj.path": "PRUNE", "$.other": "PRUNE"}


@pytest.mark.parametrize("path", ["$.items[*].id", "$.items[0].id", "$.items[ 0].id"])
def test_standard_array_access_remains_precise(path):
    rows = entries(f"get_json_object(e.payload,'{path}')",
                   ["$.items[0].id", "$.items[0].peer", "$.outside"])
    assert states(rows) == {"$.items[0].id": "KEEP", "$.items[0].peer": "PRUNE", "$.outside": "PRUNE"}



def quoted_child(parent, name):
    return parent + "[" + json.dumps(name) + "]"


@pytest.mark.parametrize("parent", ["$", "$.scope"])
def test_spark_escape_without_session_evidence_protects_both_physical_keys(parent):
    value = "get_json_object(e.payload,'" + parent + r""".foo\"bar'), get_json_object(e.payload,'$.ordinary')"""
    plain = quoted_child(parent, 'foo"bar')
    escaped = quoted_child(parent, r'foo\"bar')
    rows = entries(value, [plain, escaped, "$.outside", "$.ordinary"])
    assert states(rows) == {plain: "UNKNOWN", escaped: "UNKNOWN",
                            "$.outside": "PRUNE" if parent != "$" else "UNKNOWN", "$.ordinary": "KEEP"}
    assert rows[escaped]["evidence"][0]["path"] == parent


@pytest.mark.parametrize("mode", ["false", "true"])
def test_explicit_mode_is_not_a_column_level_pruning_permission(mode):
    parent = "$.scope"
    value = r"""get_json_object(e.payload,'$.scope.foo\"bar')"""
    plain = quoted_child(parent, 'foo"bar')
    escaped = quoted_child(parent, r'foo\"bar')
    chosen, alternative = (plain, escaped) if mode == "false" else (escaped, plain)
    rows = entries(value, [plain, escaped, "$.outside"],
                   prefix=f"SET spark.sql.parser.escapedStringLiterals={mode}; ")
    assert states(rows) == {chosen: "KEEP", alternative: "UNKNOWN", "$.outside": "UNKNOWN"}
    assert "SET" in rows["$.outside"]["reason"]


@pytest.mark.parametrize("suffix", [".*", r"[\'*\']"])
def test_object_wildcard_is_not_a_narrow_key_or_an_array_index(suffix):
    rows = entries(f"get_json_object(e.payload,'$.scope{suffix}')", ["$.scope.member", "$.outside"])
    assert states(rows) == {"$.scope.member": "UNKNOWN", "$.outside": "PRUNE"}
    assert rows["$.scope.member"]["evidence"][0]["path"] == "$.scope"



@pytest.mark.parametrize("name, physical", [
    ("leaf.part", '$.obj["leaf.part"]'), (" leaf", "$.obj.leaf"),
    ("\u00a0leaf", '$.obj["\u00a0leaf"]'), ("leaf ", '$.obj["leaf "]'),
])
def test_bracket_key_requires_mode_proof_and_only_skips_ascii_leading_space(name, physical):
    value = "get_json_object(e.payload,'$.obj" + r"[\'" + name + r"\']')"
    rows = entries(value, [physical, "$.obj.peer", "$.outside"])
    assert states(rows) == {physical: "UNKNOWN", "$.obj.peer": "UNKNOWN", "$.outside": "PRUNE"}
    assert rows[physical]["evidence"][0]["path"] == "$.obj"
    known = entries(value, [physical], prefix="SET spark.sql.parser.escapedStringLiterals=false; ")
    assert known[physical]["status"] == "KEEP"
    assert known[physical]["evidence"][0]["path"] == physical


def test_an_unmodelled_command_cannot_carry_a_mode_into_later_sql():
    plain = quoted_child("$.scope", 'foo"bar')
    escaped = quoted_child("$.scope", r'foo\"bar')
    rows = entries(r"""get_json_object(e.payload,'$.scope.foo\"bar')""", [plain, escaped],
                   prefix="SET spark.sql.parser.escapedStringLiterals=true; RESET; ")
    assert states(rows) == {plain: "UNKNOWN", escaped: "UNKNOWN"}
