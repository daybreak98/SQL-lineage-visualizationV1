"""Default pruning candidates include the carriers of proven reparses."""
import pytest
from fastapi.testclient import TestClient

from app.main import app


_CARRIER = '$.exp_params::json.ad_placement_params'
_LEAF = _CARRIER + '::json.is_ad_photo'
_SIBLING = '$.exp_params::json.unrelated'
_VALUE = ("get_json_object(get_json_object(get_json_object(e.payload, '$.exp_params'), "
          "'$.ad_placement_params'), '$.is_ad_photo')")


def analyze(dialect='hive', *, explicit=None, inventory=None, catalog_complete=False, expr=_VALUE):
    target = {'source': 'db.events', 'column': 'payload'}
    request = {'sql': f'SELECT {expr} FROM db.events e', 'dialect': dialect, 'pruning_targets': [target]}
    if explicit is not None:
        target['paths'] = explicit
    if inventory is not None:
        schema = {'columns': ['payload'], 'json_paths': {'payload': inventory}}
        if catalog_complete:
            schema.update(complete=True, version='fixture-v1', evidence='fixture JSON key inventory')
        request['source_schemas'] = {'db.events': schema}
    with TestClient(app) as client:
        result = client.post('/api/sql/subfield-lineage', json=request)
    assert result.status_code == 200, result.text
    return result.json()['pruning']


@pytest.mark.parametrize('dialect', ['hive', 'spark'])
def test_default_listing_includes_the_observed_intermediate_reparse_carrier(dialect):
    pruning = analyze(dialect)
    entries = {e['path']: e for e in pruning['entries']}
    assert entries[_LEAF]['status'] == entries[_CARRIER]['status'] == 'KEEP'
    assert entries[_CARRIER]['evidence'][0]['path'] == _LEAF
    assert _SIBLING not in entries
    assert len(pruning['entries']) == len(entries) == pruning['targets'][0]['candidate_count']
    assert pruning['targets'][0]['inventory_complete'] is False


def test_reparse_carriers_preserve_explicit_and_catalog_path_scope():
    args = [_LEAF, _SIBLING]
    result = analyze(explicit=args)
    assert {e['path']: e['status'] for e in result['entries']} == {_LEAF: 'KEEP', _SIBLING: 'PRUNE'}
    unverified = analyze(inventory=args)
    entries = {e['path']: e['status'] for e in unverified['entries']}
    assert entries[_LEAF] == 'KEEP' and entries[_SIBLING] == 'UNKNOWN'
    assert _CARRIER not in entries
    assert unverified['targets'][0]['inventory_complete'] is False
    confirmed = analyze(inventory=args, catalog_complete=True)
    entries = {e['path']: e['status'] for e in confirmed['entries']}
    assert entries[_LEAF] == 'KEEP' and entries[_SIBLING] == 'PRUNE'
    assert _CARRIER not in entries
    assert confirmed['targets'][0]['inventory_complete'] is True


def test_unproven_opaque_access_does_not_invent_intermediate_candidates():
    result = analyze(expr=f'vendor_udf({_VALUE})')
    assert _CARRIER not in {e['path'] for e in result['entries']}


def test_default_expansion_does_not_evict_existing_paths_at_the_limit(monkeypatch):
    from app.services import subfield_pruning

    monkeypatch.setattr(subfield_pruning, '_MAX_AUTO_PRUNING_PATHS', 1)
    result = analyze()
    paths = {e['path'] for e in result['entries']}
    assert {'$.exp_params', _LEAF} <= paths
    assert _CARRIER not in paths
