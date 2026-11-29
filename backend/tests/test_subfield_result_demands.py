import pytest
from sqlglot import parse


def demand(sql, **kwargs):
    from app.services.subfield_result_demands import collect_result_demands

    return collect_result_demands(parse(sql, read="hive"), "db.events", "payload", **kwargs)


def keys(result, kind="reads"):
    return {tuple(value for _, value in row["path"]) for row in result[kind]}


@pytest.mark.parametrize(("sql", "reads", "gaps"), [
    ("WITH q AS (SELECT get_json_object(payload, '$.never') AS unused, get_json_object(payload, '$.yes') AS yes FROM db.events) SELECT yes FROM q", {("yes",)}, set()),
    ("SELECT get_json_object(get_json_object(payload, '$.a'), '$.b[0]') FROM db.events", {("a","b",0)}, set()),
    ("WITH q AS (SELECT payload FROM db.events) SELECT * FROM q", {()}, set()),
    ("SELECT 1 FROM db.events WHERE get_json_object(payload, '$.filter') = 'y'", {("filter",)}, set()),
    ("SELECT vendor_udf(get_json_object(payload, '$.obj')), get_json_object(payload, '$.yes') FROM db.events", {("yes",)}, {("obj",)}),
    ("SELECT get_json_object(get_json_object(payload, '$.likely'), k) FROM db.events", set(), {("likely",)}),
    ("WITH q AS (SELECT get_json_object(payload, '$.a') AS id FROM db.events UNION ALL SELECT get_json_object(payload, '$.wrong') AS x FROM other.events) SELECT id FROM q", {("a",)}, set()),
    ("CREATE VIEW db.output AS SELECT z FROM (SELECT *, get_json_object(payload, '$.z') AS z FROM db.events) t", {("z",)}, set()),
    ("WITH q AS (SELECT DISTINCT get_json_object(payload, '$.id') AS id, get_json_object(payload, '$.tie') AS tie FROM db.events) SELECT id FROM q", {("id",),("tie",)}, set()),
    ("SELECT z FROM (SELECT payload AS z, ROW_NUMBER() OVER (ORDER BY get_json_object(payload, '$.rank')) AS rn FROM db.events) t WHERE rn = 1", {(),("rank",)}, set()),
])
def test_final_path_demands(sql, reads, gaps):
    result = demand(sql)
    assert keys(result) == reads
    assert keys(result, "gaps") == gaps



def test_native_tuple_final_demands_use_runtime_binding_and_slot_evidence():
    from app.services.subfield_result_demands import collect_result_demands
    from app.services.subfield_result_parser import parse_result_statements

    sql = "SELECT k FROM db.events LATERAL VIEW json_tuple(payload, 'k', 'unused') jt AS k, unused"
    nodes, complete = parse_result_statements(sql, "hive")
    assert complete
    result = collect_result_demands(nodes, "db.events", "payload")
    assert keys(result) == {("k",)}
    assert keys(result, "gaps") == set()


def test_prelude_query_is_not_a_result_sink():
    result = demand("SELECT payload FROM db.events; SELECT get_json_object(payload, '$.id') FROM db.events")
    assert keys(result) == {("id",)}


def test_matching_basename_across_databases_is_not_a_definite_source():
    from app.services.subfield_result_demands import collect_result_demands

    result = collect_result_demands(parse("SELECT get_json_object(l.payload, '$.id') FROM db.events l JOIN other.events r ON 1=1"), "events", "payload")
    assert not result["complete"]
    assert keys(result) == set()
    assert () in keys(result, "gaps")


def test_complete_schema_resolves_unqualified_column_in_join():
    result = demand("SELECT get_json_object(payload, '$.id') FROM db.events l JOIN other.events r ON 1=1",
                    source_schemas={"other.events": {"columns": ["id"], "complete": True, "version": "v1", "evidence": "catalog"}})
    assert keys(result) == {("id",)}
    assert keys(result, "gaps") == set()


def test_partial_schema_cannot_rule_out_a_possible_column():
    result = demand("SELECT get_json_object(payload, '$.id') FROM db.events l JOIN other.events r ON 1=1",
                    source_schemas={"other.events": {"columns": ["id"], "complete": False}})
    assert keys(result) == set()
    assert keys(result, "gaps") == {("id",)}


def test_star_except_carrier_does_not_claim_whole_value_is_kept():
    from app.services.subfield_result_demands import collect_result_demands

    result = collect_result_demands(parse("SELECT * EXCEPT(payload) FROM db.events", read="spark"), "db.events", "payload")
    assert keys(result) == set()
    assert keys(result, "gaps") == set()


def test_unreferenced_named_window_does_not_observe_json_path():
    result = demand("SELECT 1 FROM db.events WINDOW w AS (PARTITION BY get_json_object(payload, '$.unused'))")
    assert keys(result) == set()


def test_table_generator_is_not_invisible_to_row_dependency_walk():
    result = demand("SELECT 1 FROM db.events JOIN UNNEST(split(payload, ',')) t(z) ON 1=1")
    assert () in keys(result, "gaps")


def test_group_by_reads_source_column_before_same_named_projection_alias():
    result = demand("SELECT 1 AS payload, COUNT(*) FROM db.events GROUP BY payload")
    assert keys(result) == {()}


def test_having_alias_collision_is_not_evidence_that_source_is_unused():
    result = demand("SELECT 1 AS payload, COUNT(*) FROM db.events GROUP BY payload HAVING payload = 'x'")
    assert () in (keys(result) | keys(result, "gaps"))
    assert any(row["reason"] == "having_control" for row in result["reads"] + result["gaps"])


def test_preceding_projection_alias_demand_keeps_or_localizes_the_path():
    sql = "SELECT b FROM (SELECT get_json_object(payload, '$.a') AS a, upper(a) AS b FROM db.events) t"
    result = demand(sql)
    assert keys(result, "gaps") == {("a",)}
    result = demand(sql, source_schemas={"db.events": {
        "columns": ["payload"], "complete": True, "version": "v1", "evidence": "catalog",
    }})
    assert keys(result) == {("a",)}


def test_group_by_all_demands_nonaggregate_projections():
    result = demand("SELECT n FROM (SELECT get_json_object(payload, '$.a') AS grp, count(*) AS n FROM db.events GROUP BY ALL) t")
    assert keys(result) == {("a",)}

def test_duplicate_relation_alias_does_not_hide_other_result_branches():
    result = demand("""
        INSERT INTO db.first SELECT get_json_object(payload, '$.id') FROM db.events;
        INSERT INTO db.second SELECT get_json_object(a.payload, '$.ambiguous')
        FROM db.events a JOIN db.other a ON 1 = 1
    """)
    assert ("id",) in keys(result)
    assert () in keys(result, "gaps")
    assert any(row["reason"] == "ambiguous_relation_scope" for row in result["gaps"])


def test_duplicate_relation_alias_in_dead_cte_does_not_taint_final_output():
    result = demand("""
        WITH dead AS (
            SELECT a.payload FROM db.events a JOIN db.other a ON 1 = 1
        ) SELECT get_json_object(payload, '$.id') FROM db.events
    """)
    assert keys(result) == {("id",)}
    assert not result["gaps"]

@pytest.mark.parametrize("expression", [
    "opaque(EXISTS(SELECT 1 FROM db.events WHERE get_json_object(payload, '$.id') = 'x'))",
    "opaque((SELECT 1 FROM db.events WHERE get_json_object(payload, '$.id') = 'x'))",
])
def test_opaque_function_does_not_promote_subquery_row_controls(expression):
    result = demand("SELECT " + expression)
    assert not keys(result)
    assert keys(result, "gaps") == {("id",)}


def test_split_index_and_typed_cast_preserve_known_dependencies():
    result = demand("""
        SELECT split(get_json_object(payload, '$.segments'), ',')[4],
               CAST(get_json_object(payload, '$.numeric') AS BIGINT),
               default.bigint(get_json_object(payload, '$.unverified'))
        FROM db.events
    """)
    assert keys(result) == {("segments",), ("numeric",)}
    assert keys(result, "gaps") == {("unverified",)}


def test_split_element_reparsed_as_json_retains_original_string_path():
    result = demand("""SELECT get_json_object(
        split(get_json_object(payload, '$.token_string'), '|')[4], '$.mix'
    ) FROM db.events""")
    assert keys(result) == {("token_string",)}
    assert keys(result, "gaps") == set()


def test_insert_with_keeps_output_and_control_dependencies_across_union_and_join():
    result = demand("""WITH a AS (
        SELECT get_json_object(payload, '$.value') AS v,
               get_json_object(payload, '$.join_key') AS k
          FROM db.events WHERE get_json_object(payload, '$.filter_key') = 'y'
      ), u AS (
        SELECT v, k FROM a UNION ALL SELECT v, k FROM db.other
      ), counts AS (
        SELECT v, k, count(*) AS cnt FROM u GROUP BY v, k
      )
      INSERT OVERWRITE TABLE db.sink
      SELECT counts.v, counts.cnt FROM counts LEFT JOIN db.lookup l ON counts.k = l.k""")
    assert result["complete"]
    assert keys(result) == {("value",), ("join_key",), ("filter_key",)}
    assert keys(result, "gaps") == set()


def test_insert_outer_and_inner_ctes_have_separate_lexical_scopes():
    result = demand("""WITH outer_input AS (
        SELECT get_json_object(payload,'$.value') AS v FROM db.events
      )
      INSERT INTO db.sink WITH inner_input AS (SELECT v FROM outer_input)
      SELECT v FROM inner_input""")
    assert result["complete"]
    assert keys(result) == {("value",)}
    assert keys(result, "gaps") == set()


def test_shared_hive_lateral_alias_keeps_value_and_filter_evidence_local():
    sql = """SELECT tag, get_json_object(item,'$.id'), vendor_udf(id)
        FROM (
          SELECT get_json_object(payload,'$.tag') AS tag,
                 get_json_object(payload,'$.arr') AS arr,
                 get_json_object(payload,'$.identity') AS id
          FROM db.events WHERE get_json_object(payload,'$.type') = 'PHOTO'
            AND get_json_object(payload,'$.arr') <> '[]'
        ) d LATERAL VIEW EXPLODE(json_split(arr)) d AS item"""
    result = demand(sql)
    assert result["complete"]
    assert keys(result) == {("tag",), ("arr",), ("type",)}
    assert {("arr",), ("identity",)} <= keys(result, "gaps")
    assert keys(result, "gaps") - keys(result) == {("identity",)}
    from app.services.subfield_result_demands import collect_result_demands

    unused = collect_result_demands(parse(sql, read="hive"), "db.events", "unrelated")
    assert unused["complete"] and not unused["reads"] and not unused["gaps"]


def test_struct_field_after_aggregate_is_not_an_unrelated_source():
    result = demand("""WITH src AS (
        SELECT generic_clean(get_json_object(payload,'$.a')) AS a FROM db.events
      )
      INSERT OVERWRITE TABLE db.sink
      SELECT s.a FROM (SELECT min(named_struct('a',a)) AS s FROM src) t""")
    assert result["complete"]
    assert keys(result) == set()
    assert keys(result, "gaps") == {("a",)}


def test_unbound_qualifier_cannot_prove_carrier_is_unused():
    result = demand("SELECT get_json_object(missing.payload, '$.x') FROM db.events e")
    assert result["complete"]
    assert keys(result) == set()
    assert keys(result, "gaps") == {()}
    assert result["gaps"][0]["reason"] == "unresolved_result_column"


def test_bound_other_relation_does_not_taint_target():
    result = demand("""SELECT get_json_object(other.payload, '$.x')
        FROM db.events e JOIN db.other other ON e.id = other.id""")
    assert result["complete"]
    assert keys(result) == keys(result, "gaps") == set()


def test_nested_struct_reference_with_an_explicit_relation_taints_only_its_carrier():
    result = demand("SELECT e.payload.a.b FROM db.events e")
    assert result["complete"]
    assert keys(result) == set()
    assert keys(result, "gaps") == {()}
    assert result["gaps"][0]["reason"] == "qualified_struct_field"
