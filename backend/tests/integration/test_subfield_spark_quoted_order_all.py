"""Spark may parse the same double-quoted ORDER BY term as text or a name."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.mark.parametrize(
    ("extra_output", "sort_status"),
    [("", "UNKNOWN"), (",label AS ALL", "PRUNE")],
)
def test_double_quoted_order_all_considers_expansion_only_without_real_name(extra_output, sort_status):
    sql = ("SELECT s.label FROM ("
           "SELECT get_json_object(payload,'$.sort_key') AS ranking,label"
           f"{extra_output} FROM db.events ORDER BY \"ALL\" LIMIT 1) s")
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql,
            "dialect": "spark",
            "source_schemas": {"db.events": {
                "columns": ["label", "payload"], "complete": True,
                "version": "fixture-v1", "evidence": "Spark synthetic schema",
            }},
            "pruning_targets": [{"source": "db.events", "column": "payload",
                                 "paths": ["$.sort_key", "$.peer"]}],
        })
    assert response.status_code == 200, response.text
    expected = {"$.sort_key": sort_status, "$.peer": "PRUNE"}
    assert {row["path"]: row["status"] for row in response.json()["pruning"]["entries"]} == expected
