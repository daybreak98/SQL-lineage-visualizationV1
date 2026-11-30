import pytest
from fastapi.testclient import TestClient

from app.main import app


_JSON = "get_json_object(e.payload, '$.items')"
_STRUCTS = f"from_json({_JSON}, 'array<struct<v:string>>')"
_PATHS = ("$.items", "$.other", "$.spare")


def _statuses(projection, output):
    sql = f"WITH expanded AS (SELECT {projection} FROM demo.events e) SELECT {output} FROM expanded"
    with TestClient(app) as client:
        result = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": "spark",
            "pruning_targets": [{"source": "demo.events", "column": "payload", "paths": list(_PATHS)}],
        })
    assert result.status_code == 200, result.text
    return {row["path"]: row["status"] for row in result.json()["pruning"]["entries"]}


@pytest.mark.parametrize("function", ["inline", "inline_outer"])
def test_array_of_structs_controls_generated_row_count_even_without_a_value_use(function):
    assert _statuses(f"{function}({_STRUCTS})", "count(*)") == {
        "$.items": "KEEP", "$.other": "PRUNE", "$.spare": "PRUNE",
    }


@pytest.mark.parametrize(("output", "items"), [("count(*)", "PRUNE"), ("v", "KEEP")])
def test_inline_fixed_array_distinguishes_counts_from_the_consumed_field(output, items):
    projection = f"inline(array(named_struct('v', {_JSON}, 'other', get_json_object(e.payload, '$.other'))))"
    assert _statuses(projection, output) == {"$.items": items, "$.other": "PRUNE", "$.spare": "PRUNE"}


@pytest.mark.parametrize(("output", "items"), [("count(*)", "PRUNE"), ("col0", "KEEP")])
def test_stack_literal_row_count_and_default_output_slot(output, items):
    assert _statuses(f"stack(2, {_JSON}, 'fixed')", output) == {
        "$.items": items, "$.other": "PRUNE", "$.spare": "PRUNE",
    }


def test_qualified_inline_cannot_inherit_a_native_fixed_row_count():
    projection = f"custom.inline(array(named_struct('v', {_JSON}))) AS v"
    assert _statuses(projection, "count(*)") == {
        "$.items": "UNKNOWN", "$.other": "PRUNE", "$.spare": "PRUNE",
    }
