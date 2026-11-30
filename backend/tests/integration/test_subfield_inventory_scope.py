from fastapi.testclient import TestClient

from app.main import app


def test_pointed_keys_are_not_a_catalog_and_strict_mode_requires_one():
    base = {
        "sql": "SELECT get_json_object(e.payload, '$.id') AS id FROM db.events e",
        "dialect": "spark",
        "pruning_targets": [{"source": "db.events", "column": "payload", "paths": ["$.id", "$.spare"]}],
    }
    catalog = {"db.events": {"columns": ["payload"], "complete": True, "version": "snapshot-1",
                            "evidence": "fixture inventory", "json_paths": {"payload": ["$.id", "$.spare"]}}}
    endpoint = "/api/sql/subfield-lineage"

    def facts(client, request):
        response = client.post(endpoint, json=request)
        assert response.status_code == 200
        return response.json()["pruning"]

    def verdicts(output):
        return {row["path"]: row["status"] for row in output["entries"]}

    with TestClient(app) as client:
        specified = facts(client, base)
        assert specified["targets"][0]["inventory_complete"] is False
        assert specified["targets"][0]["decision_scope"] == "EXPLICIT_PATHS"
        assert verdicts(specified) == {"$.id": "KEEP", "$.spare": "PRUNE"}
        strict = facts(client, {**base, "require_complete_key_inventory": True})
        assert verdicts(strict) == {"$.id": "KEEP", "$.spare": "UNKNOWN"}
        assert "NO_KEY_INVENTORY" in strict["entries"][1]["gaps"]
        confirmed = facts(client, {**base, "require_complete_key_inventory": True, "source_schemas": catalog})
        assert confirmed["targets"][0]["inventory_complete"]
        assert verdicts(confirmed) == {"$.id": "KEEP", "$.spare": "PRUNE"}
        inferred = facts(client, {**base, "pruning_targets": [{"source": "db.events", "column": "payload"}]})
        assert inferred["targets"][0]["decision_scope"] == "OBSERVED_PATHS"
        assert not inferred["targets"][0]["inventory_complete"]
