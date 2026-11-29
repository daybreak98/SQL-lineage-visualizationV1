"""The string emitted by a native JSON_TUPLE can be parsed as JSON again."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


_QUERY = ("SELECT get_json_object(g.city_json, '$.province')\n"
          "FROM db.events e\n"
          "LATERAL VIEW json_tuple(e.payload, 'city') g AS city_json")


def entries(sql, dialect, paths=None):
    target = {"source": "db.events", "column": "payload"}
    if paths is not None:
        target["paths"] = paths
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": dialect, "pruning_targets": [target],
        })
    assert response.status_code == 200, response.text
    return {row["path"]: row for row in response.json()["pruning"]["entries"]}


@pytest.mark.parametrize("dialect", ["hive", "spark"])
def test_native_json_tuple_then_getter_has_a_proven_reparse_path(dialect):
    observed = "$.city::json.province"
    rows = entries(_QUERY, dialect, ["$.city", observed, "$.city.province", "$.city::json.spare"])
    assert {path: row["status"] for path, row in rows.items()} == {
        "$.city": "KEEP", observed: "KEEP", "$.city.province": "KEEP", "$.city::json.spare": "PRUNE",
    }
    assert (rows[observed]["evidence"][0]["path"], rows[observed]["evidence"][0]["line"]) == (observed, 1)
    assert entries(_QUERY, dialect)[observed]["status"] == "KEEP"


@pytest.mark.parametrize("name", ["json_tuple", "get_json_object"])
def test_named_session_routine_does_not_prove_a_native_reparse(name):
    sql = f"CREATE TEMPORARY FUNCTION {name} AS 'example.Opaque';\n" + _QUERY
    observed = "$.city::json.province"
    assert entries(sql, "hive", [observed])[observed]["status"] == "UNKNOWN"


def test_union_with_an_unproven_common_type_cannot_prove_a_text_reparse():
    sql = ("WITH v AS (SELECT g.city_json AS c FROM db.events e "
           "LATERAL VIEW json_tuple(e.payload, 'city') g AS city_json "
           "UNION ALL SELECT CAST(9 AS INT) AS c) "
           "SELECT get_json_object(v.c, '$.province') FROM v")
    observed = "$.city::json.province"
    assert entries(sql, "spark", [observed])[observed]["status"] == "UNKNOWN"
