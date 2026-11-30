import pytest
from fastapi.testclient import TestClient

from app.main import app


_READ = "get_json_object(e.payload, '$.items')"
_SPLIT = f"split({_READ}, ',')"
_FROM_SCALAR = f"explode((SELECT {_SPLIT} FROM db.events e LIMIT 1)) g"


def _entries(sql):
    with TestClient(app) as client:
        resp = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark",
            "source_schemas": {"db.events": {
                "columns": ["payload"], "complete": True, "version": "fixture", "evidence": "source schema",
            }},
            "pruning_targets": [{"source": "db.events", "column": "payload", "paths": ["$.items", "$.peer"]}],
        })
    assert resp.status_code == 200, resp.text
    return {row["path"]: row for row in resp.json()["pruning"]["entries"]}


def test_from_generator_visits_scalar_query_even_with_an_independent_bound_branch():
    rows = _entries(f"SELECT count(*) FROM {_FROM_SCALAR} UNION ALL SELECT count(*) FROM db.events")
    assert rows["$.items"]["status"] == "KEEP"
    assert rows["$.peer"]["status"] == "PRUNE"
    assert any(item["line"] == 1 and item["path"] == "$.items" for item in rows["$.items"]["evidence"])


@pytest.mark.parametrize(("output", "status"), [("count(*)", "PRUNE"), ("g.col", "KEEP")])
def test_fixed_array_inside_scalar_argument_distinguishes_rows_and_values(output, status):
    rows = _entries(f"SELECT {output} FROM explode((SELECT array({_READ}) FROM db.events e LIMIT 1)) g")
    assert {p: r["status"] for p, r in rows.items()} == {"$.items": status, "$.peer": "PRUNE"}


@pytest.mark.parametrize("sql", [
    f"SELECT count(*) FROM db.events e CROSS JOIN LATERAL explode({_SPLIT}) g",
    f"SELECT g.col FROM db.events e CROSS JOIN LATERAL explode(array({_READ})) g",
])
def test_existing_lateral_uses_still_localize_unknown_input(sql):
    assert {p: r["status"] for p, r in _entries(sql).items()} == {"$.items": "UNKNOWN", "$.peer": "PRUNE"}


def test_unverified_from_generator_uses_scalar_argument_without_guessing_binding():
    rows = _entries(f"SELECT count(*) FROM custom.{_FROM_SCALAR}")
    assert {p: r["status"] for p, r in rows.items()} == {"$.items": "UNKNOWN", "$.peer": "PRUNE"}


@pytest.mark.parametrize(("array_source", "status"), [("events", "KEEP"), ("other_events", "PRUNE")])
def test_lateral_generator_visits_its_scalar_query(array_source, status):
    generator = _FROM_SCALAR.replace("db.events e", f"db.{array_source} e")
    rows = _entries(f"SELECT count(*) FROM (SELECT 1) seed CROSS JOIN LATERAL {generator} "
                    "UNION ALL SELECT count(*) FROM db.events")
    assert {p: r["status"] for p, r in rows.items()} == {"$.items": status, "$.peer": "PRUNE"}
    if status == "KEEP":
        assert any(item["line"] == 1 and item["path"] == "$.items" for item in rows["$.items"]["evidence"])
