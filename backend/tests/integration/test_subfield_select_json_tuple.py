import json

import pytest
from fastapi.testclient import TestClient

from app.main import app


def _results(sql, paths=("$.items", "$.other", "$.spare")):
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark",
            "pruning_targets": [{"source": "demo.events", "column": "payload", "paths": list(paths)}],
        })
    assert response.status_code == 200, response.text
    return {row["path"]: row["status"] for row in response.json()["pruning"]["entries"]}


@pytest.mark.parametrize(("alias", "query", "used"), [
    ("AS (x,y)", "SELECT x FROM parsed", "$.items"),
    ("", "SELECT c1 FROM parsed", "$.other"),
    ("AS (x,y)", "SELECT count(*) FROM parsed WHERE y = 'B'", "$.other"),
    ("AS (x,y)", "SELECT count(*) FROM parsed", None),
])
def test_select_json_tuple_reads_only_the_consumed_slot_and_never_needs_keys_just_to_count(alias, query, used):
    states = _results(f"""
        WITH parsed AS (
            SELECT json_tuple(e.payload, 'items', 'other') {alias} FROM demo.events e
        )
        {query}
    """)
    assert states == {key: "KEEP" if key == used else "PRUNE" for key in ("$.items", "$.other", "$.spare")}


def test_select_json_tuple_uses_the_same_escape_proof_as_lateral_json_tuple():
    decoded, preserved = ("$[" + json.dumps(name) + "]" for name in ('foo"bar', r'foo\"bar'))
    query = r"""
        WITH parsed AS (
            SELECT json_tuple(e.payload, 'items', 'foo\"bar') AS (x,y) FROM demo.events e
        )
    """
    paths = ("$.items", decoded, preserved, "$.spare")
    assert _results(query + "SELECT y FROM parsed", paths) == {
        "$.items": "PRUNE", decoded: "UNKNOWN", preserved: "UNKNOWN", "$.spare": "PRUNE",
    }
    assert _results(query + "SELECT x FROM parsed", paths) == {
        "$.items": "KEEP", decoded: "PRUNE", preserved: "PRUNE", "$.spare": "PRUNE",
    }


def test_unverified_json_tuple_binding_does_not_inherit_one_row_guarantee():
    # This checks explicit registration in the analyzer, not whether stock
    # Spark would accept the registration without OR REPLACE.
    sql = """
        CREATE TEMPORARY FUNCTION json_tuple AS 'example.UnverifiedGenerator';
        WITH parsed AS (
            SELECT json_tuple(split(get_json_object(e.payload, '$.items'), ',')) AS value
            FROM demo.events e
        )
        SELECT count(*) FROM parsed
    """
    assert _results(sql) == {"$.items": "UNKNOWN", "$.other": "PRUNE", "$.spare": "PRUNE"}


@pytest.mark.parametrize("name", ["demo.json_tuple", "\x60json_tuple\x60"])
def test_unproved_native_spelling_does_not_turn_possible_generator_into_scalar(name):
    sql = f"""
        WITH parsed AS (
            SELECT {name}(get_json_object(e.payload, '$.items'), 'key') AS item
            FROM demo.events e
        )
        SELECT count(*) FROM parsed
    """
    assert _results(sql) == {"$.items": "UNKNOWN", "$.other": "PRUNE", "$.spare": "PRUNE"}
