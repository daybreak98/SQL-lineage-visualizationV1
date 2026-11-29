import pytest

from app.services.subfield_pruning import assess_pruning


_KEY = "spark.sql.adaptive.coalescePartitions.enabled"


def _pruning(prelude, dialect="spark"):
    sql = prelude + "\nSELECT get_json_object(payload, '$.used') FROM db.events"
    output = assess_pruning(
        sql, dialect, [{"source": "db.events", "column": "payload", "paths": ["$.used", "$.other"]}],
        {}, {}, [],
    )
    return {row["path"]: row["status"] for row in output["entries"]}


def test_exact_spark_aqe_coalescing_flag_preserves_logical_reads():
    assert _pruning(f"SET {_KEY} = true;") == {"$.used": "KEEP", "$.other": "PRUNE"}


@pytest.mark.parametrize(("setting", "dialect"), [
    (f"{_KEY} = true", "hive"),
    (f"{_KEY} = false", "spark"),
    (f"{_KEY} = 1", "spark"),
    (f"{_KEY} = 'true'", "spark"),
    (f"{_KEY} = true or false", "spark"),
    (f"{_KEY} = ${{adaptive_flag}}", "spark"),
    (f"{_KEY.lower()} = true", "spark"),
    (f"{_KEY}.unknown = true", "spark"),
    ("spark.sql.adaptive.coalescePartitions.parallelismFirst = true", "spark"),
    ("spark.kwai.maxPartitionFilesCountLimit.enabled = true", "spark"),
])
def test_unknown_aqe_settings_do_not_certify_negative(setting, dialect):
    assert _pruning(f"SET {setting};", dialect) == {"$.used": "KEEP", "$.other": "UNKNOWN"}
