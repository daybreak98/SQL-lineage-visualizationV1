"""A conditional view DDL does not establish that its text became active."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


_PRIOR = "CREATE OR REPLACE VIEW db.final_v AS SELECT get_json_object(payload,'$.old') AS x FROM db.events;"
_CONDITIONAL = "CREATE VIEW IF NOT EXISTS db.final_v AS SELECT get_json_object(payload,'$.new') AS x FROM db.events;"
_CONSUMER = "SELECT x FROM db.final_v;"


def entries(sql, dialect):
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": dialect,
            "pruning_targets": [{"source": "db.events", "column": "payload",
                                 "paths": ["$.old", "$.new", "$.outside"]}],
        })
    assert response.status_code == 200, response.text
    return {row["path"]: row for row in response.json()["pruning"]["entries"]}


def states(rows):
    return {path: row["status"] for path, row in rows.items()}


@pytest.mark.parametrize("dialect", ["hive", "spark"])
def test_conditional_view_can_keep_an_unknown_previous_definition(dialect):
    rows = entries(_CONDITIONAL + _CONSUMER, dialect)
    assert states(rows) == {"$.old": "UNKNOWN", "$.new": "UNKNOWN", "$.outside": "UNKNOWN"}
    assert "已有视图" in rows["$.old"]["reason"]
    assert rows["$.old"]["evidence"][0]["line"] == 1


@pytest.mark.parametrize("dialect", ["hive", "spark"])
def test_condition_does_not_read_its_proposed_json_when_the_view_already_exists_in_the_task(dialect):
    rows = entries(_PRIOR + _CONDITIONAL + _CONSUMER, dialect)
    assert states(rows) == {"$.old": "KEEP", "$.new": "PRUNE", "$.outside": "PRUNE"}


def test_known_replacement_still_binds_unconditionally():
    sql = _CONDITIONAL.replace("CREATE VIEW IF NOT EXISTS", "CREATE OR REPLACE VIEW") + _CONSUMER
    assert states(entries(sql, "spark")) == {"$.old": "PRUNE", "$.new": "KEEP", "$.outside": "PRUNE"}


def test_unconsumed_view_does_not_obscure_the_final_query():
    sql = _CONDITIONAL + "SELECT get_json_object(payload, '$.old') FROM db.events"
    rows = entries(sql, "spark")
    assert states(rows) == {"$.old": "KEEP", "$.new": "PRUNE", "$.outside": "PRUNE"}


def test_a_terminal_view_declaration_still_describes_the_proposed_definition():
    rows = entries(_CONDITIONAL, "spark")
    assert states(rows) == {"$.old": "PRUNE", "$.new": "KEEP", "$.outside": "PRUNE"}


@pytest.mark.parametrize("consumer", [
    "SELECT x FROM default.final_v",
    "SELECT count(*) FROM final_v",
    "SELECT e.label FROM db.events e WHERE EXISTS (SELECT 1 FROM default.final_v)",
])
def test_consuming_the_possible_old_view_includes_its_row_dependencies(consumer):
    sql = _CONDITIONAL.replace("db.final_v", "final_v") + consumer
    assert states(entries(sql, "spark")) == {"$.old": "UNKNOWN", "$.new": "UNKNOWN", "$.outside": "UNKNOWN"}


def test_later_unconditional_replacement_drops_the_unknown_view_binding():
    sql = _CONDITIONAL + _PRIOR + _CONSUMER
    assert states(entries(sql, "spark")) == {"$.old": "KEEP", "$.new": "PRUNE", "$.outside": "PRUNE"}


def test_a_second_conditional_create_cannot_replace_even_an_unknown_live_definition():
    proposed = _CONDITIONAL.replace("$.new", "$.outside")
    rows = entries(_CONDITIONAL + "\n" + proposed + _CONSUMER, "spark")
    assert states(rows) == {"$.old": "UNKNOWN", "$.new": "UNKNOWN", "$.outside": "UNKNOWN"}
    assert rows["$.old"]["evidence"][0]["line"] == 1



def test_unused_cte_does_not_activate_an_uncertain_view_reference():
    sql = (_CONDITIONAL + "WITH dead AS (SELECT x FROM db.final_v) "
           "SELECT label FROM db.events")
    assert states(entries(sql, "spark")) == {"$.old": "PRUNE", "$.new": "PRUNE", "$.outside": "PRUNE"}
