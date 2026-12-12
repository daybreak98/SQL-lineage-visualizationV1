"""Automatic candidates must survive the switch to pruning-only analysis."""

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.middleware.local_delivery import MAX_SQL_CHARS


@pytest.fixture(params=["hive", "spark"])
def analyze(request):
    with TestClient(app) as client:
        def check(sql, *, long=False, paths=None, **options):
            target = {"source": "db.events", "column": "payload"}
            if paths is not None:
                target["paths"] = paths
            sql = sql.ljust(MAX_SQL_CHARS + int(long))
            res = client.post("/api/sql/subfield-lineage", json={
                "sql": sql, "dialect": request.param, "pruning_targets": [target], **options,
            })
            assert res.status_code == 200, res.text
            result = res.json()
            assert ("uses" in result) is (not long)
            block = result["pruning"]
            rows = {r["path"]: r for r in block["entries"]}
            assert len(rows) == len(block["entries"]) == block["targets"][0]["candidate_count"]
            return rows
        yield check


def test_reflect_keeps_each_argument_candidate_across_length_threshold(analyze):
    sql = """SELECT reflect('my.Codec', 'decode',
        nvl(nvl(get_json_object(e.payload, '$.tagA'),
                get_json_object(e.payload, '$.tag_b')),
            get_json_object(e.payload, '$.tagC')), 'UTF-8')
        FROM db.events e"""
    rows = analyze(sql, long=True)
    assert rows == analyze(sql)
    assert set(rows) == {"$.tagA", "$.tag_b", "$.tagC"}
    for path, line in [("$.tagA", 2), ("$.tag_b", 3), ("$.tagC", 4)]:
        row = rows[path]
        assert row["status"] == "UNKNOWN" and row["gaps"] == ["WHOLE_UDF_UNRESOLVED"]
        assert "reflect" in row["reason"] and "第 3 个实参" in row["reason"]
        assert row["evidence"][0]["line"] == line


def test_nested_wrapper_keeps_bound_key_without_guessing_argument_position(analyze):
    sql = """SELECT wrapper(reflect('my.Codec','decode', lower(get_json_object(e.payload,'$.x')))),
        wrapper(get_json_object(d.payload,'$.other_table')),
        wrapper(get_json_object(e.extra,'$.other_column')),
        get_json_object(e.payload,'$.used')
        FROM db.events e JOIN db.dim d ON e.id=d.id"""
    rows = analyze(sql, long=True)
    assert {p: row["status"] for p, row in rows.items()} == {"$.x": "UNKNOWN", "$.used": "KEEP"}
    assert "实参" not in rows["$.x"]["reason"]


def test_reparse_identity_and_exact_scope_for_opaque_arguments(analyze):
    sql = """SELECT f(get_json_object(get_json_object(e.payload,'$.a'),'$.b')) FROM db.events e"""
    for long in (False, True):
        rows = analyze(sql, long=long)
        assert set(rows) == {"$.a", "$.a::json.b"}
        assert all(r["status"] == "UNKNOWN" for r in rows.values())
        assert rows["$.a::json.b"]["evidence"][0]["path"] == "$.a::json.b"
        assert list(analyze(sql, long=long, paths=["$.unrelated"])) == ["$.unrelated"]


def test_wildcard_reports_only_fixed_parent_and_keeps_selector_evidence(analyze):
    sql = "SELECT get_json_object(e.payload, '$.boxes[2].items[*].id') FROM db.events e"
    for long in (False, True):
        rows = analyze(sql, long=long)
        assert list(rows) == ["$.boxes[2].items"]
        assert rows["$.boxes[2].items"]["status"] == "KEEP"
        assert rows["$.boxes[2].items"]["evidence"][0]["path"] == "$.boxes[2].items[*].id"
    assert not analyze(sql.replace("$.boxes[2].items", "$"), long=True)
    assert not analyze(sql, paths=[])
    catalog = {"db.events": {"columns": ["payload"], "complete": True, "version": "v1",
                             "evidence": "fixture", "json_paths": {"payload": ["$.other"]}}}
    assert list(analyze(sql, long=True, source_schemas=catalog)) == ["$.other"]


def test_no_guesses_from_ambiguous_dynamic_or_unused_arguments(analyze):
    sql = """WITH dead AS (SELECT f(get_json_object(payload,'$.dead')) FROM db.events)
        SELECT f(get_json_object(payload,'$.ambiguous')), f(get_json_object(e.payload,e.k))
        FROM db.events e JOIN db.dim d ON e.id=d.id"""
    assert not analyze(sql, long=True)


@pytest.mark.parametrize("expression", [
    "vendor_udf(get_json_object(e.payload,'$.items[*].id'))",
    "get_json_object(get_json_object(e.payload,'$.items[*].id'),'$.nested')",
])
def test_opaque_wildcard_has_only_an_uncertain_array_candidate(analyze, expression):
    rows = analyze(f"SELECT {expression} FROM db.events e", long=True)
    assert list(rows) == ["$.items"]
    assert rows["$.items"]["status"] == "UNKNOWN"
    assert rows["$.items"]["evidence"][0]["path"] == "$.items[*].id"
    ambiguous = expression.replace("e.payload", "payload")
    assert not analyze(f"SELECT {ambiguous} FROM db.events e JOIN db.other o ON e.id=o.id", long=True)


def test_additions_never_displace_known_paths_or_duplicate_an_independent_read(analyze, monkeypatch):
    from app.services import subfield_pruning

    sql = """SELECT f(get_json_object(e.payload,'$.weak')), get_json_object(e.payload,'$.strong'),
        f(get_json_object(e.payload,'$.strong')), get_json_object(e.payload,'$.arr[*].id')
        FROM db.events e"""
    rows = analyze(sql, long=True)
    assert rows["$.strong"]["status"] == "KEEP"
    assert set(rows) == {"$.strong", "$.arr", "$.weak"}
    monkeypatch.setattr(subfield_pruning, "_MAX_AUTO_PRUNING_PATHS", 1)
    assert list(analyze(sql, long=True)) == ["$.strong"]
