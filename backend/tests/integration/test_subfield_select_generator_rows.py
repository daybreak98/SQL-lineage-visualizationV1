import pytest
from fastapi.testclient import TestClient

from app.main import app


_READ = "get_json_object(e.payload, '$.items')"
_ARRAY = f"split({_READ}, ',')"
_TARGET = {"source": "demo.events", "column": "payload", "paths": ["$.items", "$.spare"]}


def _entries(sql):
    with TestClient(app) as client:
        result = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark", "pruning_targets": [_TARGET],
        })
    assert result.status_code == 200, result.text
    return {e["path"]: e for e in result.json()["pruning"]["entries"]}


@pytest.mark.parametrize("projection", [
    f"explode({_ARRAY}) AS n",
    f"explode_outer({_ARRAY}) AS n",
    f"posexplode({_ARRAY}) AS (pos, n)",
])
def test_even_unselected_generator_value_controls_result_count(projection):
    rows = _entries(f"""
        WITH expanded AS (SELECT {projection} FROM demo.events e)
        SELECT COUNT(*) FROM expanded
    """)
    assert rows["$.items"]["status"] == "KEEP"
    assert rows["$.spare"]["status"] == "PRUNE"
    assert any(e["reason"] == "projection_generator_row_control" for e in rows["$.items"]["evidence"])


@pytest.mark.parametrize(("projection", "source"), [
    (f"{_ARRAY} AS n", "expanded"),
    (f"explode(array({_READ})) AS n", "expanded"),
    (f"explode({_ARRAY}) AS n", "demo.events"),
])
def test_unread_scalar_fixed_generator_and_unused_cte_do_not_keep_json(projection, source):
    rows = _entries(f"""
        WITH expanded AS (SELECT {projection} FROM demo.events e)
        SELECT COUNT(*) FROM {source}
    """)
    assert {p: r["status"] for p, r in rows.items()} == {"$.items": "PRUNE", "$.spare": "PRUNE"}


def test_fixed_row_count_does_not_remove_a_consumed_generated_value():
    rows = _entries(f"""
        WITH expanded AS (SELECT explode(array({_READ})) AS n FROM demo.events e)
        SELECT n FROM expanded
    """)
    assert {p: r["status"] for p, r in rows.items()} == {"$.items": "KEEP", "$.spare": "PRUNE"}


def test_unverified_array_constructor_does_not_prove_fixed_row_count():
    # This exercises the analyzer's explicit-registration handling, not
    # whether a specific Spark distribution permits this routine replacement.
    rows = _entries(f"""
        CREATE TEMPORARY FUNCTION array AS 'some.CustomArray';
        WITH expanded AS (SELECT explode(array({_READ})) AS n FROM demo.events e)
        SELECT COUNT(*) FROM expanded
    """)
    assert rows["$.items"]["status"] == "UNKNOWN"
    assert rows["$.spare"]["status"] == "PRUNE"
