"""Column lists on table references rename positions, including swapped names."""

import pytest
from fastapi.testclient import TestClient

from app.main import app


def query(expression, *, aliases="payload,extra", version="v1", names=("extra", "payload"), paths=None,
          dialect="spark", join=""):
    order = {"profile": "SPARK_VISIBLE_INPUT_ORDER", "version": version, "column_count": len(names),
             "members": [{"name": col, "source_ordinal": n} for n, col in enumerate(names, 1)]}
    # The column set alone is deliberately listed in a different order.
    schema = {"columns": ["payload", "extra"], "complete": True, "version": "v1", "evidence": "fixture"}
    if version is not None:
        schema["select_star_order"] = order
    target = {"source": "db.events", "column": "payload"}
    if paths is not None:
        target["paths"] = paths
    with TestClient(app) as client:
        result = client.post("/api/sql/subfield-lineage", json={
            "sql": f"SELECT {expression} FROM db.events AS e({aliases}){join}",
            "dialect": dialect, "pruning_targets": [target], "source_schemas": {"db.events": schema},
        })
    assert result.status_code == 200, result.text
    return {r["path"]: r for r in result.json()["pruning"]["entries"]}


@pytest.mark.parametrize("aliases,ref", [("payload,extra", "e.extra"), ("a,b", "b"), ("x,y", "e.y")])
def test_verified_source_order_binds_by_position(aliases, ref):
    rows = query(f"get_json_object({ref}, '$.id')", aliases=aliases, paths=["$.id", "$.other"])
    assert {key: row["status"] for key, row in rows.items()} == {"$.id": "KEEP", "$.other": "PRUNE"}
    assert query("get_json_object(e.payload, '$.id')", paths=["$.id"])["$.id"]["status"] == "PRUNE"


@pytest.mark.parametrize("options", [{"version": None}, {"version": "stale"}, {"aliases": "x,extra,extra"},
                                     {"names": ("extra", "extra")}, {"aliases": "extra,extra"}])
def test_unverified_rename_blocks_only_overlapping_candidates(options):
    rows = query("get_json_object(e.extra, '$.id')", **options, paths=["$.id", "$.other"])
    assert rows["$.id"]["status"] == "UNKNOWN"
    assert rows["$.id"]["gaps"] == ["SOURCE_BINDING_UNRESOLVED"]
    assert rows["$.other"]["status"] == "PRUNE"


def test_automatic_paths_use_physical_column_and_never_an_unverified_rename():
    expr = "get_json_object(e.extra,'$.items[*].id'), f(get_json_object(e.payload, '$.wrong'))"
    rows = query(expr)
    assert list(rows) == ["$.items"] and rows["$.items"]["status"] == "KEEP"
    assert query(expr, version=None) == {}
    assert query("get_json_object(new_name,'$.id')", aliases="x,new_name", version=None,
                 paths=["$.id"])["$.id"]["status"] == "UNKNOWN"


def test_two_references_to_the_same_table_have_independent_renames():
    rows = query("get_json_object(e.x, '$.left'), get_json_object(f.x, '$.wrong')",
                 aliases="y,x", join=" JOIN db.events f(x,y) ON e.y=f.x WHERE get_json_object(f.y,'$.right')='1'",
                 paths=["$.left", "$.right", "$.wrong"])
    assert {k: row["status"] for k, row in rows.items()} == {
        "$.left": "KEEP", "$.right": "KEEP", "$.wrong": "PRUNE",
    }


def test_hive_does_not_reuse_a_spark_order_receipt():
    rows = query("get_json_object(e.extra, '$.id')", dialect="hive", paths=["$.id"])
    assert rows["$.id"]["status"] == "UNKNOWN"
