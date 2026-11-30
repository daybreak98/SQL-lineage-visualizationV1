import pytest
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
    assert all("gaps" not in row for row in result["entries"])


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
    pending, = (row for row in result["entries"] if row["status"] == "UNKNOWN")
    assert pending["gaps"] == ["DYNAMIC_PATH"]
    assert pending["evidence"][0]["reason"] == "dynamic_json_key"


def test_omitted_paths_use_verified_inventory_but_not_unversioned_path_list():
    sql = "SELECT get_json_object(e.payload,'$.id') AS id FROM events e"
    target = [{"source": "events", "column": "payload"}]
    paths = {"columns": ["payload"], "complete": True, "json_paths": {"payload": ["$.id", "$.debug"]}}
    partial = run(sql, target, source_schemas={"events": paths})
    assert verdicts(partial) == {("payload", "$.id"): "KEEP", ("payload", "$.debug"): "UNKNOWN"}
    assert partial["targets"][0]["inventory_complete"] is False
    result = run(sql, target, source_schemas={"events": {
        **paths, "version": "fixture-v1", "evidence": "verified fixture catalog"}})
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


def test_correlated_unqualified_read_keeps_path_local_until_inner_schema_is_known():
    sql = """SELECT e.i, get_json_object(e.payload, '$.kept') FROM demo.events e
        WHERE EXISTS (SELECT 1 FROM demo.dim d
                      WHERE d.i = get_json_object(payload, '$.id'))"""
    targets = [{"source": "demo.events", "column": "payload",
                "paths": ["$.id", "$.kept", "$.unused"]}]
    for dialect in ("hive", "spark"):
        unbound = run(sql, targets, dialect=dialect)
        assert verdicts(unbound) == {
            ("payload", "$.id"): "UNKNOWN", ("payload", "$.kept"): "KEEP",
            ("payload", "$.unused"): "PRUNE",
        }

        for inner_columns, outcome in [(["i"], "KEEP"), (["i", "payload"], "PRUNE")]:
            complete = {"demo.dim": {"columns": inner_columns, "complete": True,
                                      "version": "t1", "evidence": "fixture DDL"}}
            result = run(sql, targets, dialect=dialect, source_schemas=complete)
            assert verdicts(result)[("payload", "$.id")] == outcome

        qualified = run(sql.replace("get_json_object(payload", "get_json_object(e.payload"),
                        targets, dialect=dialect)
        assert verdicts(qualified)[("payload", "$.id")] == "KEEP"


def test_correlated_name_can_reach_an_outer_scope_through_an_uncertain_middle_scope():
    sql = """SELECT e.i FROM demo.events e WHERE EXISTS (
      SELECT 1 FROM demo.middle m WHERE EXISTS (
        SELECT 1 FROM demo.dim d WHERE d.i = get_json_object(payload, '$.id')
      )
    )"""
    result = run(sql, [{"source": "demo.events", "column": "payload",
                        "paths": ["$.id", "$.unused"]}])
    assert verdicts(result) == {("payload", "$.id"): "UNKNOWN", ("payload", "$.unused"): "PRUNE"}


def test_lateral_rhs_does_not_bind_tables_joined_later():
    sql = """SELECT sub.v FROM demo.events e
        CROSS JOIN LATERAL (SELECT get_json_object(payload, '$.id') AS v FROM demo.dim d) sub
        CROSS JOIN demo.future f"""
    # e.payload is a possible binding with no schema supplied. f is never
    # visible inside the preceding lateral subquery.
    schemas = {"demo.dim": {"columns": ["i"], "complete": True, "version": "t1", "evidence": "fixture DDL"}}
    result = run(sql, [{"source": "demo.future", "column": "payload", "paths": ["$.id"]}],
                 source_schemas=schemas)
    assert verdicts(result) == {("payload", "$.id"): "PRUNE"}


def test_preceding_projection_alias_cannot_exclude_an_outer_ref_without_session_binding():
    sql = """SELECT sub.x FROM demo.events e JOIN LATERAL
        (SELECT '{}' AS payload, get_json_object(payload,'$.id') AS x FROM demo.dim d) sub ON TRUE"""
    targets = [{"source": "demo.events", "column": "payload", "paths": ["$.id"]}]
    for complete in (False, True):
        result = run(sql, targets, source_schemas={"demo.dim": {
            "columns": ["i"], "complete": complete, "version": "t1", "evidence": "fixture DDL"}})
        # Spark's implicit lateral column aliases can be disabled in the session.
        assert verdicts(result) == {("payload", "$.id"): "UNKNOWN"}


def test_lateral_rhs_sees_sources_in_parenthesized_preceding_joins():
    sql = """SELECT sub.v FROM (demo.events e CROSS JOIN demo.side s)
        CROSS JOIN LATERAL (SELECT get_json_object(payload, '$.id') AS v) sub"""
    result = run(sql, [{"source": "demo.events", "column": "payload", "paths": ["$.id", "$.unused"]}],
                 source_schemas={"demo.side": {"columns": ["i"], "complete": True,
                                              "version": "t1", "evidence": "fixture DDL"}})
    assert verdicts(result) == {("payload", "$.id"): "UNKNOWN", ("payload", "$.unused"): "PRUNE"}


def test_grouped_lateral_rhs_does_not_see_tables_joined_after_its_group():
    sql = """SELECT x.v FROM (demo.events e CROSS JOIN LATERAL (
        SELECT get_json_object(payload, '$.id') AS v) x) CROSS JOIN demo.future f"""
    result = run(sql, [{"source": "demo.future", "column": "payload", "paths": ["$.id"]}])
    assert verdicts(result) == {("payload", "$.id"): "PRUNE"}


def test_lateral_rhs_resolves_a_preceding_derived_query_by_its_output_alias():
    sql = """SELECT x.v FROM (SELECT payload FROM demo.events) e
        CROSS JOIN LATERAL (SELECT get_json_object(payload, '$.id') AS v) x"""
    result = run(sql, [{"source": "demo.events", "column": "payload", "paths": ["$.id", "$.unused"]}])
    assert verdicts(result) == {("payload", "$.id"): "UNKNOWN", ("payload", "$.unused"): "PRUNE"}


def test_lateral_rhs_sees_sources_through_multiple_parenthesized_groups():
    sql = """SELECT x.v FROM ((demo.events e CROSS JOIN demo.side s) CROSS JOIN demo.side s2)
        CROSS JOIN LATERAL (SELECT get_json_object(payload, '$.id') AS v) x"""
    result = run(sql, [{"source": "demo.events", "column": "payload", "paths": ["$.id", "$.unused"]}],
                 source_schemas={"demo.side": {"columns": ["i"], "complete": True,
                                              "version": "t1", "evidence": "fixture DDL"}})
    assert verdicts(result) == {("payload", "$.id"): "UNKNOWN", ("payload", "$.unused"): "PRUNE"}



def test_spark_final_named_struct_json_preserves_each_real_input_dependency():
    result = run("""INSERT INTO demo.result
        SELECT TO_JSON(NAMED_STRUCT(
          'renamed', GET_JSON_OBJECT(e.payload, '$.used'),
          'route', CASE WHEN GET_JSON_OBJECT(
                       split(GET_JSON_OBJECT(e.payload, '$.hint'), ',')[0], '$.biz'
                   ) = 'search' THEN 'search' ELSE 'other' END,
          'opaque', external_udf(GET_JSON_OBJECT(e.payload, '$.opaque'))
        )) AS payload
        FROM demo.events e""", [{"source": "demo.events", "column": "payload",
            "paths": ["$.used", "$.hint", "$.opaque", "$.renamed", "$.unused"]}])
    assert verdicts(result) == {
        ("payload", "$.used"): "KEEP", ("payload", "$.hint"): "KEEP",
        ("payload", "$.opaque"): "UNKNOWN", ("payload", "$.renamed"): "PRUNE",
        ("payload", "$.unused"): "PRUNE",
    }


@pytest.mark.parametrize(("dialect", "sql"), [
    ("hive", "SELECT to_json(named_struct('k', get_json_object(e.payload, '$.x'))) FROM demo.events e"),
    ("spark", "SELECT to_json(struct(get_json_object(e.payload, '$.x') AS k)) FROM demo.events e"),
    ("spark", "SELECT to_json(named_struct('k', get_json_object(e.payload, '$.x'), 'K', 'hi')) FROM demo.events e"),
    ("spark", "SELECT to_json(named_struct('k', get_json_object(e.payload, '$.x'), 'dangling')) FROM demo.events e"),
    ("spark", "SELECT to_json(named_struct(e.key_name, get_json_object(e.payload, '$.x'))) FROM demo.events e"),
    ("spark", "SELECT to_json(named_struct('k', get_json_object(e.payload, '$.x')), map('ignoreNullFields', 'false')) FROM demo.events e"),
    ("spark", "SELECT from_json(e.payload, 'x STRING') FROM demo.events e"),
    ("spark", "SELECT get_json_object(to_json(named_struct('k', get_json_object(e.payload, '$.x'))), '$.k') FROM demo.events e"),
    ("spark", "SELECT left(to_json(named_struct('k', get_json_object(e.payload, '$.x'))), 0) FROM demo.events e"),
    ("spark", "SELECT external_udf(to_json(named_struct('k', get_json_object(e.payload, '$.x')))) FROM demo.events e"),
    ("spark", "WITH q AS (SELECT to_json(named_struct('k', get_json_object(e.payload, '$.x'))) AS j FROM demo.events e) SELECT get_json_object(j, '$.k') FROM q"),
    ("spark", "CREATE TEMPORARY FUNCTION to_json AS 'example.Writer'; SELECT to_json(named_struct('k', get_json_object(e.payload, '$.x'))) FROM demo.events e"),
    ("spark", "CREATE TEMPORARY FUNCTION named_struct AS 'example.Writer'; SELECT to_json(named_struct('k', get_json_object(e.payload, '$.x'))) FROM demo.events e"),
    ("spark", "CREATE /* gap */ TEMPORARY FUNCTION to_json AS 'example.Writer'; SELECT to_json(named_struct('k', get_json_object(e.payload, '$.x'))) FROM demo.events e"),
    ("spark", "SET spark.sql.ansi.doubleQuotedIdentifiers=true; SELECT to_json(named_struct(\"k\", get_json_object(e.payload, '$.x'))) FROM demo.events e"),
    ("spark", "SELECT to_json(named_struct('${key}', get_json_object(e.payload, '$.x'), 'k', 'constant')) FROM demo.events e"),
    ("spark", "CREATE TEMPORARY MACRO wrap(v STRING) to_json(named_struct('k', v)); SELECT wrap(get_json_object(e.payload, '$.x')) FROM demo.events e"),
    ("spark", "SET spark.sql.mapKeyDedupPolicy=LAST_WIN; SELECT to_json(named_struct('k', map('d',get_json_object(e.payload,'$.x'),'d','constant'))) FROM demo.events e"),
    ("spark", "SELECT to_json(named_struct('k', coalesce('constant',get_json_object(e.payload,'$.x')))) FROM demo.events e"),
])
def test_named_struct_json_does_not_promote_unproven_values(dialect, sql):
    result = run(sql, [{"source": "demo.events", "column": "payload", "paths": ["$.x"]}],
                 dialect=dialect)
    assert verdicts(result) == {("payload", "$.x"): "UNKNOWN"}


def test_unproven_named_struct_keeps_input_reads_in_key_and_leftover_argument():
    result = run("""SELECT
        to_json(named_struct(get_json_object(e.payload, '$.key'), 'constant')),
        to_json(named_struct('k', 'constant', get_json_object(e.payload, '$.last')))
        FROM demo.events e""", [{"source": "demo.events", "column": "payload",
            "paths": ["$.key", "$.last", "$.unused"]}])
    assert verdicts(result) == {
        ("payload", "$.key"): "UNKNOWN", ("payload", "$.last"): "UNKNOWN",
        ("payload", "$.unused"): "PRUNE",
    }
