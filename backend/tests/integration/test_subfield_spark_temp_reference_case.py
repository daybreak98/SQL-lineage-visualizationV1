"""Case-only Spark references may fall through to a physical table."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.mark.parametrize("reference,replace,source,expected", [
    # An unqualified name can refer to another database's relation.
    ("STAGE_V", True, "default.STAGE_V", ("UNKNOWN", "UNKNOWN")),
    ("stage_v", True, "default.STAGE_V", ("PRUNE", "PRUNE")),
    ("default.STAGE_V", True, "default.STAGE_V", ("KEEP", "PRUNE")),
    ("STAGE_V", True, "STAGE_V", ("UNKNOWN", "PRUNE")),
    ("STAGE_V", False, "STAGE_V", ("UNKNOWN", "PRUNE")),
])
def test_case_only_reference_can_resolve_a_physical_relation(reference, replace, source, expected):
    bare = source == "STAGE_V"
    # Bind the bare physical relation before there is any temp name to shadow it.
    saved = ("SET spark.sql.legacy.storeAnalyzedPlanForView=true;"
             "CREATE OR REPLACE TEMP VIEW pinned_v AS SELECT 'anchor' AS x FROM STAGE_V;") if bare else ""
    sql = saved + (
        "SET spark.sql.legacy.storeAnalyzedPlanForView=false;"
        "CREATE OR REPLACE TEMP VIEW stage_v AS SELECT '{\"physical\":\"TMP\"}' AS payload;"
        "CREATE OR REPLACE TEMP VIEW exposed_v AS "
        f"SELECT get_json_object(payload,'$.physical') AS x FROM {reference};"
    )
    if replace:
        sql += "CREATE OR REPLACE TEMP VIEW stage_v AS SELECT '{\"physical\":\"TMP2\"}' AS payload;"
    # The second branch establishes a physical source without reading payload.
    anchor = "SELECT x FROM pinned_v" if bare else "SELECT 'anchor' FROM default.STAGE_V"
    sql += "SELECT x FROM exposed_v UNION ALL " + anchor
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark",
            "source_schemas": {source: {
                "columns": ["payload"], "complete": True,
                "version": "fixture-v1", "evidence": "Spark catalog test",
            }},
            "pruning_targets": [{"source": source, "column": "payload",
                                 "paths": ["$.physical", "$.peer"]}],
        })
    assert response.status_code == 200, response.text
    rows = {row["path"]: row for row in response.json()["pruning"]["entries"]}
    assert tuple(rows[path]["status"] for path in ("$.physical", "$.peer")) == expected
