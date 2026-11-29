from app.api.subfield_controller import SubfieldRequest, analyze_subfield_lineage


def _analyze(sql, *, dialect="spark", scope="1:2"):
    return analyze_subfield_lineage(SubfieldRequest(
        sql=sql, dialect=dialect,
        protected_outputs=[{"statement": 1, "scope": scope, "slot": 1}],
    ))


def test_create_view_reports_literal_key_but_does_not_guess_unverified_spark_concat():
    template = ("CREATE VIEW v AS WITH c AS (SELECT s.j FROM src s) "
                "SELECT get_json_object(c.j,{}) AS hit FROM c")
    literal_sql = template.format("'$.k'")
    literal = _analyze(literal_sql)
    path_tokens = [{"kind": "key", "value": "k"}]
    assert literal["unknowns"] == []
    [use] = [row for row in literal["uses"] if row["kind"] == "EXTRACT"]
    assert (use["source"], use["column"], use["path"], use["path_tokens"]) == (
        "src", "j", "$.k", path_tokens,
    )
    pos = use["json_path_position"]
    assert literal_sql[pos["start"]:pos["end"]] == "'$.k'"
    assert literal["review"]["path_demand_status"] == "OBSERVED"
    [demand] = literal["review"]["observed_path_demands"]["by_protected_output"]
    assert (demand["source"], demand["column"], demand["path_tokens"]) == (
        "src", "j", path_tokens,
    )

    # Spark syntax alone does not prove which CONCAT the session would execute.
    unresolved = _analyze(template.format("CONCAT('$.','k')"))
    [issue] = unresolved["unknowns"]
    assert issue["code"] == "UNSUPPORTED_JSON_PATH"
    assert not any(row["kind"] == "EXTRACT" for row in unresolved["uses"])
    [root] = [row for row in unresolved["mappings"] if row["root"]]
    assert root["kind"] == "UNKNOWN"
    assert root["inputs"] == [{"source": "src", "column": "j", "path": "$", "path_tokens": []}]
    assert unresolved["review"]["path_demand_status"] == "ANALYSIS_INCOMPLETE"
    assert unresolved["review"]["observed_path_demands"]["by_protected_output"] == []


def test_runtime_concat_and_opaque_calls_remain_unknown_without_losing_other_facts():
    result = _analyze(
        "SELECT get_json_object(s.j,concat('$.',s.key)) AS dynamic_key, "
        "get_json_object(s.j,concat('$.',:key)) AS param_key, "
        "get_json_object(s.j,path_udf('$.','k')) AS opaque_key, "
        "get_json_object(s.j,concat('$.','k[*]')) AS wildcard, "
        "get_json_object(s.j,'$.known') AS known FROM src s", scope="1:1",
    )
    assert [row["code"] for row in result["unknowns"]] == [
        "UNSUPPORTED_JSON_PATH", "UNSUPPORTED_JSON_PATH", "UNSUPPORTED_JSON_PATH",
        "UNKNOWN_FUNCTION", "UNSUPPORTED_JSON_PATH",
    ]
    assert [row["kind"] for row in result["mappings"]] == ["UNKNOWN"] * 4 + ["EXTRACT"]
    assert any(row["column"] == "key" and row["kind"] == "WHOLE_RAW" for row in result["uses"])
    assert [row["path"] for row in result["uses"] if row["kind"] == "EXTRACT"] == ["$.known"]
    assert result["review"]["path_demand_status"] == "ANALYSIS_INCOMPLETE"


def test_literal_concat_is_not_assumed_for_other_dialects_or_function_registration():
    sql = "SELECT get_json_object(s.j,concat('$.','k')) AS hit FROM src s"
    for result in (
        _analyze(sql, dialect="hive", scope="1:1"),
        _analyze("CREATE TEMPORARY FUNCTION concat AS 'example.Custom'; " + sql, scope="2:1"),
    ):
        assert any(row["code"] == "UNSUPPORTED_JSON_PATH" for row in result["unknowns"])
        assert not any(row["kind"] == "EXTRACT" for row in result["uses"])
