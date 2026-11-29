"""Branch-local demand guards; the alternate UNION reading must stay live."""

import pytest

from app.services.subfield_pruning import assess_pruning


_SHOW = """SELECT 'show' AS event_type,
    get_json_object(s.payload, '$.tab_name') AS tab_name,
    get_json_object(s.payload, '$.button_name') AS button_name,
    get_json_object(s.payload, '$.card_type') AS card_type
  FROM demo.exposures s"""
_CLK = """SELECT 'clk' AS other_tag,
    get_json_object(c.payload, '$.tab_name') AS other_tab,
    get_json_object(c.payload, '$.button_name') AS other_button,
    get_json_object(c.payload, '$.card_type') AS other_card
  FROM demo.clicks c"""
_SELECT = """SELECT sum(if(u.event_type = 'clk' AND u.tab_name = 'service', 1, 0)),
     sum(if(u.event_type = 'clk' AND u.button_name IS NOT NULL, 1, 0)),
     sum(if(u.event_type = 'show' AND u.card_type = '10', 1, 0))
  FROM events u"""
_KEYS = ("$.tab_name", "$.button_name", "$.card_type")


def assessment(body=_SELECT, *, first=_SHOW, second=_CLK, operator="UNION ALL", dialect="spark"):
    query = f"WITH events AS ({first}\n{operator}\n{second})\n{body}"
    targets = [{"source": f"demo.{name}", "column": "payload", "paths": list(_KEYS)}
               for name in ("exposures", "clicks")]
    result = assess_pruning(query, dialect, targets, {}, {}, [])
    return {(r["source"].rsplit(".", 1)[-1], r["path"]): r["status"]
            for r in result["entries"]}


@pytest.mark.parametrize("dialect", ("hive", "spark"))
def test_literal_tags_limit_each_conditional_aggregate_to_its_reachable_union_branch(dialect):
    assert assessment(dialect=dialect) == {
        ("exposures", "$.tab_name"): "PRUNE",
        ("exposures", "$.button_name"): "PRUNE",
        ("exposures", "$.card_type"): "KEEP",
        ("clicks", "$.tab_name"): "KEEP",
        ("clicks", "$.button_name"): "KEEP",
        ("clicks", "$.card_type"): "PRUNE",
    }


def test_searched_case_branch_guard_can_remove_an_unreachable_json_read():
    result = assessment("SELECT CASE WHEN 'clk' = u.event_type THEN u.tab_name ELSE '' END FROM events u")
    assert result["exposures", "$.tab_name"] == "PRUNE"
    assert result["clicks", "$.tab_name"] == "KEEP"


@pytest.mark.parametrize("suffix", (" WHERE u.tab_name IS NOT NULL", " GROUP BY u.tab_name"))
def test_an_independent_row_control_still_reads_field(suffix):
    result = assessment(_SELECT + suffix)
    assert result["exposures", "$.tab_name"] == "KEEP"
    assert result["exposures", "$.button_name"] == "PRUNE"


def test_an_independent_output_still_reads_field():
    result = assessment(_SELECT.replace("  FROM", ", max(u.tab_name)\n  FROM"))
    assert result["exposures", "$.tab_name"] == "KEEP"
    assert result["exposures", "$.button_name"] == "PRUNE"


@pytest.mark.parametrize(("body", "first", "second", "operator"), [
    (_SELECT, _SHOW, _CLK.replace("'clk' AS other_tag", "c.actual_type AS other_tag"), "UNION ALL"),
    (_SELECT, _SHOW, _CLK.replace("demo.clicks", "demo.exposures"), "UNION ALL"),
    (_SELECT, _SHOW, _CLK, "UNION DISTINCT"),
    (_SELECT, _SHOW, _CLK.replace("get_json_object(c.payload, '$.tab_name')",
                                  "CAST(get_json_object(c.payload, '$.tab_name') AS BIGINT)"),
     "UNION ALL"),
    (_SELECT, _SHOW.replace("get_json_object(s.payload, '$.tab_name')",
                           "unsafe_cast(get_json_object(s.payload, '$.tab_name'))"), _CLK, "UNION ALL"),
    (_SELECT.replace("u.event_type = 'clk' AND u.tab_name", "u.event_type = 'clk' OR u.tab_name"),
     _SHOW, _CLK, "UNION ALL"),
    (_SELECT.replace("u.event_type = 'clk' AND u.tab_name", "d.event_type = 'clk' AND u.tab_name") +
     " CROSS JOIN demo.labels d", _SHOW, _CLK, "UNION ALL"),
])
def test_cannot_prune_when_literal_provenance_or_no_value_observation_is_not_proven(body, first, second, operator):
    result = assessment(body, first=first, second=second, operator=operator)
    assert result["exposures", "$.tab_name"] != "PRUNE"


@pytest.mark.parametrize("second_alias", ("A", '`a"`'))
def test_distinct_relation_aliases_are_not_a_shared_tag_guard(second_alias):
    result = assessment(
        f"SELECT IF(a.event_type='clk', {second_alias}.tab_name, '') "
        f"FROM demo.labels a CROSS JOIN events {second_alias}"
    )
    assert result["exposures", "$.tab_name"] != "PRUNE"


def test_quoted_output_name_is_not_confused_with_a_different_ordinal():
    first = _SHOW.replace("AS tab_name", 'AS `tab_name"`').replace("AS button_name", "AS tab_name")
    result = assessment('SELECT IF(u.event_type=\'clk\', u.`tab_name"`, \'\') FROM events u', first=first)
    assert result["clicks", "$.tab_name"] == "KEEP"


def test_generator_output_width_is_not_ast_select_list_width():
    first = """SELECT get_json_object(s.payload,'$.tab_name') AS v, 'prefix' AS p,
        'show' AS gate, inline(array(named_struct('x','a','y','b'))) AS (a,b)
        FROM demo.exposures s"""
    second = """SELECT get_json_object(c.payload,'$.tab_name') AS v,
        inline(array(named_struct('x','prefix','y','show'))) AS (i,j),
        'clk' AS gate, 'tail' AS spare FROM demo.clicks c"""
    result = assessment("SELECT IF(u.gate='show',u.v,'') FROM events u", first=first, second=second)
    assert result["clicks", "$.tab_name"] != "PRUNE"
