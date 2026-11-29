"""A test for SQL NULL is not a read of every JSON member."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


def entries(sql, dialect, paths=('$.spare',)):
    with TestClient(app) as client:
        response = client.post('/api/sql/subfield-lineage', json={
            'sql': sql, 'dialect': dialect,
            'pruning_targets': [{'source': 'db.events', 'column': 'payload', 'paths': list(paths)}],
        })
    assert response.status_code == 200, response.text
    return {row['path']: row for row in response.json()['pruning']['entries']}


@pytest.mark.parametrize('dialect', ['hive', 'spark'])
@pytest.mark.parametrize('predicate', ['IS NULL', 'IS NOT NULL'])
def test_raw_null_test_allows_member_removal_if_container_is_preserved(dialect, predicate):
    sql = f'SELECT e.id FROM db.events e\nWHERE e.payload {predicate}'
    row = entries(sql, dialect)['$.spare']
    assert row['status'] == 'PRUNE'
    assert row['evidence'][0]['line'] == 2
    assert 'NULL' in row['reason']


def test_forwarded_column_nullness_does_not_hide_an_independent_key_read():
    sql = ("WITH v AS (SELECT id, payload AS p FROM db.events "
           "WHERE get_json_object(payload, '$.eligible') = 'Y') "
           "SELECT v.id FROM v WHERE v.p IS NOT NULL")
    vals = entries(sql, 'hive', ('$.eligible', '$.spare'))
    assert {p: v['status'] for p, v in vals.items()} == {'$.eligible': 'KEEP', '$.spare': 'PRUNE'}
    assert vals['$.eligible']['evidence'][0]['path'] == '$.eligible'


def test_derived_null_test_and_whole_result_do_not_count_as_raw_presence_only():
    sql = ("WITH v AS (SELECT id, get_json_object(payload, '$.eligible') AS p FROM db.events) "
           "SELECT v.id FROM v WHERE v.p IS NOT NULL")
    assert entries(sql, 'spark', ('$.eligible',))['$.eligible']['status'] == 'KEEP'
    sql = 'SELECT e.payload FROM db.events e WHERE e.payload IS NOT NULL'
    assert entries(sql, 'hive')['$.spare']['status'] == 'KEEP'
