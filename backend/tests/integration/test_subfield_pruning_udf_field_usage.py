from fastapi.testclient import TestClient

from app.main import app


def _analyze(sql, hints, paths=None):
    target = {"source": "db.events", "column": "payload"}
    if paths is not None:
        target["paths"] = paths
    with TestClient(app) as client:
        result = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark", "pruning_targets": [target],
            "udf_field_usage": hints,
        })
    assert result.status_code == 200, result.text
    pruning = result.json()["pruning"]
    return {row["path"]: row for row in pruning["entries"]}, pruning["targets"][0]


def test_matching_used_argument_only_adds_positive_path_evidence():
    sql = ("WITH c AS (SELECT e.payload AS p FROM db.events e)\n"
           "SELECT app.decode_opaque(c.p), get_json_object(c.p, '$.visible') FROM c")
    hints = [
        {"name": "app.decode_opaque", "field": "p", "paths": ["$.item.id"]},
        {"name": "other.decode_opaque", "field": "p", "paths": ["$.wrong_function"]},
        {"name": "app.decode_opaque", "field": "payload", "paths": ["$.wrong_field"]},
        {"name": "app.decode_opaque", "field": "p", "paths": []},
    ]
    paths = ["$.item.id", "$.item", "$.item.sibling", "$.wrong_function", "$.wrong_field", "$.visible"]
    baseline, _ = _analyze(sql, [], paths)
    assert baseline["$.item.id"]["status"] == "UNKNOWN"
    rows, target = _analyze(sql, hints, paths)
    assert {path: row["status"] for path, row in rows.items()} == {
        "$.item.id": "KEEP", "$.item": "KEEP", "$.item.sibling": "UNKNOWN",
        "$.wrong_function": "UNKNOWN", "$.wrong_field": "UNKNOWN", "$.visible": "KEEP",
    }
    assert target["inventory_complete"] is False
    assert rows["$.item"]["evidence"] == [
        {"path": "$.item.id", "line": 2, "reason": "user_udf_field_usage"}
    ]
    assert "用户提供" in rows["$.item"]["reason"]
    observed, target = _analyze(sql, hints)
    assert set(observed) == {"$.visible", "$.item.id"}
    assert target["decision_scope"] == "OBSERVED_PATHS"
    assert target["inventory_complete"] is False


def test_no_hint_applied_to_dead_call_or_different_physical_source():
    sql = ("WITH dead AS (SELECT decode_opaque(payload) FROM db.events)\n"
           "SELECT decode_opaque(o.payload), get_json_object(e.payload, '$.visible')\n"
           "FROM db.events e CROSS JOIN db.other o")
    hints = [{"name": "decode_opaque", "field": "payload", "paths": ["$.not_used"]}]
    rows, _ = _analyze(sql, hints, ["$.visible", "$.not_used"])
    assert {path: row["status"] for path, row in rows.items()} == {
        "$.visible": "KEEP", "$.not_used": "PRUNE",
    }
    transformed = ("WITH c AS (SELECT COALESCE(payload, '{}') AS payload FROM db.events)\n"
                   "SELECT decode_opaque(c.payload) FROM c")
    rows, _ = _analyze(transformed, hints, ["$.not_used"])
    assert rows["$.not_used"]["status"] == "UNKNOWN"
