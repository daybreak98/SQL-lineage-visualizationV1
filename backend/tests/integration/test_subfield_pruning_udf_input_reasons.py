"""Use located, exact UDF argument origins only to explain existing gaps."""
from fastapi.testclient import TestClient

from app.main import app


def analyze(sql, paths, *, dialect="spark"):
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql,
            "dialect": dialect,
            "pruning_targets": [{"source": "db.events", "column": "payload", "paths": paths}],
        })
    assert response.status_code == 200, response.text
    result = response.json()["pruning"]
    return {row["path"]: row for row in result["entries"]}


def test_exact_cte_inputs_to_an_opaque_function_get_an_argument_location():
    sql = """WITH picked AS (
    SELECT get_json_object(payload, '$.package.identity') AS id,
           get_json_object(payload, '$.alternate') AS fallback,
           get_json_object(payload, '$.visible') AS visible
    FROM db.events
)
SELECT CAST(default.photo_id_decrypt('PRIVATE_LITERAL', COALESCE(p.id, p.fallback)) AS BIGINT),
       p.visible
FROM picked p"""
    rows = analyze(sql, ["$.package.identity", "$.alternate", "$.visible", "$.spare", "$.package"])
    assert {path: row["status"] for path, row in rows.items()} == {
        "$.package.identity": "UNKNOWN", "$.alternate": "UNKNOWN",
        "$.visible": "KEEP", "$.spare": "PRUNE", "$.package": "UNKNOWN",
    }
    for path in ("$.package.identity", "$.alternate"):
        reason = rows[path]["reason"]
        assert "default.photo_id_decrypt" in reason and "第 7 行" in reason and "第 2 个实参" in reason
    for path in ("$.visible", "$.spare", "$.package"):
        assert "photo_id_decrypt" not in rows[path]["reason"]
    assert "PRIVATE_LITERAL" not in repr(rows)
    assert not any("opaque_input" in repr(row["evidence"]) for row in rows.values())


def test_unbound_key_does_not_become_a_specific_udf_argument_hint():
    sql = """SELECT decode_opaque(
        get_json_object(get_json_object(payload, '$.candidate'), runtime_key))
        FROM db.events"""
    rows = analyze(sql, ["$.candidate.child", "$.spare"])
    assert rows["$.candidate.child"]["status"] == "UNKNOWN"
    assert "decode_opaque" not in rows["$.candidate.child"]["reason"]
    assert rows["$.candidate.child"]["evidence"][0]["reason"] == "dynamic_json_key"
    assert rows["$.spare"]["status"] == "PRUNE"


def test_hive_implicit_array_member_evidence_is_not_replaced_by_udf_reason():
    sql = "SELECT decode_opaque(get_json_object(payload, '$.groups.id')) FROM db.events"
    rows = analyze(sql, ["$.groups.id", "$.groups[0].id", "$.groups[0].peer"], dialect="hive")
    assert rows["$.groups.id"]["status"] == "UNKNOWN"
    assert "decode_opaque" in rows["$.groups.id"]["reason"] and "第 1 个实参" in rows["$.groups.id"]["reason"]
    assert rows["$.groups[0].id"]["status"] == "UNKNOWN"
    assert "decode_opaque" not in rows["$.groups[0].id"]["reason"]
    assert rows["$.groups[0].id"]["evidence"][0]["path"] == "$.groups.id"
    assert rows["$.groups[0].peer"]["status"] == "PRUNE"
