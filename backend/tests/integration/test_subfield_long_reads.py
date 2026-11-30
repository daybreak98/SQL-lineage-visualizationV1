from fastapi.testclient import TestClient

from app.main import app
from app.middleware.local_delivery import MAX_SQL_CHARS


def test_opt_in_long_task_reads_without_changing_ordinary_default():
    small = "SELECT get_json_object(e.payload, '$.k') AS k FROM db.events e"
    sql = "-- " + "x" * MAX_SQL_CHARS + "\n" + small
    endpoint = "/api/sql/subfield-lineage"
    with TestClient(app) as client:
        default = client.post(endpoint, json={"sql": sql, "dialect": "hive"})
        assert default.status_code == 422
        r = client.post(endpoint, json={"sql": sql, "dialect": "hive", "allow_long_reads": True})
        assert r.status_code == 200, r.text[:250]
        data = r.json()
        u, = (u for u in data["uses"] if u["kind"] == "EXTRACT")
        assert (u["source"], u["column"], u["path"], u["position"]["line"]) == ("db.events", "payload", "$.k", 2)
        assert "pruning" not in data
        ordinary = client.post(endpoint, json={"sql": small, "dialect": "hive"})
        flagged = client.post(endpoint, json={"sql": small, "dialect": "hive", "allow_long_reads": True})
        assert ordinary.json() == flagged.json()
