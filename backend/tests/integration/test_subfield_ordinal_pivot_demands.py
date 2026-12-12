"""Projection ordinals and shape-changing controls can read unreturned slots."""

import pytest

from app.services.subfield_pruning import assess_pruning


def decisions(sql):
    target = {"source": "db.events", "column": "payload", "paths": ["$.live", "$.dead"]}
    rows = assess_pruning(sql, "spark", [target], {}, {}, [])["entries"]
    return {row["path"]: row["status"] for row in rows}


@pytest.mark.parametrize("clause", [
    "ORDER BY ((2)) DESC LIMIT 1",
    "SORT BY (2) LIMIT 1",
    "GROUP BY (1), (2)",
    "GROUP BY ROLLUP(1, 2)",
    "GROUP BY CUBE(1, 2)",
    "GROUP BY GROUPING SETS ((1), (1, 2))",
])
def test_wrapped_ordinal_reads_only_corresponding_slot(clause):
    sql = f"""SELECT id FROM (
        SELECT id, get_json_object(payload,'$.live') AS k FROM db.events {clause}
    ) q"""
    assert decisions(sql) == {"$.live": "KEEP", "$.dead": "PRUNE"}


@pytest.mark.parametrize("key, expected", [("(2)", "KEEP"), ("(2+1)", "PRUNE"), ("('2')", "PRUNE")])
def test_cte_star_ordinal_does_not_consume_operands_or_text(key, expected):
    sql = f"""WITH src AS (
        SELECT id, get_json_object(payload,'$.live') AS k FROM db.events
    ), limited AS (SELECT * FROM src ORDER BY {key} LIMIT 1)
    SELECT id FROM limited"""
    assert decisions(sql) == {"$.live": expected, "$.dead": "PRUNE"}


@pytest.mark.parametrize("sql", [
    """SELECT a FROM (SELECT id, get_json_object(payload,'$.live') AS k FROM db.events)
       PIVOT (COUNT(*) FOR k IN ('a','b'))""",
    """WITH src AS (SELECT id, get_json_object(payload,'$.live') AS k FROM db.events)
       SELECT a FROM src PIVOT (MAX(k) FOR id IN ('a','b'))""",
    """SELECT a FROM db.dim d JOIN
       (SELECT eid, get_json_object(payload,'$.live') AS k FROM db.events) e ON d.id=e.eid
       PIVOT (MAX(k) FOR id IN ('a','b'))""",
    """SELECT id FROM (SELECT id, get_json_object(payload,'$.live') AS k FROM db.events)
       UNPIVOT (v FOR g IN (k))""",
    """SELECT count(*) FROM
       (SELECT id, get_json_object(payload,'$.live') AS k FROM db.events)
       PIVOT (COUNT(*) FOR id IN ('a','b'))""",
])
def test_pivot_uncertainty_is_limited_to_its_input_projection(sql):
    assert decisions(sql) == {"$.live": "UNKNOWN", "$.dead": "PRUNE"}


def test_physical_pivot_keeps_uncertainty_local_to_its_source():
    sql = """SELECT a FROM db.events
             PIVOT (MAX(get_json_object(payload,'$.live')) FOR id IN ('a','b'))"""
    assert decisions(sql) == {"$.live": "UNKNOWN", "$.dead": "UNKNOWN"}
    separate = """SELECT e.id FROM db.events e JOIN db.dim d
                  PIVOT (MAX(k) FOR category IN ('a','b')) p ON e.id=p.id"""
    assert decisions(separate) == {"$.live": "PRUNE", "$.dead": "PRUNE"}
