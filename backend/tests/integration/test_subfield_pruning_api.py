from fastapi.testclient import TestClient

from app.main import app


def run(sql, targets, *, dialect="spark", **params):
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "dialect": dialect, "sql": sql, "pruning_targets": targets, **params,
        })
    assert response.status_code == 200, response.text
    return response.json()["pruning"]


def verdicts(block):
    assert all(row["reason"] for row in block["entries"])
    return {(r["column"], r["path"]): r["status"] for r in block["entries"]}


def test_protect_final_values_and_filters_but_not_an_unused_cte_projection():
    result = run("""WITH c AS (
      SELECT get_json_object(e.payload, '$.item.id') AS id,
             get_json_object(e.payload, '$.unused') AS scratch
      FROM demo.events e WHERE get_json_object(e.payload, '$.country') = 'CN'
    ) SELECT id FROM c""", [{"source": "demo.events", "column": "payload",
        "paths": ["$.item.id", "$.country", "$.unused", "$.item.color"]}])
    assert verdicts(result) == {
        ("payload", "$.item.id"): "KEEP", ("payload", "$.country"): "KEEP",
        ("payload", "$.unused"): "PRUNE", ("payload", "$.item.color"): "PRUNE",
    }


def test_dynamic_path_does_not_hide_a_known_read_or_block_another_column():
    result = run("""SELECT get_json_object(e.payload, '$.id') AS id,
      get_json_object(e.payload, concat('$.', e.lookup_key)) AS dynamic,
      get_json_object(e.details, '$.shown') AS shown FROM demo.events e""", [
        {"source": "demo.events", "column": "payload", "paths": ["$.id", "$.maybe"]},
        {"source": "demo.events", "column": "details", "paths": ["$.shown", "$.unused"]},
    ])
    assert verdicts(result) == {
        ("payload", "$.id"): "KEEP", ("payload", "$.maybe"): "UNKNOWN",
        ("details", "$.shown"): "KEEP", ("details", "$.unused"): "PRUNE",
    }


def test_omitted_paths_use_the_supplied_json_inventory():
    result = run("SELECT get_json_object(e.payload,'$.id') AS id FROM events e",
        [{"source": "events", "column": "payload"}], source_schemas={
            "events": {"columns": ["payload"], "complete": True,
                       "json_paths": {"payload": ["$.id", "$.debug"]}},
        })
    assert verdicts(result) == {("payload", "$.id"): "KEEP", ("payload", "$.debug"): "PRUNE"}
    assert result["targets"][0]["inventory_complete"] is True


def test_without_a_json_inventory_expose_all_known_paths_not_an_all_keys_claim():
    result = run("SELECT get_json_object(e.payload,'$.id') AS id FROM events e",
                 [{"source": "events", "column": "payload"}])
    assert verdicts(result) == {("payload", "$.id"): "KEEP"}
    assert result["targets"][0]["inventory_complete"] is False


def test_bad_path_is_local_and_whole_json_keeps_known_keys():
    result = run("CREATE VIEW v AS SELECT e.payload FROM events e",
                 [{"source": "events", "column": "payload",
                   "paths": ['$.nested.id', '$.q', 'not a path']}], dialect="hive")
    assert verdicts(result) == {("payload", "$.nested.id"): "KEEP", ("payload", "$.q"): "KEEP",
                                ("payload", "not a path"): "UNKNOWN"}


def test_separately_supplied_udf_sql_binds_registered_function_at_the_call_site():
    targets = [{"source": "demo.events", "column": "payload",
                "paths": ["$.value.id", "$.other"]}]
    sql = ("CREATE TEMPORARY FUNCTION extract_id AS 'example.Udf';\n"
           "SELECT extract_id(e.payload) AS id FROM demo.events e")
    without_body = run(sql, targets, dialect="hive")
    assert set(verdicts(without_body).values()) == {"UNKNOWN"}
    result = run(sql, targets, dialect="hive", udf_sql=(
        "CREATE TEMPORARY MACRO extract_id(raw STRING) get_json_object(raw, '$.value.id');"
    ))
    assert verdicts(result) == {("payload", "$.value.id"): "KEEP", ("payload", "$.other"): "PRUNE"}


def test_long_pruning_request_bypasses_legacy_lineage_and_preserves_candidate_results():
    sql = "-- " + "x" * 157_000 + "\nSELECT get_json_object(e.payload, '$.nested.id') FROM events e"
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql,
            "pruning_targets": [{"source": "events", "column": "payload",
                                 "paths": ["$.nested.id", "$.unused"]}],
        })
    assert response.status_code == 200
    assert set(response.json()) == {"pruning"}
    assert verdicts(response.json()["pruning"]) == {
        ("payload", "$.nested.id"): "KEEP", ("payload", "$.unused"): "PRUNE",
    }


def test_long_non_pruning_request_retains_legacy_limit():
    sql = "-- " + "x" * (64 * 1024) + "\nSELECT 1"
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={"sql": sql})
    assert response.status_code == 422
    assert len(response.content) < 4096


def test_pruning_request_has_its_own_finite_sql_limit():
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": "x" * (512 * 1024 + 1),
            "pruning_targets": [{"source": "events", "column": "payload", "paths": ["$.id"]}],
        })
    assert response.status_code == 422
    assert len(response.content) < 4096


def test_oversized_sql_cannot_silently_drop_requested_legacy_review():
    from app.middleware.local_delivery import MAX_SQL_CHARS

    sql = "-- " + "x" * MAX_SQL_CHARS + "\nSELECT payload FROM events"
    target = {"source": "events", "column": "payload", "paths": ["$.id"]}
    with TestClient(app) as client:
        for extra in ({"pruning_targets": []},
                      {"pruning_targets": [target], "protected_outputs": []}):
            response = client.post("/api/sql/subfield-lineage", json={"sql": sql, **extra})
            assert response.status_code == 422
            assert len(response.content) < 4096
