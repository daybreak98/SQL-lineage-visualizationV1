"""Spark GROUP BY ALL first tries to bind a visible, ordinary column."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


def run(sql):
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark",
            "source_schemas": {"db.events": {
                "columns": ["payload", "label"], "complete": True,
                "version": "fixture-v1", "evidence": "Spark test table",
            }},
            "pruning_targets": [{"source": "db.events", "column": "payload",
                                 "paths": ["$.rank", "$.peer"]}],
        })
    assert response.status_code == 200, response.text
    return {r["path"]: r for r in response.json()["pruning"]["entries"]}


def states(entries):
    return tuple(entries[p]["status"] for p in ("$.rank", "$.peer"))


def real_input_group(source_name, ref):
    return ("SELECT count(*) AS n FROM (SELECT "
            f"get_json_object(e.payload,'$.rank') AS {source_name} FROM db.events e) p "
            f"GROUP BY {ref}")


@pytest.mark.parametrize("ref", ["ALL", chr(96) + "ALL" + chr(96)])
def test_hidden_input_all_controls_the_result_rows(ref):
    rows = run(real_input_group("ALL", ref))
    assert states(rows) == ("KEEP", "PRUNE")
    assert rows["$.rank"]["evidence"][0]["reason"] == "group_control"


def test_qualified_group_reference_still_reads_the_true_input():
    assert states(run(real_input_group("ALL", "p.ALL"))) == ("KEEP", "PRUNE")


def test_shorthand_still_groups_on_the_inferred_output_without_siblings():
    sql = ("SELECT t.n FROM (SELECT get_json_object(e.payload,'$.rank') AS ranking,"
           "count(*) AS n FROM db.events e GROUP BY ALL) t")
    assert states(run(sql)) == ("KEEP", "PRUNE")


def test_real_group_column_unrelated_to_json_does_not_force_a_read():
    sql = "SELECT count(*) FROM (SELECT e.payload,e.label AS ALL FROM db.events e) p GROUP BY ALL"
    assert states(run(sql)) == ("PRUNE", "PRUNE")


def test_case_only_input_match_is_a_local_possible_dependency():
    assert states(run(real_input_group("all", "ALL"))) == ("UNKNOWN", "PRUNE")


def test_spark_double_quoted_all_can_expand_when_read_as_an_identifier():
    sql = ("SELECT t.n FROM (SELECT get_json_object(e.payload,'$.rank') AS ranking,"
           'count(*) AS n FROM db.events e GROUP BY "ALL") t')
    assert states(run(sql)) == ("UNKNOWN", "PRUNE")
