import pytest

from app.services.subfield_pruning import _candidate_decision, _index_by_root_key, decode_candidate, render_path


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


@pytest.mark.parametrize("hive", [False, True])
def test_first_key_index_preserves_verdict_reasons_and_ordered_evidence(hive):
    reads = [{"path": decode_candidate(path), "line": n, "hive_member_lookup": True}
             for n, path in enumerate(["$.a.b", "$.A", "$.a.c[3]", '$["a.b"]', "$.j::json.k", "$.a.b"], 1)]
    demands = {"complete": True, "reads": reads,
               "gaps": [{"path": decode_candidate("$.q.id"), "line": 17}],
               "opaque_inputs": {decode_candidate("$.q.id"): ("f", 17, 2)}}
    index = _index_by_root_key(demands)
    assert index is not None
    for path in ["$.a", "$.a.c[1]", "$.a[1].b", '$["a.b"]', "$.j.k", "$.q.id", "$.q",
                 "$.q.extra", "$.none", "$::json.a.b", "$[0].b", "$.A", "$.a.b"]:
        expected = _candidate_decision(path, demands, True, hive=hive)
        assert _candidate_decision(path, demands, True, hive=hive, root_index=index) == expected


@pytest.mark.parametrize("path", [(), (("index", 2),), (("any_element", None),), decode_candidate("$::json.a")])
def test_mixed_roots_use_full_evidence(path):
    assert _index_by_root_key({"reads": [{"path": decode_candidate("$.k")}], "gaps": [{"path": path}]}) is None
