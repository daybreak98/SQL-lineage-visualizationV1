from app.services.subfield_pruning import assess_pruning


def _classify(value, paths):
    target = {"source": "db.events", "column": "payload", "paths": paths}
    result = assess_pruning(f"SELECT {value} FROM db.events", "spark", [target], {}, {}, [])
    return {entry["path"]: entry["status"] for entry in result["entries"]}


def test_array_wildcard_reads_only_selected_member_inside_elements():
    assert _classify(
        "get_json_object(payload, '$.items[*].id')",
        ["$.items", "$.items[9]", "$.items[9].id", "$.items[9].comment", "$.other"],
    ) == {"$.items": "KEEP", "$.items[9]": "KEEP", "$.items[9].id": "KEEP",
          "$.items[9].comment": "PRUNE", "$.other": "PRUNE"}


def test_unmodeled_recursive_descent_is_localized_to_static_prefix():
    assert _classify(
        "get_json_object(payload, '$.items..id')",
        ["$.items", "$.items[0].descendant.id", "$.other"],
    ) == {"$.items": "UNKNOWN", "$.items[0].descendant.id": "UNKNOWN", "$.other": "PRUNE"}


def test_second_extraction_from_wildcard_result_is_not_a_source_index():
    assert _classify(
        "get_json_object(get_json_object(payload, '$.items[*].child'), '$[0].id')",
        ["$.items[0].child.id", "$.items[9].child.id", "$.other"],
    ) == {"$.items[0].child.id": "UNKNOWN", "$.items[9].child.id": "UNKNOWN", "$.other": "PRUNE"}


def test_serialization_does_not_assume_a_preserved_json_output_shape():
    assert _classify(
        "get_json_object(to_json(from_json(get_json_object(payload, '$.obj'), 'id INT')), '$.id')",
        ["$.obj.id", "$.obj.optional", "$.other"],
    ) == {"$.obj.id": "UNKNOWN", "$.obj.optional": "UNKNOWN", "$.other": "PRUNE"}
