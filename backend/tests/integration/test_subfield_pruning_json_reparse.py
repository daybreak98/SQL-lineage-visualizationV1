import pytest
from fastapi.testclient import TestClient

from app.main import app

_NESTED = "SELECT get_json_object(get_json_object(e.payload,'$.nested'),'$.k') FROM db.events e"
_DIRECT = "SELECT get_json_object(e.payload,'$.nested.k') FROM db.events e"
_TYPED = "$.nested::json.k"


def _analyze(sql, paths=None, dialect="spark"):
    target = {"source": "db.events", "column": "payload"}
    if paths is not None:
        target["paths"] = paths
    with TestClient(app) as api:
        response = api.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": dialect, "pruning_targets": [target],
        })
    assert response.status_code == 200, response.text
    return {entry["path"]: entry for entry in response.json()["pruning"]["entries"]}


def _statuses(entries):
    return {path: row["status"] for path, row in entries.items()}


@pytest.mark.parametrize("dialect", ["spark", "hive"])
def test_automatic_paths_publish_the_actual_reparse_and_no_flattened_path(dialect):
    entries = _analyze(_NESTED, dialect=dialect)
    assert _statuses(entries) == {"$.nested": "KEEP", _TYPED: "KEEP"}
    assert entries[_TYPED]["evidence"] == [
        {"path": _TYPED, "line": 1, "reason": "final_projection"},
    ]


def test_explicit_nested_candidates_preserve_the_parent_and_legacy_overlap():
    entries = _analyze(_NESTED, [_TYPED, "$.nested", "$.nested.k", "$.separate"])
    assert _statuses(entries) == {
        _TYPED: "KEEP", "$.nested": "KEEP", "$.nested.k": "KEEP", "$.separate": "PRUNE",
    }
    assert entries["$.nested.k"]["evidence"][0]["path"] == _TYPED


def test_native_path_does_not_claim_reparse_or_certify_ambiguous_deletion():
    assert _statuses(_analyze(_DIRECT)) == {"$.nested.k": "KEEP"}
    entries = _analyze(_DIRECT, [_TYPED, "$.nested.k", "$.nested", "$.separate::json.k"])
    assert _statuses(entries) == {
        _TYPED: "UNKNOWN", "$.nested.k": "KEEP", "$.nested": "KEEP", "$.separate::json.k": "PRUNE",
    }
    assert entries[_TYPED]["evidence"][0]["path"] == "$.nested.k"


def test_cte_passthrough_preserves_the_reparse_boundary():
    sql = """
    WITH base AS (SELECT get_json_object(e.payload,'$.nested') AS packed FROM db.events e),
      relay AS (SELECT b.packed FROM base b)
    SELECT get_json_object(r.packed,'$.k') FROM relay r
    """
    entries = _analyze(sql, [_TYPED, "$.nested.k", "$.separate"])
    assert _statuses(entries) == {_TYPED: "KEEP", "$.nested.k": "KEEP", "$.separate": "PRUNE"}
    assert entries[_TYPED]["evidence"][0]["path"] == _TYPED


@pytest.mark.parametrize("carrier", [
    "redact(get_json_object(e.payload,'$.nested'))",
    "CAST(get_json_object(e.payload,'$.nested') AS STRING)",
    "SPLIT(get_json_object(e.payload,'$.nested'),',')[0]",
])
def test_unproven_transformations_do_not_publish_an_exact_typed_path(carrier):
    sql = f"SELECT get_json_object({carrier},'$.k') FROM db.events e"
    assert _TYPED not in _analyze(sql)
    entries = _analyze(sql, [_TYPED])
    assert all(e["path"] != _TYPED for e in entries[_TYPED]["evidence"])
    assert entries[_TYPED]["status"] != "PRUNE"


def test_typed_array_index_deletion_does_not_shift_the_read_index():
    sql = _NESTED.replace("'$.k'", "'$.a[1]'")
    entries = _analyze(sql, ["$.nested::json.a[0]", "$.nested::json.a[1]", "$.separate"])
    assert _statuses(entries) == {
        "$.nested::json.a[0]": "KEEP", "$.nested::json.a[1]": "KEEP", "$.separate": "PRUNE",
    }
    assert entries["$.nested::json.a[0]"]["evidence"][0]["path"] == "$.nested::json.a[1]"


def test_chained_text_extractions_preserve_each_reparse():
    sql = _NESTED.replace("get_json_object(e.payload,'$.nested')",
                          "get_json_object(get_json_object(e.payload,'$.nested'),'$.inner')")
    typed = "$.nested::json.inner::json.k"
    entries = _analyze(sql, [typed, "$.nested::json.inner.k", "$.separate"])
    assert _statuses(entries) == {typed: "KEEP", "$.nested::json.inner.k": "UNKNOWN", "$.separate": "PRUNE"}
    assert entries[typed]["evidence"][0]["path"] == typed


def test_terminal_reparse_marker_is_not_a_deletion_target():
    assert _statuses(_analyze(_DIRECT, ["$.separate::json"])) == {"$.separate::json": "UNKNOWN"}


def test_explicit_function_override_cannot_create_verified_reparse_evidence():
    sql = "CREATE TEMPORARY FUNCTION get_json_object AS 'sample.Opaque'; " + _NESTED
    assert _TYPED not in _analyze(sql)
    entries = _analyze(sql, [_TYPED])
    assert entries[_TYPED]["status"] == "UNKNOWN"
    assert all(e["path"] != _TYPED for e in entries[_TYPED]["evidence"])


@pytest.mark.parametrize("sql", [
    ("SELECT get_json_object(CASE WHEN t.flag THEN get_json_object(t.payload,'$.nested') "
     "ELSE 1 END,'$.k') FROM db.events t"),
    ("SELECT get_json_object(CASE WHEN t.flag THEN get_json_object(t.payload,'$.nested') "
     "ELSE \"maybe_identifier\" END,'$.k') FROM db.events t"),
    ("WITH x AS (SELECT get_json_object(t.payload,'$.nested') p FROM db.events t UNION ALL "
     "SELECT 1) SELECT get_json_object(p,'$.k') FROM x"),
])
def test_unverified_common_type_conversion_does_not_publish_reparse_evidence(sql):
    assert _TYPED not in _analyze(sql)
    entries = _analyze(sql, [_TYPED, "$.nested::json.other", "$.separate"])
    assert _statuses(entries) == {
        _TYPED: "UNKNOWN", "$.nested::json.other": "UNKNOWN", "$.separate": "PRUNE",
    }
    assert entries[_TYPED]["evidence"][0]["path"] == "$.nested"


@pytest.mark.parametrize("sql", [
    ("SELECT get_json_object(CASE WHEN t.flag THEN get_json_object(t.payload,'$.nested') "
     "ELSE '{}' END,'$.k') FROM db.events t"),
    ("WITH x AS (SELECT get_json_object(t.payload,'$.nested') p FROM db.events t UNION ALL "
     "SELECT '{}') SELECT get_json_object(p,'$.k') FROM x"),
    ("WITH x AS (SELECT get_json_object(t.payload,'$.nested') p FROM db.events t UNION ALL "
     "SELECT get_json_object(u.other,'$.nested') p FROM db.more u) "
     "SELECT get_json_object(p,'$.k') FROM x"),
])
def test_verified_text_branches_preserve_reparse_evidence(sql):
    entries = _analyze(sql, [_TYPED, "$.separate"])
    assert _statuses(entries) == {_TYPED: "KEEP", "$.separate": "PRUNE"}
    assert entries[_TYPED]["evidence"][0]["path"] == _TYPED


def test_sibling_fields_remain_disjoint_across_representation_boundaries():
    assert _statuses(_analyze(_NESTED, ["$.nested.other"])) == {"$.nested.other": "PRUNE"}
    assert _statuses(_analyze(_DIRECT, ["$.nested::json.other"])) == {"$.nested::json.other": "PRUNE"}


def test_array_index_shift_still_overlaps_when_only_the_candidate_has_a_parse_hop():
    sql = _DIRECT.replace("nested.k", "nested.a[1]")
    entries = _analyze(sql, ["$.nested::json.a[0]", "$.nested::json.a[2]"])
    assert _statuses(entries) == {"$.nested::json.a[0]": "UNKNOWN", "$.nested::json.a[2]": "PRUNE"}
    assert entries["$.nested::json.a[0]"]["evidence"][0]["path"] == "$.nested.a[1]"


def test_hive_implicit_projection_can_supply_the_reparsed_array_member():
    # Hive 3.1.3 UDFJson: {"groups":[{"id":{"key":1},"peer":2}]}
    # yields 1 below, deleting groups[0].id yields NULL; deleting peer
    # still yields 1. The output index is not an original physical index.
    sql = ("SELECT get_json_object(get_json_object(e.payload,'$.groups.id'),'$[0].key') "
           "FROM db.events e")
    affected, sibling, unrelated = "$.groups[0].id", "$.groups[0].peer", "$.outside"
    paths = [affected, sibling, unrelated]
    hive = _analyze(sql, paths, dialect="hive")
    assert _statuses(hive) == {affected: "UNKNOWN", sibling: "PRUNE", unrelated: "PRUNE"}
    assert hive[affected]["evidence"][0]["path"] == "$.groups.id::json[0].key"
    assert _statuses(_analyze(sql, paths, dialect="spark")) == dict.fromkeys(paths, "PRUNE")


def test_hive_earlier_physical_elements_can_shift_the_reparsed_index_through_cte():
    sql = ("WITH picked AS (SELECT get_json_object(e.payload,'$.groups.id') AS carrier FROM db.events e) "
           "SELECT get_json_object(p.carrier,'$[1].key') FROM picked p")
    paths = ["$.groups[0]", "$.groups[0].id", "$.groups[0].peer", "$.outside"]
    assert _statuses(_analyze(sql, paths, dialect="hive")) == {
        "$.groups[0]": "UNKNOWN", "$.groups[0].id": "UNKNOWN",
        "$.groups[0].peer": "PRUNE", "$.outside": "PRUNE",
    }


@pytest.mark.parametrize("consumer", ["{}", "opaque_udf({})"])
def test_hive_native_member_projection_keeps_direct_and_opaque_input_uncertain(consumer):
    # The native Hive lookup returns [{"key":1}] before removing groups[0].id
    # and NULL after, even without a second JSON reader in the SQL.
    read = consumer.format("get_json_object(e.payload,'$.groups.id')")
    sql = f"SELECT {read} FROM db.events e"
    affected, sibling, unrelated = "$.groups[0].id", "$.groups[0].peer", "$.outside"
    paths = [affected, sibling, unrelated]
    hive = _analyze(sql, paths, dialect="hive")
    assert _statuses(hive) == {affected: "UNKNOWN", sibling: "PRUNE", unrelated: "PRUNE"}
    assert hive[affected]["evidence"][0]["path"] == "$.groups.id"
    assert _statuses(_analyze(sql, paths, dialect="spark")) == dict.fromkeys(paths, "PRUNE")


@pytest.mark.parametrize(("query", "observed"), [
    ("get_json_object(get_json_object(e.payload,'$.encoded'),'$.groups.id')",
     "$.encoded::json.groups.id"),
    ("get_json_object(get_json_object(get_json_object(e.payload,'$.encoded'),'$.groups.id'),'$[0].key')",
     "$.encoded::json.groups.id::json[0].key"),
])
def test_hive_array_projection_after_reparse_keeps_encoded_contributor_uncertain(query, observed):
    # Hive 3.1.3, encoded = '{"groups":[{"id":{"key":1},"peer":2}]}':
    # removing id changes the projection/result to NULL, removing peer doesn't.
    sql = f"SELECT {query} FROM db.events e"
    affected = "$.encoded::json.groups[0].id"
    sibling = "$.encoded::json.groups[0].peer"
    paths = [affected, sibling, "$.outside"]
    hive = _analyze(sql, paths, dialect="hive")
    assert _statuses(hive) == {affected: "UNKNOWN", sibling: "PRUNE", "$.outside": "PRUNE"}
    assert hive[affected]["evidence"][0]["path"] == observed
    assert _statuses(_analyze(sql, paths, dialect="spark")) == dict.fromkeys(paths, "PRUNE")


def test_hive_later_projection_segments_require_the_same_full_typed_prefix():
    wrapped = "get_json_object(e.payload,'$.wrappers[1]')"
    decoded = f"get_json_object({wrapped},'$.encoded')"
    projected = f"get_json_object({decoded},'$.groups.id')"
    sql = f"SELECT get_json_object({projected},'$[1].key') FROM db.events e"
    prefix = "$.wrappers[1]::json.encoded::json.groups"
    shifted = f"{prefix}[0]"
    affected = f"{shifted}.id"
    sibling = f"{shifted}.peer"
    different_prefix = "$.wrappers[0]::json.encoded::json.groups[0].id"
    paths = [shifted, affected, sibling, different_prefix, "$.outside"]
    assert _statuses(_analyze(sql, paths, dialect="hive")) == {
        shifted: "UNKNOWN", affected: "UNKNOWN", sibling: "PRUNE",
        different_prefix: "PRUNE", "$.outside": "PRUNE",
    }


@pytest.mark.parametrize("inner, candidate", [
    ("get_json_object(e.payload,'$.groups.id')", "$.groups[0].id"),
    ("get_json_object(get_json_object(e.payload,'$.encoded'),'$.groups.id')",
     "$.encoded::json.groups[0].id"),
])
def test_hive_named_root_cannot_read_the_implicit_array_from_an_earlier_segment(inner, candidate):
    sql = f"SELECT get_json_object({inner},'$.key') FROM db.events e"
    assert _statuses(_analyze(sql, [candidate, "$.outside"], dialect="hive")) == {
        candidate: "PRUNE", "$.outside": "PRUNE",
    }


@pytest.mark.parametrize("tail", ["", ",'$[0].key'"])
def test_hive_native_object_can_feed_projected_array_after_extraction_to_text(tail):
    # Hive 3.1.3 accepts encoded as a native object as well as JSON
    # string text. Its extraction still serializes the object for the
    # next lookup, so a plain physical path can affect that projection.
    read = "get_json_object(get_json_object(e.payload,'$.encoded'),'$.groups.id')"
    if tail:
        read = f"get_json_object({read}{tail})"
    sql = f"SELECT {read} FROM db.events e"
    plain = "$.encoded.groups[0].id"
    typed = "$.encoded::json.groups[0].id"
    siblings = ["$.encoded.groups[0].peer", "$.encoded::json.groups[0].peer", "$.outside"]
    paths = [plain, typed, *siblings]
    hive = _analyze(sql, paths, dialect="hive")
    assert _statuses(hive) == {plain: "UNKNOWN", typed: "UNKNOWN", **dict.fromkeys(siblings, "PRUNE")}
    assert hive[plain]["evidence"] == hive[typed]["evidence"]
    assert _statuses(_analyze(sql, paths, dialect="spark")) == dict.fromkeys(paths, "PRUNE")


def test_hive_mixed_representation_alignment_cannot_cross_a_different_physical_prefix():
    wrapped = "get_json_object(e.payload,'$.wrappers[1]')"
    decoded = f"get_json_object({wrapped},'$.encoded')"
    projected = f"get_json_object({decoded},'$.groups.id')"
    sql = f"SELECT get_json_object({projected},'$[1].key') FROM db.events e"
    possible = [
        "$.wrappers[1].encoded.groups[0].id",
        "$.wrappers[1]::json.encoded.groups[0].id",
        "$.wrappers[1].encoded::json.groups[0].id",
        "$.wrappers[1].encoded.groups[0]",
    ]
    unrelated = [
        "$.wrappers[0].encoded.groups[0].id",
        "$.wrappers[0]::json.encoded.groups[0].id",
        "$.wrappers[1]::json.other.groups[0].id",
        "$.wrappers[1].encoded.groups[0].peer",
        "$.outside",
    ]
    assert _statuses(_analyze(sql, [*possible, *unrelated], dialect="hive")) == {
        **dict.fromkeys(possible, "UNKNOWN"), **dict.fromkeys(unrelated, "PRUNE"),
    }


def test_hive_ordinary_candidate_preserves_the_named_root_array_exclusion():
    projection = "get_json_object(get_json_object(e.payload,'$.encoded'),'$.groups.id')"
    sql = f"SELECT get_json_object({projection},'$.key') FROM db.events e"
    paths = ["$.encoded.groups[0].id", "$.encoded::json.groups[0].id", "$.outside"]
    assert _statuses(_analyze(sql, paths, dialect="hive")) == dict.fromkeys(paths, "PRUNE")
