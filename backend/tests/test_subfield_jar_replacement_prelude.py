import pytest

from app.services.subfield_pruning import assess_pruning
from app.services.subfield_result_parser import parse_result_statements


_JAR = "viewfs://warehouse-cluster/operations/resources/functions.jar"
_DELETE = f"DELETE JAR {_JAR};"
_ADD = f"ADD JAR {_JAR};"
_REGISTER = "CREATE TEMPORARY FUNCTION opaque_read AS 'sample.OpaqueUdf';"
_QUERY = "SELECT get_json_object(payload, '$.used') FROM db.events;"


def _assessment(sql):
    result = assess_pruning(
        sql, "hive", [{"source": "db.events", "column": "payload", "paths": ["$.used", "$.other"]}],
        {}, {}, [],
    )
    return {row["path"]: row["status"] for row in result["entries"]}


def test_identical_adjacent_jar_replacement_is_a_resource_only_prelude():
    sql = "\n".join([
        _DELETE, _ADD, _REGISTER,
        "delete jar hdfs:///warehouse/second.jar;", "add jar hdfs:///warehouse/second.jar;",
        _QUERY,
    ])
    results, complete = parse_result_statements(sql, "hive")
    assert complete and len(results) == 1
    assert _assessment(sql) == {"$.used": "KEEP", "$.other": "PRUNE"}


def test_resource_replacement_does_not_supply_an_opaque_udfs_read_contract():
    sql = "\n".join([_DELETE, _ADD, _REGISTER, _QUERY.replace(
        " FROM", ", opaque_read(payload) FROM", 1,
    )])
    assert parse_result_statements(sql, "hive")[1]
    assert _assessment(sql) == {"$.used": "KEEP", "$.other": "UNKNOWN"}


@pytest.mark.parametrize("before,between,delete,add", [
    ("", "", _DELETE, ""),
    ("", "", _DELETE, _ADD.replace("functions", "different")),
    ("", "", _DELETE, _ADD.replace("functions", "Functions")),
    ("", "", _DELETE.replace("JAR", "FILE"), _ADD.replace("JAR", "FILE")),
    ("", _REGISTER, _DELETE, _ADD),
    ("", "SELECT 1;", _DELETE, _ADD),
    ("", "DO SOMETHING ELSE;", _DELETE, _ADD),
    ("SELECT 1;", "", _DELETE, _ADD),
    ("", "", _DELETE.replace("operations", "{{ source_dir }}"), _ADD.replace("operations", "{{ source_dir }}")),
    ("", "", _DELETE.replace("functions.jar", "functions.jar?x=1"), _ADD.replace("functions.jar", "functions.jar?x=1")),
    ("", "", _DELETE.replace("functions.jar", "../functions.jar"), _ADD.replace("functions.jar", "../functions.jar")),
    ("", "", _DELETE.replace("viewfs:", "unknown:"), _ADD.replace("viewfs:", "unknown:")),
])
def test_nonadjacent_distinct_or_unverified_resource_refresh_keeps_unknown(before, between, delete, add):
    sql = "\n".join([before, delete, between, add, _QUERY])
    assert not parse_result_statements(sql, "hive")[1]
    assert _assessment(sql)["$.other"] == "UNKNOWN"


@pytest.mark.parametrize("task_count", [2, 3])
def test_resource_refresh_cannot_cross_task_markers(task_count):
    sql = (
        f"-- ##### \u4efb\u52a1 1/{task_count} | dagId: 110 #####\n" + _DELETE + "\n"
        f"-- ##### \u4efb\u52a1 2/{task_count} | dagId: 120 #####\n" + _ADD + "\n" + _QUERY
    )
    assert not parse_result_statements(sql, "hive")[1]
    assert _assessment(sql)["$.other"] == "UNKNOWN"


def test_later_task_has_its_own_resource_prelude():
    sql = (
        "-- ##### \u4efb\u52a1 1/2 | dagId: 110 #####\nSELECT 1;\n"
        "-- ##### \u4efb\u52a1 2/2 | dagId: 120 #####\n" + _DELETE + "\n" + _ADD + "\n" + _QUERY
    )
    nodes, complete = parse_result_statements(sql, "hive")
    assert complete
    assert [node.meta["pruning_export_task"] for node in nodes] == [0, 1]


def test_resource_replacement_cannot_validate_an_external_udf_contract():
    sql = "\n".join([_DELETE, _ADD, _REGISTER, _QUERY])
    udf_sql = "CREATE TEMPORARY MACRO opaque_read(p STRING) get_json_object(p, '$.used');"
    assert not parse_result_statements(sql, "hive", udf_sql=udf_sql)[1]
