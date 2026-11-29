import pytest
from sqlglot import exp

from app.services.subfield_result_parser import parse_result_statements


def test_ingests_view_and_union_with_quoted_multipart_tables():
    nodes, complete = parse_result_statements(
        "CREATE VIEW `analytics.result` AS "
        "SELECT payload FROM `warehouse.events` UNION ALL "
        "SELECT payload FROM `warehouse`.`historical`;", "hive"
    )
    assert complete
    assert isinstance(nodes[0], exp.Create)
    assert isinstance(nodes[0].expression, exp.Union)
    assert [(t.db, t.name) for t in nodes[0].find_all(exp.Table)] == [
        ("analytics", "result"), ("warehouse", "events"), ("warehouse", "historical")
    ]


def test_ingests_etl_setup_and_identifier_datetime_templates():
    nodes, complete = parse_result_statements(
        """SET spark.executor.memory=12g;
ADD JAR viewfs://example/udf.jar;
CREATE TEMPORARY FUNCTION custom AS 'opaque.Udf';
CREATE TABLE IF NOT EXISTS db.destination (x STRING);
INSERT OVERWRITE TABLE ${db['analytics']}.result PARTITION (ds='{{ ds_nodash }}')
SELECT custom(payload) FROM ${ db[ 'warehouse' ] }.events WHERE ds='${date}';
""", "spark"
    )
    assert complete
    assert len(nodes) == 1
    assert isinstance(nodes[0], exp.Insert)
    assert [(t.db, t.name) for t in nodes[0].find_all(exp.Table)] == [
        ("analytics", "result"), ("warehouse", "events")
    ]
    assert nodes[0].find(exp.Column).this.meta["line"] == 6


def test_inlines_scalar_macro_and_resolves_path_arguments():
    nodes, complete = parse_result_statements(
        """CREATE TEMPORARY MACRO read_nested(action STRING, payload STRING, key STRING)
CASE action WHEN 'nested' THEN get_json_object(get_json_object(payload, '$.holder'), key)
ELSE get_json_object(payload, key) END;
SELECT read_nested(typ, doc, '$.id') AS nested_id FROM db.src;
""", "spark"
    )
    assert complete
    fields = nodes[0].find_all(exp.JSONExtractScalar)
    assert sorted(x.expression.sql(dialect="spark") for x in fields) == [
        "'$.holder'", "'$.id'", "'$.id'"
    ]
    assert {c.name for c in nodes[0].find_all(exp.Column)} == {"typ", "doc"}


@pytest.mark.parametrize("unsupported", [
    "UPDATE db.t SET x=other;",
    "EXECUTE IMMEDIATE 'SELECT payload FROM db.src';",
    "SELECT a FROM ${dynamic_relation};",
    "SELECT * FROM db.t; {% if run_extra %} SELECT a FROM db.q; {% endif %}",
])
def test_unanalyzable_statements_cannot_certify_negative(unsupported):
    nodes, complete = parse_result_statements(unsupported + "\nSELECT 1 AS x;", "hive")
    assert not complete
    assert nodes[-1].selects[0].alias == "x"


def test_template_json_path_is_not_static_negative_evidence():
    nodes, complete = parse_result_statements(
        "SELECT get_json_object(payload, '$.${field}') FROM db.src;", "hive"
    )
    assert len(nodes) == 1
    assert not complete


def test_multiline_template_preserves_input_line_and_column_positions():
    query = "SELECT a FROM ${\n db['database']\n}.events WHERE b = 1"
    nodes, complete = parse_result_statements(query, "spark")
    assert complete
    b = next(column for column in nodes[0].find_all(exp.Column) if column.name == "b")
    assert (b.this.meta["line"], b.this.meta["col"]) == (3, 16)


def test_recursive_macro_leaves_opaque_call_and_cannot_certify_negative():
    nodes, complete = parse_result_statements(
        "CREATE TEMPORARY MACRO recurse_read(p STRING) recurse_read(p); "
        "SELECT recurse_read(payload) FROM db.src;", "hive"
    )
    assert len(nodes) == 1
    assert not complete
    assert nodes[0].find(exp.Anonymous).name.lower() == "recurse_read"


def test_external_macro_definitions_do_not_shift_call_site_positions():
    nodes, complete = parse_result_statements(
        "\nSELECT extract_key(payload, '$.key') FROM db.src;", "spark",
        udf_sql="CREATE TEMPORARY MACRO extract_key(value STRING, path STRING) "
                "get_json_object(value, path);",
    )
    assert complete
    read = nodes[0].find(exp.JSONExtractScalar)
    assert read.expression.sql(dialect="spark") == "'$.key'"
    assert read.this.this.meta["line"] == 2


def test_external_udf_only_accepts_scalar_macro_definitions():
    nodes, complete = parse_result_statements(
        "SELECT payload FROM db.src;", "spark", udf_sql="DELETE FROM db.src;"
    )
    assert len(nodes) == 1
    assert not complete


@pytest.mark.parametrize("dialect", ["hive", "spark"])
def test_partitioned_view_export_keeps_column_names_and_query_coordinates(dialect):
    sql = """CREATE OR REPLACE VIEW db.v (
  key_name COMMENT 'PARTITIONED ON (literal)', p_date COMMENT 'partition'
)
PARTITIONED ON (p_date)
AS SELECT get_json_object(e.payload, '$.needed') AS internal_name,
          e.p_date FROM db.events e;"""
    nodes, complete = parse_result_statements(sql, dialect)
    assert complete and len(nodes) == 1
    view = nodes[0]
    assert isinstance(view, exp.Create) and view.kind == "VIEW"
    assert [column.name for column in view.this.expressions] == ["key_name", "p_date"]
    assert view.find(exp.PartitionedByProperty).this.expressions[0].name == "p_date"
    read = view.expression.find(exp.JSONExtractScalar)
    assert read.this.this.meta["line"] == 5
    assert read.this.this.meta["start"] == sql.index("payload")


def test_invalid_partitioned_view_does_not_certify_a_negative():
    nodes, complete = parse_result_statements(
        "CREATE VIEW db.v PARTITIONED ON (get_json_object(p,'$.unknown')) "
        "AS SELECT p FROM db.src;", "hive"
    )
    assert not complete
    assert nodes == []


def test_numeric_cast_shorthand_is_typed_only_without_a_shadowing_binding():
    sql = ("SELECT bigint(get_json_object(e.payload, '$.score')), "
           "vendor.bigint(get_json_object(e.payload, '$.other')) FROM db.events e;")
    nodes, complete = parse_result_statements(sql, "hive")
    assert complete
    assert isinstance(nodes[0].selects[0], exp.Cast)
    assert isinstance(nodes[0].selects[1], exp.Dot)
    shadowed, complete = parse_result_statements(
        "CREATE TEMPORARY FUNCTION bigint AS 'custom.Code'; " + sql, "hive")
    assert complete
    assert isinstance(shadowed[0].selects[0], exp.Anonymous)


def test_complete_export_keeps_task_boundaries_without_semicolons():
    sql = """-- 平台归档
-- ########## 任务 1/2 | dagId: 101 ##########
CREATE TEMPORARY MACRO lookup(raw STRING) get_json_object(raw, '$.first');
SELECT lookup(e.payload) FROM db.events e
-- ########## 任务 2/2 | dagId: 102 ##########
SELECT lookup(e.payload) FROM db.events e"""
    nodes, complete = parse_result_statements(sql, "hive")
    assert complete and len(nodes) == 2
    assert isinstance(nodes[0].selects[0], exp.JSONExtractScalar)
    assert isinstance(nodes[1].selects[0], exp.Anonymous)
    assert nodes[1].find(exp.Column).this.meta["line"] == 6


def test_markers_inside_a_sql_string_do_not_split_tasks():
    sql = """SELECT '-- ########## 任务 1/2 | dagId: 101 ##########
-- ########## 任务 2/2 | dagId: 102 ##########' AS value"""
    nodes, complete = parse_result_statements(sql, "hive")
    assert complete and len(nodes) == 1
