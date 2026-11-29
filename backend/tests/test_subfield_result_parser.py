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


def test_only_allowlisted_runtime_settings_are_ignorable():
    query = "SELECT get_json_object(e.payload, '$.used') FROM db.events e"
    settings = (
        "SET mapred.job.priority=VERY_HIGH;"
        "SET beacon.hook.schema.consistency.reject.enable=false;"
        "SET spark.executor.memory=8g;"
        "SET hive.specify.execution.engine.enforce.name=spark;"
    )
    nodes, complete = parse_result_statements(settings + query, "spark")
    assert len(nodes) == 1 and complete

    for setting in (
        "SET spark.sql.caseSensitive=true;",
        "SET hive.variable.substitute=false;",
        "SET spark.sql.defaultCatalog=other_catalog;",
        "SET hive.specify.execution.engine.enforce.name=hive;",
        "SET beacon.hook.schema.consistency.reject.enable=true;",
        "USE other_db;",
    ):
        nodes, complete = parse_result_statements(setting + query, "spark")
        assert len(nodes) == 1 and not complete, setting


def test_static_drop_of_partition_before_same_target_write_is_maintenance_only():
    prelude = "ALTER TABLE db.sink DROP IF EXISTS PARTITION(p_date='{{ds}}');"
    insert = "INSERT INTO TABLE db.sink PARTITION (p_date='{{ds}}') SELECT id FROM db.events"
    nodes, complete = parse_result_statements(prelude + insert, "hive")
    assert complete and len(nodes) == 1

    for sql in (
        prelude + insert.replace("db.events", "db.sink"),
        prelude + insert.replace("INSERT INTO TABLE db.sink", "INSERT INTO TABLE other.sink"),
        prelude + insert.replace("p_date='{{ds}}'", "p_date='other'"),
        prelude + insert + "; SELECT id FROM db.sink",
        "ALTER TABLE db.sink RENAME TO other.sink;" + insert,
        prelude.replace("'{{ds}}'", "concat(a, b)") + insert,
    ):
        _, complete = parse_result_statements(sql, "hive")
        assert not complete, sql


def test_local_freemarker_constant_is_closed_but_catalog_lookup_recovers_only_positive_evidence():
    sql = r"""-- export
<#assign
    out_name = '${ db[ \'analytics\' ] }.result'  <#-- output table -->
>
SET spark.executor.cores=3;
INSERT OVERWRITE TABLE ${ out_name } PARTITION (p_date='{{ds}}', product)
SELECT get_json_object(e.payload, '$.used'), e.product FROM db.events e;
"""
    nodes, complete = parse_result_statements(sql, "spark")
    assert not complete and len(nodes) == 1
    assert nodes[0].meta["pruning_unbound_sink"] is True
    assert nodes[0].expression.find(exp.Column).this.meta["line"] == 7
    assert [table.name for table in nodes[0].expression.find_all(exp.Table)] == ["events"]

    literal = sql.replace(r"${ db[ \'analytics\' ] }.result", "analytics.result")
    nodes, complete = parse_result_statements(literal, "spark")
    assert complete and len(nodes) == 1
    assert not nodes[0].meta.get("pruning_unbound_sink")

    for unsafe in (
        sql.replace("FROM db.events e", "FROM ${ out_name } e"),
        literal.replace("FROM db.events e", "FROM "+chr(96)+"${out_name?keep_before_last('.')}"
                        +chr(96)+".events e"),
        sql + "SELECT * FROM db.other",
        sql.replace("}.result'", "}.result' + env"),
        sql.replace("TABLE ${ out_name }", "TABLE ${ missing_value }"),
    ):
        _, complete = parse_result_statements(unsafe, "spark")
        assert not complete


@pytest.mark.parametrize("dialect", ["hive", "spark"])
def test_inlines_macro_with_nested_collection_formals(dialect):
    nodes, complete = parse_result_statements(
        "CREATE TEMPORARY MACRO extract_item(items ARRAY<MAP<STRING, STRING>>, "
        "attrs MAP<STRING, ARRAY<INT>>, path STRING) "
        "get_json_object(items[0]['body'], path); "
        "SELECT extract_item(payload, ignored, '$.key') FROM db.src;", dialect
    )
    assert complete and len(nodes) == 1
    read = nodes[0].find(exp.JSONExtractScalar)
    assert read.expression.sql(dialect=dialect) == "'$.key'"
    assert {column.name for column in nodes[0].find_all(exp.Column)} == {"payload"}


@pytest.mark.parametrize("formals", [
    "p MAP<STRING, UNKNOWN_TYPE>",
    "p MAP<STRING>",
    "p ARRAY",
    "p MAP<STRING, STRING> NOT NULL",
    "t.p MAP<STRING, STRING>",
    "p ARRAY<MAP<STRING, STRING>>, P INT",
    "p MAP<STRING, STRING>,",
])
def test_unsupported_typed_macro_formals_cannot_certify_negative(formals):
    nodes, complete = parse_result_statements(
        f"CREATE TEMPORARY MACRO read_doc({formals}) p; "
        "SELECT read_doc(payload) FROM db.src;", "hive"
    )
    assert len(nodes) == 1
    assert not complete
    assert nodes[0].find(exp.Anonymous).name.lower() == "read_doc"


def test_write_routing_options_do_not_hide_later_reads_of_the_written_table():
    prefix = "SET hive.load.dynamic.partitions.overwrite.all.after.static.enable=true;"
    insert = ("INSERT OVERWRITE TABLE db.sink PARTITION (p_date='x') "
              "SELECT get_json_object(e.payload, '$.id') FROM db.events e")
    assert parse_result_statements(prefix + insert, "hive")[1]
    assert not parse_result_statements(prefix + insert + "; SELECT * FROM db.sink", "hive")[1]
