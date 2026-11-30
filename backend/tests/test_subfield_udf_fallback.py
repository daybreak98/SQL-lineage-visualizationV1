from copy import deepcopy

from fastapi.testclient import TestClient

from app.main import app
from app.subfield_udf_fallback import recover_udf

REQUEST = {
    "dialect": "hive",
    "sql": "CREATE TEMPORARY FUNCTION extract_id AS 'example.Udf';\n"
           "SELECT extract_id(e.payload) AS id FROM demo.events e",
    "pruning_targets": [{"source": "demo.events", "column": "payload",
                         "paths": ["$.value.id", "$.other"]}],
}


def post_with(client):
    def post(request):
        r = client.post("/api/sql/subfield-lineage", json=request)
        r.raise_for_status()
        return r.json()
    return post


def decisions(result):
    return {row["path"]: row["status"] for row in result["pruning"]["entries"]}


def test_bound_sql_source_recovers_keep_without_manual_udf_paths(tmp_path):
    (tmp_path / "functions.sql").write_text(
        "CREATE TEMPORARY MACRO irrelevant(raw STRING) get_json_object(raw, '$.wrong');\n"
        "CREATE TEMPORARY MACRO extract_id(raw STRING) get_json_object(raw, '$.value.id');\n", encoding="utf8")
    catalog = [{"name": "extract_id", "registered_class": "example.Udf",
                "version": "same-run-release", "file": "functions.sql"}]
    with TestClient(app) as client:
        post = post_with(client)
        initial = post(REQUEST)
        before = deepcopy(REQUEST)
        assert decisions(initial)["$.value.id"] == "UNKNOWN"
        result = recover_udf(REQUEST, initial, catalog, tmp_path, post=post)
        assert result["status"] == "RECOVERED"
        assert result["recovered_keep"] == 1
        assert decisions(result["result"])["$.value.id"] == "KEEP"
        assert REQUEST == before
        missed = recover_udf(REQUEST, initial, [{**catalog[0], "registered_class": "other.Udf"}],
                             tmp_path, post=lambda _: (_ for _ in ()).throw(AssertionError("unexpected replay")))
        assert missed["status"] == "NO_SOURCE"


def test_model_finds_native_udf_argument_path_with_source_line(tmp_path):
    (tmp_path / "Udf.java").write_text(
        "class Udf {\n String evaluate(String raw) {\n"
        '  return read(raw).path("value").path("id").asText();\n }\n}\n', encoding="utf8")
    catalog = [{"name": "extract_id", "registered_class": "example.Udf",
                "version": "same-run-release", "file": "Udf.java"}]
    seen = []
    def model(payload):
        seen.append(payload)
        assert "CREATE TEMPORARY FUNCTION" not in str(payload)
        assert 'path("id")' in payload["implementation"]
        return {"reads": [{"argument": 1, "path": "$.value.id", "line": 3}]}
    with TestClient(app) as client:
        initial = post_with(client)(REQUEST)
    result = recover_udf(REQUEST, initial, catalog, tmp_path,
                         post=lambda _: (_ for _ in ()).throw(AssertionError("invented SQL")), model=model)
    assert result["status"] == "SOURCE_EVIDENCE"
    assert decisions(result["result"]) == decisions(initial)
    hint = result["hints"][0]
    assert (hint["source"], hint["column"], hint["path"], hint["line"]) == ("demo.events", "payload", "$.value.id", 3)
    assert len(seen) == 1
