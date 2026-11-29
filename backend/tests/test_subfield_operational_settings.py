"""Exact, evidence-backed limits admitted by the pruning statement parser."""

import pytest

from app.services.subfield_pruning import assess_pruning
from app.services.subfield_result_parser import parse_result_statements


_SQL = "SELECT get_json_object(payload, '$.used') FROM demo.events;"
_TARGETS = [{"source": "demo.events", "column": "payload", "paths": ["$.used", "$.unused"]}]


@pytest.mark.parametrize(("key", "value", "dialect"), [
    ("hive.exec.max.dynamic.partitions", "6000", "spark"),
    ("HIVE.EXEC.MAX.DYNAMIC.PARTITIONS.PERNODE", "500", "hive"),
    ("hive.exec.max.dynamic.partitions", "2147483647", "hive"),
    ("dfs.client.read.slow.switch.bandwith.threshold", "1048576", "spark"),
    ("dfs.client.read.slow.switch.time.threshold", "10", "hive"),
    ("dfs.client.write.slow.switch.bandwith.threshold", "1048576", "spark"),
    ("dfs.client.write.slow.switch.time.threshold", "10", "spark"),
    ("dfs.client.write.slow.avoid.retry.threshold", "5", "spark"),
    ("spark.kwai.maxPartitionFilesCount", "1000", "spark"),
    ("spark.kwai.maxPartitionFilesCount", "100", "spark"),
])
def test_documented_setting_does_not_hide_proven_unused_path(key, value, dialect):
    pruning = assess_pruning(f"SET {key} = {value};\n{_SQL}", dialect, _TARGETS, {}, {}, [])
    assert {r["path"]: r["status"] for r in pruning["entries"]} == {
        "$.used": "KEEP", "$.unused": "PRUNE",
    }


@pytest.mark.parametrize(("key", "value", "dialect"), [
    ("hive.exec.max.dynamic.partitions", "0", "hive"),
    ("hive.exec.max.dynamic.partitions", "2147483648", "spark"),
    ("hive.exec.max.dynamic.partitions.pernode", "-1", "spark"),
    ("hive.exec.max.dynamic.partitions.pernode", "sizeInBytes", "spark"),
    ("hive.exec.max.dynamic.partitions.skip.errors", "1", "spark"),
    ("dfs.client.read.slow.switch.bandwith.threshold", "1", "spark"),
    ("dfs.client.read.slow.switch.unknown.threshold", "10", "spark"),
    ("spark.kwai.maxPartitionFilesCount", "1", "spark"),
    ("spark.kwai.maxPartitionFilesCount", "1000", "hive"),
    ("spark.kwai.sql.dynamic.raisePartitionCount.threshold", "50", "spark"),
    ("spark.kwai.sql.dynamic.maxRaisePartitionCount", "200", "spark"),
    ("spark.kwai.sql.dynamic.raisePartition.minBytes", "67108864", "spark"),
    ("spark.kwai.resolveMacro.enabled", "true", "spark"),
    ("hive.spark.append.macro.in.conf.enable", "true", "spark"),
    ("spark.sql.caseSensitive", "true", "spark"),
])
def test_undocumented_value_or_semantic_setting_stays_incomplete(key, value, dialect):
    statements, complete = parse_result_statements(f"SET {key}={value};\n{_SQL}", dialect)
    assert len(statements) == 1
    assert complete is False
