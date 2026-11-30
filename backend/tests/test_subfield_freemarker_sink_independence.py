import pytest
from fastapi.testclient import TestClient
from sqlglot import exp

from app.services.subfield_pruning import assess_pruning
from app.services.subfield_result_parser import parse_result_statements


_ASSIGNMENT = r"<#assign output_table = '${db[\'logical_db\']}.destination'>"
_SOURCE = "warehouse.events"
_PROJECTION = "SELECT get_json_object(payload, '$.used') FROM " + _SOURCE


def _write(query=_PROJECTION, *, prefix="", suffix=""):
    return f"{_ASSIGNMENT}\n{prefix}INSERT OVERWRITE TABLE ${{output_table}} {query};{suffix}"


def _decisions(sql):
    output = assess_pruning(
        sql, "spark", [{"source": _SOURCE, "column": "payload", "paths": ["$.used", "$.unused"]}],
        {}, {}, [],
    )
    return {entry["path"]: entry["status"] for entry in output["entries"]}


def test_static_distinct_sink_suffix_allows_pruning_without_claiming_a_physical_sink():
    sql = _write(
        "PARTITION (ds='{{ ds_nodash }}') WITH event_rows AS ("
        + _PROJECTION.replace(" FROM", " AS used FROM", 1) + ") SELECT used FROM event_rows",
        prefix="SET spark.executor.cores=3;\n",
    )
    nodes, complete = parse_result_statements(sql, "spark")
    assert complete
    assert nodes[0].meta["pruning_unbound_sink"] is True
    assert not nodes[0].this.db
    assert [table.name for table in nodes[0].expression.find_all(exp.Table)] == ["event_rows", "events"]
    assert _decisions(sql) == {"$.used": "KEEP", "$.unused": "PRUNE"}


@pytest.mark.parametrize("query", [
    _PROJECTION + " CROSS JOIN another.DESTINATION d",
    _PROJECTION + " CROSS JOIN destination d",
    _PROJECTION + " CROSS JOIN `another.Destination` d",
    "WITH audit AS (SELECT * FROM other.destination) " + _PROJECTION,
    _PROJECTION + " CROSS JOIN read_files('/unknown') d",
    _PROJECTION + " CROSS JOIN parquet.`snapshot` d",
    _PROJECTION + " CROSS JOIN ${dynamic_relation} d",
    _PROJECTION + " WHERE p_date = '{{ arbitrary_template }}'",
    _PROJECTION + " CROSS JOIN other.events",
    _PROJECTION + " a CROSS JOIN other.inputs A",
    _PROJECTION.replace("payload", "unknown_alias.payload"),
    _PROJECTION + " WHERE EXISTS (SELECT 1 FROM other.destination)",
])
def test_incomplete_or_overlapping_reads_do_not_certify_negative(query):
    assert not parse_result_statements(_write(query), "spark")[1]
    assert _decisions(_write(query))["$.unused"] == "UNKNOWN"


def test_opaque_from_relation_cannot_prove_sink_independence_in_the_api():
    from app.main import app

    sql = _write(_PROJECTION + " CROSS JOIN read_files('/unknown') d")
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark",
            "source_schemas": {_SOURCE: {
                "columns": ["payload"], "complete": True, "version": "fixture", "evidence": "source schema",
            }},
            "pruning_targets": [{"source": _SOURCE, "column": "payload", "paths": ["$.used", "$.unused"]}],
        })
    assert response.status_code == 200, response.text
    statuses = {entry["path"]: entry["status"] for entry in response.json()["pruning"]["entries"]}
    assert statuses == {"$.used": "UNKNOWN", "$.unused": "UNKNOWN"}


@pytest.mark.parametrize("prefix,suffix", [
    ("USE other_catalog;\n", ""),
    ("CREATE TEMPORARY FUNCTION setup AS 'jobs.ChangeResolution';\n", ""),
    ("CREATE TABLE IF NOT EXISTS db.other (id STRING);\n", ""),
    ("WITH audit AS (SELECT * FROM other.destination) ", ""),
    ("", "SELECT * FROM warehouse.audit"),
    ("", "CREATE TABLE IF NOT EXISTS db.other (id STRING);"),
    ("", "SET spark.executor.cores=2;"),
    ("-- <#if enabled>\n", "-- </#if>\n"),
    ("-- [#if enabled]\n", "-- [/#if]\n"),
    ("-- ${possible_newline_and_sql}\n", ""),
])
def test_unknown_execution_scope_or_nonterminal_sink_does_not_certify_negative(prefix, suffix):
    sql = _write(prefix=prefix, suffix=suffix)
    assert not parse_result_statements(sql, "spark")[1]
    assert _decisions(sql)["$.unused"] == "UNKNOWN"


def test_target_replacement_predicate_does_not_certify_negative():
    sql = _write().replace("INSERT OVERWRITE", "INSERT INTO").replace(
        "} SELECT", "} REPLACE WHERE id < 3 SELECT", 1,
    )
    assert not parse_result_statements(sql, "spark")[1]
    assert _decisions(sql)["$.unused"] == "UNKNOWN"
