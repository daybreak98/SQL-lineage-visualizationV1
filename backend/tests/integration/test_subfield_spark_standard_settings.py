"""Standard Spark/Hive execution settings do not mask independent JSON paths."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


_SPLIT = "mapreduce.input.fileinputformat.split.maxsize=2048000000"
_WRITE = "spark.sql.files.maxRecordsPerFile=20000000"
_STANDARD = (
    _SPLIT,
    "hive.exec.reducers.bytes.per.reducer=1073741824",
    "hive.strict.checks.type.safety=false",
    "hive.mapred.mode=nonstrict",
    _WRITE,
    "hive.merge.sparkfiles=false",
    "hive.merge.mapfiles=false",
    "hive.merge.mapredfiles=false",
    "spark.sql.parquet.filterPushdown=true",
    "spark.sql.parquet.enableVectorizedReader=true",
    "spark.network.timeout=600s",
    "spark.rpc.askTimeout=300s",
)
_SQL = (
    "INSERT OVERWRITE TABLE demo.out SELECT get_json_object(e.payload,'$.used') AS used "
    "FROM demo.events e WHERE e.id > 0"
)


def _verdicts(sql=_SQL, *, settings=(), dialect="spark"):
    sql = "\n".join([*(f"SET {setting};" for setting in settings), sql])
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql,
            "dialect": dialect,
            "pruning_targets": [{
                "source": "demo.events", "column": "payload", "paths": ["$.used", "$.spare"],
            }],
        })
    assert response.status_code == 200, response.text
    return {entry["path"]: entry["status"] for entry in response.json()["pruning"]["entries"]}


def test_documented_standard_settings_leave_unused_key_prunable():
    assert _verdicts(settings=_STANDARD) == {"$.used": "KEEP", "$.spare": "PRUNE"}


@pytest.mark.parametrize("unverified", [
    "spark.kwai.maxPartitionFilesCountLimit.enabled=true",
    "spark.sql.write.require.ordering.enabled=false",
    "hive.spark.append.macro.in.conf.enable=true",
    "spark.kwai.resolveMacro.enabled=true",
    "spark.sql.parquet.fieldId.read.enabled=true",
    "spark.sql.ansi.enabled=true",
    "spark.network.timeout=runtime_config()",
    "mapreduce.input.fileinputformat.split.maxsize=0",
    "spark.sql.files.maxRecordsPerFile=9223372036854775808",
])
def test_no_vendor_inference_or_dynamic_or_semantic_whitelist(unverified):
    assert _verdicts(settings=(*_STANDARD, unverified)) == {"$.used": "KEEP", "$.spare": "UNKNOWN"}


def test_standard_subset_does_not_broaden_the_hive_dialect():
    assert _verdicts(settings=(_SPLIT,), dialect="hive") == {"$.used": "KEEP", "$.spare": "UNKNOWN"}


@pytest.mark.parametrize(("setting", "value"), [
    (_SPLIT, "spark_partition_id()"),
    (_SPLIT, "`BLOCK__OFFSET__INSIDE__FILE`"),
    (_WRITE, "input_file_name()"),
])
def test_layout_observers_still_prevent_negative_proof(setting, value):
    sql = _SQL.replace("AS used", f"AS used, {value} AS location_value")
    assert _verdicts(sql, settings=(setting,)) == {"$.used": "KEEP", "$.spare": "UNKNOWN"}


def test_layout_setting_does_not_hide_an_ordering_dependency():
    sql = _SQL.replace("get_json_object(e.payload,'$.used')", "e.id")
    sql += " ORDER BY get_json_object(e.payload,'$.used') LIMIT 1"
    assert _verdicts(sql, settings=(_SPLIT,)) == {"$.used": "KEEP", "$.spare": "UNKNOWN"}


def test_collect_set_output_can_observe_the_execution_order():
    sql = _SQL.replace("get_json_object(e.payload,'$.used')", "MAX(get_json_object(e.payload,'$.used'))")
    sql = sql.replace("AS used", "AS used, collect_set(e.id) AS ids")
    assert _verdicts(sql, settings=(_SPLIT,)) == {"$.used": "KEEP", "$.spare": "UNKNOWN"}
