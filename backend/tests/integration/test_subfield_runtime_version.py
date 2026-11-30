import sqlglot
from fastapi.testclient import TestClient

from app.main import app


def test_wrong_sqlglot_is_reported_instead_of_silent_lower_recall(monkeypatch):
    payload = {"dialect": "hive", "sql": "SELECT get_json_object(payload, '$.k') AS k FROM src"}
    endpoint = "/api/sql/subfield-lineage"
    with TestClient(app) as client:
        healthy = client.post(endpoint, json=payload)
        assert healthy.status_code == 200
        assert any(u.get("path") == "$.k" for u in healthy.json()["uses"])
        monkeypatch.setattr(sqlglot, "__version__", "30.30.0")
        wrong = client.post(endpoint, json=payload)
    assert wrong.status_code == 503
    assert wrong.json()["detail"] == {"code": "UNSUPPORTED_SQLGLOT_VERSION",
                                     "expected": "30.31.0", "actual": "30.30.0"}
