import pytest
from fastapi.testclient import TestClient

from app.main import app


_READ = "GET_JSON_OBJECT(e.payload,'$.items')"
_SPLIT = f"SPLIT({_READ}, ',')"
_ARRAY = f"FROM_JSON({_READ},'ARRAY<STRING>')"
_MAP_ARRAY = f"FROM_JSON({_READ},'array<map<string,string>>')"


def _statement(array, generator="EXPLODE", outer="", relation="db.events e"):
    return f"SELECT e.id FROM {relation} LATERAL VIEW {outer}{generator}({array}) lv AS item"


def _prune(sql, *, dialect="spark", **params):
    with TestClient(app) as api:
        response = api.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": dialect,
            "pruning_targets": [{"source": "db.events", "column": "payload",
                                 "paths": ["$.items", "$.items::json.first", "$.unrelated"]}],
            **params,
        })
    assert response.status_code == 200, response.text
    return {entry["path"]: entry for entry in response.json()["pruning"]["entries"]}


@pytest.mark.parametrize("array", [_SPLIT, _ARRAY, _MAP_ARRAY])
def test_inner_explode_protects_the_fixed_source_key_even_when_item_is_unused(array):
    rows = _prune(_statement(array))
    assert rows["$.items"]["status"] == "KEEP"
    assert rows["$.items"]["evidence"] == [
        {"path": "$.items", "line": 1, "reason": "inner_explode_row_control"},
    ]
    assert all(e["path"] == "$.items" for e in rows["$.items::json.first"]["evidence"])
    assert rows["$.unrelated"]["status"] == "PRUNE"


def test_unqualified_carrier_is_supported_only_when_unique_in_the_lateral_prefix():
    array = _SPLIT.replace("e.payload", "payload")
    assert _prune(_statement(array))["$.items"]["status"] == "KEEP"
    sql = _statement(array, relation="db.events e JOIN db.other p ON e.id=p.id")
    assert _prune(sql)["$.items"]["status"] == "UNKNOWN"


@pytest.mark.parametrize(("sql", "dialect"), [
    (_statement(_SPLIT, outer="OUTER "), "spark"),
    (_statement(_ARRAY, generator="EXPLODE_OUTER"), "spark"),
    (_statement(f"SPLIT({_READ},e.separator)"), "spark"),
    (_statement(f"FROM_JSON({_READ},e.ddl)"), "spark"),
    (_statement(f"FROM_JSON({_READ},'ARRAY<UNKNOWN>')"), "spark"),
    (_statement(f"FROM_JSON({_READ},'ARRAY<STRING')"), "spark"),
    (_statement(f"FROM_JSON({_READ},'ARRAY<STRING>',map('mode','FAILFAST'))"), "spark"),
    (_statement(f"custom_array_udf({_READ})"), "spark"),
    (_statement(_SPLIT.replace("e.payload", "unknown_alias.payload")), "spark"),
    (_statement(_SPLIT.replace("'$.items'", "e.json_path")), "spark"),
    (_statement(_SPLIT.replace("'$.items'", '"$.items"')), "spark"),
    (_statement(_SPLIT, generator="some_db.explode"), "spark"),
    ("CREATE TEMPORARY FUNCTION explode AS 'sample.Custom'; " + _statement(_SPLIT), "spark"),
    ("CREATE TEMPORARY FUNCTION split AS 'sample.Custom'; " + _statement(_SPLIT), "spark"),
    (_statement(_SPLIT) + "; CREATE TEMPORARY FUNCTION split AS 'sample.Custom';", "spark"),
    ("CREATE TEMPORARY FUNCTION from_json AS 'sample.Custom'; " + _statement(_ARRAY), "spark"),
    ("CREATE TEMPORARY FUNCTION get_json_object AS 'sample.Custom'; " + _statement(_ARRAY), "spark"),
    (_statement(_SPLIT), "hive"),
])
def test_outer_unbound_dynamic_or_shadowed_generators_do_not_claim_row_proof(sql, dialect):
    row = _prune(sql, dialect=dialect)["$.items"]
    assert row["status"] == "UNKNOWN"
    assert all(e["reason"] != "inner_explode_row_control" for e in row["evidence"])


def test_unused_cte_does_not_protect_its_generator_key():
    sql = "WITH dead AS (" + _statement(_ARRAY) + ") SELECT e.id FROM db.events e"
    assert _prune(sql)["$.items"]["status"] == "PRUNE"


def test_complete_schema_excluding_carrier_cannot_authorize_row_proof():
    schemas = {"db.events": {"columns": ["id"], "complete": True,
                            "version": "fixture-1", "evidence": "validated fixture DDL"}}
    row = _prune(_statement(_SPLIT), source_schemas=schemas)["$.items"]
    assert row["status"] == "UNKNOWN"
    assert all(e["reason"] != "inner_explode_row_control" for e in row["evidence"])
