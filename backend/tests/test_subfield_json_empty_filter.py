"""Exact named JSON reads can make empty-value comparisons redundant in WHERE."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


def statuses(sql, dialect='hive'):
    paths = ['$.profile_package::json.visited_uid', '$.spare']
    with TestClient(app) as client:
        res = client.post('/api/sql/subfield-lineage', json={
            'sql': sql, 'dialect': dialect, 'pruning_targets': [
                {'source': 'db.events', 'column': 'payload', 'paths': paths},
            ],
        })
    assert res.status_code == 200, res.text
    return {row['path']: row['status'] for row in res.json()['pruning']['entries']}


_GUARD = "get_json_object(get_json_object(e.payload, '$.profile_package'), '$.visited_uid') IS NOT NULL"


@pytest.mark.parametrize('dialect', ['hive', 'spark'])
def test_same_column_native_nonnull_read_implies_both_empty_tests(dialect):
    sql = f"SELECT e.id FROM db.events e WHERE e.payload <> '' AND ('{{}}' <> e.payload AND {_GUARD})"
    assert statuses(sql, dialect) == {'$.profile_package::json.visited_uid': 'KEEP', '$.spare': 'PRUNE'}


def test_opaque_downstream_id_consumer_does_not_make_implied_raw_presence_a_content_read():
    sql = ("WITH v AS (SELECT e.id FROM db.events e WHERE e.payload IS NOT NULL "
           f"AND e.payload <> '{{}}' AND {_GUARD}) SELECT vendor_udf(v.id) FROM v")
    assert statuses(sql) == {'$.profile_package::json.visited_uid': 'KEEP', '$.spare': 'PRUNE'}


@pytest.mark.parametrize('sql', [
    f"SELECT e.id FROM db.events e WHERE e.payload <> '{{}}' AND ({_GUARD} OR e.id = 0)",
    "SELECT e.id FROM db.events e CROSS JOIN db.other x WHERE e.payload <> '{}' "
    "AND get_json_object(x.payload, '$.wanted') IS NOT NULL",
    'SELECT e.id FROM db.events e WHERE e.payload <> \'{"profile_package":{"visited_uid":"A"},"spare":"X"}\' '
    f'AND {_GUARD}',
    "CREATE TEMPORARY FUNCTION get_json_object AS 'example.Opaque'; "
    f"SELECT e.id FROM db.events e WHERE e.payload <> '{{}}' AND {_GUARD}",
])
def test_empty_comparison_remains_a_full_read_without_exact_implication(sql):
    assert statuses(sql)['$.spare'] == 'KEEP'
