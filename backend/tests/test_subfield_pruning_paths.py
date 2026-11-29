import pytest

from app.services.subfield_pruning import _candidate_decision, decode_candidate, render_path


@pytest.mark.parametrize("path", ['$.a.b[0].c', '$["a.b"]', "$['a.b']", '$["x\\"y"]', '$.中文'])
def test_supported_paths_round_trip_without_merging_keys(path):
    tokens = decode_candidate(path)
    assert tokens
    assert decode_candidate(render_path(tokens)) == tokens


def test_quoted_member_is_distinct_from_a_nested_path():
    demands = {"complete": True, "gaps": [],
               "reads": [{"path": decode_candidate('$.a.b')}]}
    assert _candidate_decision('$["a.b"]', demands, True)[0] == "PRUNE"
    assert _candidate_decision('$.a', demands, True)[0] == "KEEP"
    assert _candidate_decision('$.a.b', demands, True)[0] == "KEEP"
    assert _candidate_decision('$.a.c', demands, True)[0] == "PRUNE"


def test_array_deletion_preserves_indices_used_by_output():
    demands = {"complete": True, "gaps": [],
               "reads": [{"path": decode_candidate('$.events[2].id')}]}
    assert _candidate_decision('$.events[1]', demands, True)[0] == "KEEP"
    assert _candidate_decision('$.events[1].id', demands, True)[0] == "PRUNE"
    assert _candidate_decision('$.events[3]', demands, True)[0] == "PRUNE"


def test_unknown_function_only_blocks_overlapping_paths():
    demands = {"complete": True, "reads": [],
               "gaps": [{"path": decode_candidate('$.opaque')}]}
    assert _candidate_decision('$.opaque.inner', demands, True)[0] == "UNKNOWN"
    assert _candidate_decision('$.independent', demands, True)[0] == "PRUNE"
    assert _candidate_decision('$.independent', demands, False)[0] == "UNKNOWN"
    assert _candidate_decision('$', demands, True)[0] == "UNKNOWN"
