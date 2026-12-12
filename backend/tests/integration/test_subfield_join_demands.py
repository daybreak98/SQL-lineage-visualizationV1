"""JOINs may affect row membership even when they add no projected columns."""

import pytest

from app.services.subfield_pruning import assess_pruning


def decisions(sql, *, dialect="spark", columns=None):
    schemas = {table: {"columns": names, "complete": True, "version": "v1", "evidence": "fixture"}
               for table, names in (columns or {}).items()}
    targets = [{"source": "db.events", "column": "payload", "paths": ["$.live", "$.dead"]}]
    rows = assess_pruning(sql, dialect, targets, schemas, {}, [])["entries"]
    return {row["path"]: row["status"] for row in rows}


TRACKED = {"$.live": "KEEP", "$.dead": "PRUNE"}
UNUSED = {"$.live": "PRUNE", "$.dead": "PRUNE"}


@pytest.mark.parametrize("dialect,kind", [("spark", "SEMI"), ("spark", "ANTI"), ("hive", "SEMI")])
def test_same_table_hidden_rhs_filter_and_unconsumed_projection(dialect, kind):
    sql = f"""SELECT e.id FROM db.events e LEFT {kind} JOIN (
                SELECT b.id, get_json_object(b.payload,'$.dead') AS unused
                FROM db.events b WHERE get_json_object(b.payload,'$.live')='Y'
              ) r ON e.id=r.id"""
    assert decisions(sql, dialect=dialect) == TRACKED


@pytest.mark.parametrize("kind", ["SEMI", "ANTI"])
def test_rhs_is_visible_in_own_on_but_hidden_from_star(kind):
    sql = f"SELECT * FROM db.dim d LEFT {kind} JOIN db.events b ON d.id=b.id"
    assert decisions(sql) == UNUSED
    assert decisions(sql + " AND get_json_object(b.payload,'$.live')='Y'") == TRACKED
    assert decisions(sql + """ AND EXISTS (
        SELECT x.id FROM db.other x WHERE x.id=get_json_object(b.payload,'$.live'))""") == TRACKED


def test_repeated_rhs_alias_resolves_to_the_current_instance_only():
    sql = """SELECT d.id FROM db.dim d
             LEFT ANTI JOIN (SELECT payload FROM db.events) r
               ON get_json_object(r.payload,'$.live')=d.id
             LEFT SEMI JOIN (SELECT payload FROM db.other) r
               ON get_json_object(r.payload,'$.dead')=d.id"""
    assert decisions(sql) == TRACKED
    assert decisions(sql.replace("LEFT SEMI JOIN", "INNER JOIN")) == TRACKED


def test_hidden_cte_rhs_using_and_unused_cte():
    sql = """WITH b AS (SELECT get_json_object(e.payload,'$.live') AS k FROM db.events e),
                  unused AS (SELECT get_json_object(s.payload,'$.dead') AS k FROM db.events s)
             SELECT d.id FROM db.dim d LEFT SEMI JOIN b r USING(k)"""
    assert decisions(sql) == TRACKED


@pytest.mark.parametrize("sql", [
    """SELECT b.id FROM (db.events b JOIN db.dim d ON get_json_object(b.payload,'$.live')=d.id)""",
    """SELECT x.id FROM db.other x JOIN
       ((db.events b JOIN db.dim d ON get_json_object(b.payload,'$.live')=d.id)
         JOIN db.labels l ON l.id=d.id) ON x.id=d.id""",
    """SELECT d.id FROM db.dim d LEFT ANTI JOIN
       (db.events b JOIN db.other o ON get_json_object(b.payload,'$.live')=o.id) ON d.id=b.id""",
    """SELECT j.name FROM (db.events b JOIN db.dim d ON get_json_object(b.payload,'$.live')=d.id) j""",
])
def test_join_group_owns_its_predicates(sql):
    assert decisions(sql) == TRACKED


@pytest.mark.parametrize("ref", ["j.payload", "payload"])
def test_aliased_join_group_also_forwards_its_implicit_projection(ref):
    sql = f"SELECT get_json_object({ref},'$.live') FROM (db.events e JOIN db.dim d ON e.id=d.id) j"
    assert decisions(sql, columns={"db.dim": ["id"]}) == TRACKED


def test_later_input_does_not_capture_unqualified_name_in_earlier_on():
    sql = """SELECT d.id FROM db.dim d JOIN db.events e ON get_json_object(payload,'$.live')=d.id
             JOIN db.other o ON d.id=o.id"""
    assert decisions(sql, columns={"db.dim": ["id"], "db.other": ["id", "payload"]}) == TRACKED


@pytest.mark.parametrize("clause", ["JOIN db.other x USING(payload)", "NATURAL JOIN db.other x"])
def test_using_or_natural_does_not_consume_unrelated_input(clause):
    assert decisions(f"SELECT d.id FROM db.dim d {clause} JOIN db.events e ON d.id=e.id") == UNUSED
    assert decisions(f"SELECT e.id FROM db.events e JOIN (db.dim d {clause}) ON e.id=d.id") == UNUSED


def test_natural_join_inside_group_keeps_uncertainty_on_its_inputs():
    result = decisions("SELECT e.id FROM (db.events e NATURAL JOIN db.other o)")
    assert result == {"$.live": "UNKNOWN", "$.dead": "UNKNOWN"}
