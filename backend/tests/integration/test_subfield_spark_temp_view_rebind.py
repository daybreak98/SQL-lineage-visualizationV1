"""Spark SQL temp views can defer dependency binding until they are read."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


_CONFIG = "SET spark.sql.legacy.storeAnalyzedPlanForView="
_OLD = "CREATE OR REPLACE TEMP VIEW stage_v AS SELECT get_json_object(payload,'$.old') AS x FROM db.events;"
_NEW = _OLD.replace("$.old", "$.new")
_LATER = _OLD.replace("$.old", "$.later")
_V = "CREATE OR REPLACE TEMP VIEW exposed_v AS SELECT x FROM stage_v;"
_READ = "SELECT x FROM exposed_v;"


def entries(sql):
    with TestClient(app) as client:
        r = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark",
            "source_schemas": {"db.events": {
                "columns": ["payload", "label"], "complete": True,
                "version": "fixture-v1", "evidence": "native Spark local setup",
            }},
            "pruning_targets": [{"source": "db.events", "column": "payload",
                                 "paths": ["$.old", "$.new", "$.later", "$.peer"]}],
        })
    assert r.status_code == 200, r.text
    return {row["path"]: row for row in r.json()["pruning"]["entries"]}


def states(rows):
    return tuple(rows[p]["status"] for p in ("$.old", "$.new", "$.later", "$.peer"))


def test_live_vs_frozen_definition_only_protects_the_two_seen_keys():
    rows = entries(_OLD + _V + _NEW + _READ)
    assert states(rows) == ("UNKNOWN", "UNKNOWN", "PRUNE", "PRUNE")


def test_without_a_name_replacement_the_original_read_remains_explicit():
    assert states(entries(_OLD + _V + _READ)) == ("KEEP", "PRUNE", "PRUNE", "PRUNE")


def test_a_deeper_view_uses_the_same_consumption_time():
    other = "CREATE OR REPLACE TEMP VIEW outer_v AS SELECT x FROM exposed_v;"
    assert states(entries(_OLD + _V + other + _NEW + "SELECT x FROM outer_v")) == (
        "UNKNOWN", "UNKNOWN", "PRUNE", "PRUNE",
    )


def test_later_rebinding_does_not_rewrite_already_consumed_results():
    sql = (_OLD + _V + "INSERT INTO db.sink SELECT x FROM exposed_v;" + _NEW
           + "SELECT label FROM db.events;")
    assert states(entries(sql)) == ("KEEP", "PRUNE", "PRUNE", "PRUNE")


@pytest.mark.parametrize("mode, expected", [
    ("true", ("KEEP", "PRUNE", "PRUNE", "PRUNE")),
    ("false", ("PRUNE", "KEEP", "PRUNE", "PRUNE")),
])
def test_exact_statement_local_storage_mode_selects_one_path(mode, expected):
    assert states(entries(_CONFIG + mode + ";" + _OLD + _V + _NEW + _READ)) == expected


def test_frozen_parent_captures_its_live_child_when_parent_is_created():
    sql = (_CONFIG + "false;" + _OLD + _V + _NEW + _CONFIG + "true;"
           "CREATE OR REPLACE TEMP VIEW outer_v AS SELECT x FROM exposed_v;"
           + _LATER + "SELECT x FROM outer_v;")
    assert states(entries(sql)) == ("PRUNE", "KEEP", "PRUNE", "PRUNE")



def test_same_name_persistent_view_does_not_replace_the_local_temp_view():
    persistent = _NEW.replace("TEMP VIEW", "VIEW")
    sql = _CONFIG + "false;" + _OLD + _V + persistent + _READ
    rows = entries(sql)
    # The persistent declaration is its own sink, but the final SQL still
    # reads the temporary stage_v, so its old key also must be kept.
    assert states(rows) == ("KEEP", "KEEP", "PRUNE", "PRUNE")


def test_lateral_tuple_reads_the_rebound_temp_source_in_its_from_prefix():
    temp = (
        "CREATE OR REPLACE TEMP VIEW exposed_v AS SELECT t.picked FROM stage_v s "
        "LATERAL VIEW json_tuple(s.x,'key') t AS picked;"
    )
    assert states(entries(_OLD + temp + _NEW + "SELECT picked FROM exposed_v;")) == (
        "UNKNOWN", "UNKNOWN", "PRUNE", "PRUNE",
    )



def test_case_only_view_names_may_be_distinct_objects():
    variant = _NEW.replace("stage_v", "STAGE_V")
    sql = _CONFIG + "false;" + _OLD + _V + variant + _READ
    assert states(entries(sql)) == ("UNKNOWN", "UNKNOWN", "PRUNE", "PRUNE")
