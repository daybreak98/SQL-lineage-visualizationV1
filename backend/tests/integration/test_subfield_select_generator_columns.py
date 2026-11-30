import pytest
from fastapi.testclient import TestClient

from app.main import app


_VALUE = "get_json_object(e.payload, '$.items')"
_ARRAY = f"array({_VALUE})"


def _statuses(sql, paths=("$.items", "$.spare")):
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark",
            "pruning_targets": [{"source": "demo.events", "column": "payload", "paths": list(paths)}],
        })
    assert response.status_code == 200, response.text
    return {row["path"]: row["status"] for row in response.json()["pruning"]["entries"]}


@pytest.mark.parametrize(("inner", "outer", "status"), [
    (f"explode({_ARRAY})", "SELECT col FROM expanded", "KEEP"),
    (f"posexplode({_ARRAY}) AS (idx, val)", "SELECT val FROM expanded", "KEEP"),
    (f"posexplode({_ARRAY}) AS (idx, val)",
     "SELECT count(*) FROM expanded WHERE val = 'one,two'", "KEEP"),
    (f"posexplode({_ARRAY}) AS (idx, val)", "SELECT idx FROM expanded", "PRUNE"),
    (f"posexplode({_ARRAY})", "SELECT pos FROM expanded", "PRUNE"),
    (f"posexplode(custom_array({_VALUE})) AS (idx, val)", "SELECT idx FROM expanded", "UNKNOWN"),
    # This explicit value was already tracked, even though the row-count
    # proof for a split is deliberately limited to a particular separator.
    (f"explode(split({_VALUE}, ':')) AS val", "SELECT val FROM expanded", "KEEP"),
])
def test_generator_value_and_position_have_distinct_dependencies(inner, outer, status):
    assert _statuses(f"WITH expanded AS (SELECT {inner} FROM demo.events e) {outer}") == {
        "$.items": status, "$.spare": "PRUNE",
    }


def test_renamed_output_after_two_generator_slots_keeps_its_own_key():
    result = _statuses(f"""
        WITH expanded(idx, val, moved) AS (
            SELECT posexplode({_ARRAY}) AS (p, v),
                   get_json_object(e.payload, '$.tail') AS original
            FROM demo.events e
        )
        SELECT moved FROM expanded
    """, paths=("$.items", "$.tail", "$.spare"))
    assert result == {"$.items": "PRUNE", "$.tail": "KEEP", "$.spare": "PRUNE"}


def test_union_tracks_the_column_after_two_generated_outputs():
    result = _statuses("""
        WITH u AS (
            SELECT posexplode(array('v')) AS (p, v), 'fallback' AS tail
            UNION ALL
            SELECT 0, 'v', get_json_object(e.payload, '$.items') FROM demo.events e
        )
        SELECT tail FROM u
    """)
    assert result == {"$.items": "KEEP", "$.spare": "PRUNE"}
