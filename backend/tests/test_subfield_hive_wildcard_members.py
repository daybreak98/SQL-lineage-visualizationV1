"""Hive wildcard paths can flatten arrays before a later positional selector."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


def results(expr, paths, dialect='hive'):
    with TestClient(app) as client:
        response = client.post('/api/sql/subfield-lineage', json={
            'sql': f'SELECT {expr} FROM db.events e', 'dialect': dialect,
            'pruning_targets': [{'source': 'db.events', 'column': 'payload', 'paths': paths}],
        })
    assert response.status_code == 200, response.text
    return {row['path']: row['status'] for row in response.json()['pruning']['entries']}


@pytest.mark.parametrize('expr,affected,unrelated', [
    ("get_json_object(e.payload, '$.boxes[*].items.state')",
     '$.boxes[0].items[1].state', '$.boxes[0].items[1].peer'),
    ("get_json_object(get_json_object(e.payload, '$.boxes[*].items.state'), '$[0]')",
     '$.boxes[0].items[0].state', '$.boxes[0].items[0].peer'),
    ("get_json_object(get_json_object(e.payload, '$.items.state[*]'), '$.id')",
     '$.items[0].state.id', '$.items[0].peer'),
    ("get_json_object(e.payload, '$.items[*].state[1].id')",
     '$.items[1].state[0].id', '$.items[1].state[0].peer'),
    ("get_json_object(e.payload, '$.items[*].state[1].id')",
     '$.items[1].state.id', '$.items[1].state.peer'),
    ("vendor_udf(get_json_object(e.payload, '$.items.state[*]'))",
     '$.items[0].state', '$.items[0].peer'),
    ("get_json_object(get_json_object(e.payload, '$.items[*].state[1]'), '$.id')",
     '$.items[1].state[0].id', '$.items[1].other'),
    ("get_json_object(get_json_object(e.payload, '$.items[*].state[1]'), '$.id')",
     '$.items[1].state::json.id', '$.items[1].other'),
    ("get_json_object(get_json_object(e.payload, '$.encoded'), '$.items[*].state[1].id')",
     '$.encoded::json.items[1].state[0].id', '$.encoded::json.items[1].state[0].peer'),
    ("get_json_object(get_json_object(get_json_object(e.payload, '$.encoded'), '$.items[*].state[1]'), '$.id')",
     '$.encoded::json.items[1].state::json.id', '$.encoded::json.items[1].other'),
])
def test_hive_wildcard_keeps_possible_member_without_blocking_a_disjoint_path(expr, affected, unrelated):
    assert results(expr, [affected, unrelated, '$.outside']) == {
        affected: 'UNKNOWN', unrelated: 'PRUNE', '$.outside': 'PRUNE',
    }


def test_only_hive_member_projection_offsets_are_reinterpreted():
    member = '$.items[1].state[0].id'
    expr = "get_json_object(e.payload, '$.items[*].state[1].id')"
    assert results(expr, [member], 'spark') == {member: 'PRUNE'}
    direct = '$.items[0][0].id'
    expr = "get_json_object(e.payload, '$.items[*][1].id')"
    assert results(expr, [direct]) == {direct: 'PRUNE'}


def test_hive_opaque_argument_keeps_the_whole_possible_contributing_element():
    expr = "vendor_udf(get_json_object(e.payload, '$.items.state[*]'))"
    assert results(expr, ['$.items[0]', '$.items[0].peer']) == {'$.items[0]': 'UNKNOWN', '$.items[0].peer': 'PRUNE'}


def test_hive_fixed_prefix_is_not_changed_by_a_later_wildcard():
    expr = "get_json_object(e.payload, '$.wrappers[1].items[*].state[1].id')"
    other_prefix = '$.wrappers[0].items[1].state[0].id'
    assert results(expr, [other_prefix]) == {other_prefix: 'PRUNE'}
