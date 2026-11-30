import pytest
from fastapi.testclient import TestClient

from app.main import app


def analyze(sql, dialect="spark", **inputs):
    with TestClient(app) as client:
        response = client.post("/api/sql/subfield-lineage", json={"sql": sql, "dialect": dialect, **inputs})
    assert response.status_code == 200, response.text
    return response.json()


def source_text(sql, position):
    return sql[position["start"]:position["end"]]


def output(facts, name):
    return next(row for row in facts["mappings"] if row["root"] and row["output"] == name)


MACRO = "CREATE TEMPORARY MACRO pick(doc STRING) get_json_object(doc, '$.k');\n"
CALL = "SELECT pick(e.payload) AS picked FROM db.events e"


def test_fixed_json_macro_preserves_definition_call_source_and_output():
    sql = MACRO + CALL
    facts = analyze(sql)
    extracts = [use for use in facts["uses"] if use["kind"] == "EXTRACT"]
    assert len(extracts) == 1, facts["unknowns"]
    read = extracts[0]
    assert facts["coverage"]["parsed"]
    assert (read["source"], read["column"], read["path"]) == ("db.events", "payload", "$.k")
    macro = read["macro"]
    assert macro["definition"]["statement"] == 1
    assert source_text(sql, macro["definition"]["position"]) == "get_json_object"
    assert macro["call"]["statement"] == 2
    assert source_text(sql, macro["call"]["position"]) == "pick"
    assert source_text(sql, read["json_path_position"]) == "'$.k'"
    assert {row["path"] for row in output(facts, "picked")["inputs"]} == {"$.k"}


def test_redefined_macro_does_not_claim_an_exact_read():
    facts = analyze(MACRO + MACRO.replace("$.k", "$.new") + CALL)
    assert not any(read["kind"] == "EXTRACT" for read in facts["uses"])
    assert "MACRO_REDEFINITION" in {gap["code"] for gap in facts["unknowns"]}


def test_hive_macro_binds_each_fixed_read_to_its_own_argument():
    # Reduced from the DS shape: two STRINGs, ARRAY<MAP<...>>, scalar body, and INSERT caller.
    sql = (
        "CREATE TEMPORARY MACRO pick(first_doc STRING, second_doc STRING, alternatives ARRAY<MAP<STRING,STRING>>) "
        "CASE WHEN size(alternatives)>0 THEN get_json_object(second_doc, '$.b') "
        "ELSE get_json_object(first_doc, '$.a') END;\n"
        "INSERT OVERWRITE TABLE db.out SELECT pick(e.left_doc, e.right_doc, e.options) AS picked FROM db.events e"
    )
    facts = analyze(sql, "hive")
    extracts = [read for read in facts["uses"] if read["kind"] == "EXTRACT"]
    assert {(read["source"], read["column"], read["path"], read["macro"]["parameter_slot"])
            for read in extracts} == {("db.events", "left_doc", "$.a", 1), ("db.events", "right_doc", "$.b", 2)}
    for read in extracts:
        assert source_text(sql, read["macro"]["call"]["position"]) == "pick"
        assert source_text(sql, read["json_path_position"]) == "'" + read["path"] + "'"
    assert facts["coverage"]["parsed"]
    assert {(row["column"], row["path"]) for row in output(facts, "picked")["inputs"]} == {
        ("left_doc", "$.a"), ("right_doc", "$.b"), ("options", "$")}


def test_macro_does_not_treat_a_collection_formal_as_a_json_string():
    facts = analyze(
        "CREATE TEMPORARY MACRO pick(doc ARRAY<MAP<STRING,STRING>>) get_json_object(doc, '$.k');\n" + CALL,
        "hive",
    )
    assert not any(row["kind"] == "EXTRACT" for row in facts["uses"])
    assert "UNSUPPORTED_MACRO_DEFINITION" in {gap["code"] for gap in facts["unknowns"]}


OPAQUE_MACRO = (
    "CREATE TEMPORARY MACRO pick(first_doc STRING, second_doc STRING, fallback_doc STRING) "
    'unknown_udf(if(get_json_object(second_doc,"$.tag")!=\'\', '
    "get_json_object(get_json_object(second_doc,'$.parcel'),'$.key'), fallback_doc));\n"
    "SELECT pick(e.left_doc, e.right_doc, e.fallback_doc) AS picked FROM db.events e"
)


def test_hive_macro_records_the_bound_reads_before_an_unknown_function():
    facts = analyze(OPAQUE_MACRO, "hive")
    reads = [row for row in facts["uses"] if row["kind"] == "EXTRACT"]
    paths = {"$.tag": '"$.tag"', "$.parcel": "'$.parcel'", "$.parcel::json.key": "'$.key'"}
    assert {read["path"] for read in reads} == paths.keys()
    for read in reads:
        assert (read["source"], read["column"], read["macro"]["parameter_slot"]) == ("db.events", "right_doc", 2)
        assert source_text(OPAQUE_MACRO, read["macro"]["definition"]["position"]) == "get_json_object"
        assert source_text(OPAQUE_MACRO, read["macro"]["call"]["position"]) == "pick"
        assert source_text(OPAQUE_MACRO, read["json_path_position"]) == paths[read["path"]]
    assert output(facts, "picked")["kind"] == "UNKNOWN"
    assert "UNKNOWN_FUNCTION" in {gap["code"] for gap in facts["unknowns"]}


def test_spark_macro_does_not_treat_hive_double_quotes_as_a_proven_path():
    facts = analyze(OPAQUE_MACRO, "spark")
    assert not any(read["kind"] == "EXTRACT" for read in facts["uses"])


def union_read(right):
    return (
        "SELECT get_json_object(x.p, '$.k') AS picked FROM ("
        "SELECT get_json_object(a.payload, '$.parcel') AS p FROM db.a a UNION ALL "
        f"SELECT {right} AS p FROM db.b b) x"
    )


@pytest.mark.parametrize("dialect", ["hive", "spark"])
def test_json_read_after_two_proven_text_arms_returns_both_origins(dialect):
    sql = union_read("get_json_object(b.payload, '$.parcel')")
    facts = analyze(sql, dialect)
    outer = [read for read in facts["uses"] if read["kind"] == "EXTRACT"
             and read["position"]["start"] == sql.index("get_json_object")]
    expected = {("db.a", "payload", "$.parcel::json.k"), ("db.b", "payload", "$.parcel::json.k")}
    assert {(read["source"], read["column"], read["path"]) for read in outer} == expected
    assert all(source_text(sql, read["json_path_position"]) == "'$.k'" for read in outer)
    assert {(row["source"], row["column"], row["path"]) for row in output(facts, "picked")["inputs"]} == expected
    assert not {"UNION_ALL_TYPE_COERCION_UNVERIFIED", "UNKNOWN_JSON_INPUT"} & {
        gap["code"] for gap in facts["unknowns"]}


def test_unproven_arm_type_does_not_treat_set_conversion_as_identity():
    facts = analyze(union_read("CAST(b.payload AS STRING)"), "hive")
    extracts = {(read["source"], read["path"]) for read in facts["uses"] if read["kind"] == "EXTRACT"}
    assert extracts == {("db.a", "$.parcel")}
    assert {"UNION_ALL_TYPE_COERCION_UNVERIFIED", "UNKNOWN_JSON_INPUT"} <= {
        gap["code"] for gap in facts["unknowns"]}


RAW_UNION = ("SELECT get_json_object(x.p,'$.k') AS picked "
             "FROM (SELECT p FROM db.a UNION ALL SELECT p FROM db.b) x")


def source_schema(datatype="STRING", **overrides):
    return {"columns": ["p"], "complete": True, "version": "snapshot-1", "evidence": "catalog snapshot",
            "column_types": {"p": datatype}, **overrides}


def physical_extracts(facts):
    return {(read["source"], read["column"], read["path"]) for read in facts["uses"]
            if read["kind"] == "EXTRACT"}


@pytest.mark.parametrize("dialect", ["hive", "spark"])
def test_raw_union_with_two_same_version_string_columns(dialect):
    facts = analyze(RAW_UNION, dialect, source_schemas={"db.a": source_schema(), "db.b": source_schema("string")},
                    pruning_targets=[{"source": "db.a", "column": "p", "paths": ["$.spare"]}],
                    require_complete_key_inventory=True)
    expected = {("db.a", "p", "$.k"), ("db.b", "p", "$.k")}
    assert physical_extracts(facts) == expected
    assert {(row["source"], row["column"], row["path"]) for row in output(facts, "picked")["inputs"]} == expected
    assert not {"UNION_ALL_TYPE_COERCION_UNVERIFIED", "UNKNOWN_JSON_INPUT"} & {
        gap["code"] for gap in facts["unknowns"]}
    assert not facts["pruning"]["targets"][0]["inventory_complete"]
    assert facts["pruning"]["entries"][0]["status"] == "UNKNOWN"
    assert "NO_KEY_INVENTORY" in facts["pruning"]["entries"][0]["gaps"]


@pytest.mark.parametrize("schemas", [
    None,
    {"db.a": source_schema(), "db.b": source_schema("BIGINT")},
    {"db.a": source_schema(), "db.b": source_schema(column_types=None)},
    {"db.a": source_schema(), "db.b": source_schema(version="snapshot-2")},
    {"db.a": source_schema(), "db.b": source_schema(evidence=" ")},
    {"db.a": source_schema(), "db.b": source_schema(column_types={"P": "STRING"})},
], ids=["no-metadata", "non-string", "missing-type", "different-snapshots", "no-evidence", "wrong-column-name"])
def test_raw_union_without_a_matching_type_receipt_stays_unknown(schemas):
    facts = analyze(RAW_UNION, "hive", source_schemas=schemas)
    assert not physical_extracts(facts)
    assert {"UNION_ALL_TYPE_COERCION_UNVERIFIED", "UNKNOWN_JSON_INPUT"} <= {
        gap["code"] for gap in facts["unknowns"]}
