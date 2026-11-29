"""Spark expands only a single unresolved ALL in its global ORDER BY."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


def run(sql, *, columns=("payload", "label"), complete=True, other_schemas=None):
    schema = {"columns": list(columns)}
    if complete:
        schema.update(complete=True, version="fixture-v1", evidence="Spark engine test schema")
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark", "source_schemas": {"db.events": schema, **(other_schemas or {})},
            "pruning_targets": [{"source": "db.events", "column": "payload",
                                 "paths": ["$.sort_key", "$.peer"]}],
        })
    assert response.status_code == 200, response.text
    return {row["path"]: row for row in response.json()["pruning"]["entries"]}


def statuses(rows):
    return tuple(rows[p]["status"] for p in ("$.sort_key", "$.peer"))


def outer(select, order="ALL"):
    return (f"SELECT s.label FROM (SELECT {select}\n"
            f"FROM db.events e ORDER BY {order} LIMIT 1) s")


_KEY = "get_json_object(e.payload,'$.sort_key')"


def test_hidden_order_by_all_column_selects_the_final_row():
    rows = run(outer("e.payload,e.label"))
    assert statuses(rows) == ("KEEP", "KEEP")
    assert rows["$.sort_key"]["evidence"][0]["reason"] == "order_control"


@pytest.mark.parametrize("order", ["ALL", 'all DESC', chr(96) + "ALL" + chr(96)])
def test_expanded_sort_reads_the_extracted_key_but_not_its_sibling(order):
    rows = run(outer(f"{_KEY} AS ranking,e.label", order))
    assert statuses(rows) == ("KEEP", "PRUNE")


def test_real_output_named_all_precedes_expansion_even_if_other_output_is_json():
    sql = outer(f"e.payload,e.label,{_KEY} AS ALL")
    assert statuses(run(sql)) == ("KEEP", "PRUNE")
    assert statuses(run(outer("e.payload,e.label,e.label AS ALL"))) == ("PRUNE", "PRUNE")
    assert statuses(run(outer("e.payload,e.label,e.label AS all", "all"))) == ("PRUNE", "PRUNE")


def test_real_input_all_can_be_used_without_being_projected():
    assert statuses(run(outer("e.payload,e.label"), columns=("payload", "label", "ALL"))) == (
        "PRUNE", "PRUNE",
    )


def test_qualified_all_is_an_ordinary_sort_reference_not_the_shorthand():
    sql = ("SELECT s.label FROM (SELECT e.label FROM (SELECT x.label,"
           "get_json_object(x.payload,'$.sort_key') AS ALL FROM db.events x) e "
           "ORDER BY e.ALL LIMIT 1) s")
    assert statuses(run(sql)) == ("KEEP", "PRUNE")
    assert statuses(run(sql.replace("ORDER BY e.ALL", "ORDER BY ALL"))) == ("KEEP", "PRUNE")


def test_case_and_incomplete_metadata_keep_alternatives_local():
    # Case-insensitive Spark binds the alias, case-sensitive Spark expands.
    assert statuses(run(outer(f"{_KEY} AS ranking,e.label,e.label AS all"))) == ("UNKNOWN", "PRUNE")
    # An incomplete column list cannot exclude a real source column called ALL.
    assert statuses(run(outer(f"{_KEY} AS ranking,e.label"), complete=False)) == ("UNKNOWN", "PRUNE")


def test_consumer_column_names_are_not_visible_to_the_inner_order():
    sql = ("SELECT q.label FROM (SELECT get_json_object(e.payload,'$.sort_key') AS ranking,e.label "
           "FROM db.events e ORDER BY ALL LIMIT 1) q(ALL,label)")
    assert statuses(run(sql)) == ("KEEP", "PRUNE")


def test_semi_join_right_column_is_not_visible_as_a_sort_key():
    sql = (f"SELECT s.label FROM (SELECT {_KEY} AS ranking,e.label FROM db.events e "
           "LEFT SEMI JOIN db.labels d ON e.label=d.label ORDER BY ALL LIMIT 1) s")
    assert statuses(run(sql, other_schemas={"db.labels": {
        "columns": ["label", "ALL"], "complete": True,
        "version": "fixture-v1", "evidence": "Spark engine test schema",
    }})) == ("KEEP", "PRUNE")
