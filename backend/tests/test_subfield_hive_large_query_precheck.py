import pytest

from sqlglot import exp

from app.services.subfield_pruning import assess_pruning
from app.services.subfield_result_parser import parse_result_statements


_QUERY = "SELECT get_json_object(payload, '$.used') FROM db.events;"
_HIVE_CHECK = "hive.strict.checks.large.query"


def _decisions(sql, dialect):
    output = assess_pruning(
        sql, dialect,
        [{"source": "db.events", "column": "payload", "paths": ["$.used", "$.other"]}],
        {}, {}, [],
    )
    return {row["path"]: row["status"] for row in output["entries"]}


def test_disabling_the_hive_large_query_admission_check_does_not_add_a_read():
    sql = f"SET {_HIVE_CHECK} = false;\n" + _QUERY
    nodes, complete = parse_result_statements(sql, "hive")
    assert complete and len(nodes) == 1
    assert nodes[0].selects[0].find(exp.Column).name == "payload"
    assert _decisions(sql, "hive") == {"$.used": "KEEP", "$.other": "PRUNE"}


@pytest.mark.parametrize("dialect", ["hive", "spark"])
def test_exact_nonstrict_mode_only_disables_admission_checks(dialect):
    sql = "SET hive.mapred.mode = nonstrict;\n" + _QUERY
    assert parse_result_statements(sql, dialect)[1]
    assert _decisions(sql, dialect) == {"$.used": "KEEP", "$.other": "PRUNE"}


@pytest.mark.parametrize(("setting", "dialect"), [
    ("hive.mapred.mode=strict", "hive"),
    ("hive.mapred.mode=strict", "spark"),
    ("hive.mapred.mode=${hiveconf:mode}", "spark"),
    (f"{_HIVE_CHECK}=true", "hive"),
    (f"{_HIVE_CHECK}=FALSE", "hive"),
    (f"{_HIVE_CHECK.upper()}=false", "hive"),
    (f"{_HIVE_CHECK}=0", "hive"),
    (f"{_HIVE_CHECK}='false'", "hive"),
    (f"{_HIVE_CHECK}=false or true", "hive"),
    (f"{_HIVE_CHECK}=${{hiveconf:admission_flag}}", "hive"),
    (f"{_HIVE_CHECK}=false", "spark"),
    ("hive.strict.checks.type.safety=false", "hive"),
    ("hive.strict.checks.no.partition.filter=false", "hive"),
    ("spark.kwai.maxPartitionFilesCountLimit.enabled=true", "spark"),
    ("spark.sql.write.require.ordering.enabled=false", "spark"),
])
def test_unverified_setting_does_not_certify_negative(setting, dialect):
    sql = f"SET {setting};\n" + _QUERY
    assert not parse_result_statements(sql, dialect)[1]
    assert _decisions(sql, dialect) == {"$.used": "KEEP", "$.other": "UNKNOWN"}
