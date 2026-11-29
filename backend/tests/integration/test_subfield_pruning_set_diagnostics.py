from fastapi.testclient import TestClient

from app.main import app


_SELECT = "SELECT get_json_object(e.payload,'$.used') FROM demo.events e"
_KEY = "spark.kwai.resolveMacro.enabled"
_GENERIC_INCOMPLETE = "\u6ca1\u6709\u5b8c\u6574\u8ffd\u6e05\u6700\u7ec8\u7ed3\u679c\u7684\u6765\u6e90\uff0c\u4e0d\u80fd\u786e\u8ba4\u53ef\u526a\u3002"


def _entries(sql, paths=("$.used", "$.spare")):
    with TestClient(app) as api:
        response = api.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark",
            "pruning_targets": [{"source": "demo.events", "column": "payload", "paths": paths}],
        })
    assert response.status_code == 200, response.text
    return {entry["path"]: entry for entry in response.json()["pruning"]["entries"]}


def test_unsupported_active_setting_explains_only_generic_unknown_without_values():
    unknown = _entries(f"-- prelude\nSET {_KEY}=private_setting_value;\n{_SELECT}")
    plain = _entries(f"-- prelude\n\n{_SELECT}")
    assert unknown["$.used"] == plain["$.used"]
    spare = unknown["$.spare"]
    assert spare["status"] == "UNKNOWN" and spare["evidence"] == []
    reason = spare["reason"]
    assert "\u7b2c 2 \u884c" in reason and _KEY in reason and "\u65e0\u6cd5\u6838\u5b9e" in reason
    assert "private_setting_value" not in reason and _SELECT not in reason


def test_lists_only_bounded_active_unknown_keys_not_comments_and_known_settings():
    keys = [f"spark.vendor.unknown{i}" for i in range(1, 5)]
    sql = "\n".join([
        "-- SET spark.vendor.commented=secret;",
        "/* SET spark.vendor.block_comment=secret; */",
        "SET spark.sql.shuffle.partitions=200;",
        *(f"SET {key}=secret_{i};" for i, key in enumerate(keys, 1)),
        _SELECT,
    ])
    spare = _entries(sql)["$.spare"]
    assert spare["status"] == "UNKNOWN" and not spare["evidence"]
    for i, key in enumerate(keys[:3], 4):
        assert f"\u7b2c {i} \u884c" in spare["reason"] and key in spare["reason"]
    assert all(text not in spare["reason"] for text in (
        keys[3], "spark.vendor.commented", "spark.vendor.block_comment",
        "spark.sql.shuffle.partitions", "secret",
    ))


def test_commented_or_supported_settings_do_not_change_the_decisions():
    sql = "\n".join([
        f"-- SET {_KEY}=hidden;",
        f"/* SET {_KEY}=hidden; */",
        "SET spark.sql.shuffle.partitions=200;",
        _SELECT,
    ])
    result = _entries(sql)
    assert result["$.spare"]["status"] == "PRUNE"
    assert _KEY not in result["$.spare"]["reason"]


def test_path_specific_unknown_and_invalid_candidates_take_precedence():
    paths = ("$.spare", "invalid_path")
    sql = "SELECT get_json_object(e.payload,e.lookup_key) FROM demo.events e"
    assert _entries(f"SET {_KEY}=true;\n" + sql, paths) == _entries("\n" + sql, paths)


def test_unrendered_conditional_setting_is_not_reported_as_active():
    sql = "{% if run %}\nSET " + _KEY + "=unpublished;\n{% endif %}\n" + _SELECT
    spare = _entries(sql)["$.spare"]
    assert spare["status"] == "UNKNOWN"
    assert spare["reason"] == _GENERIC_INCOMPLETE
