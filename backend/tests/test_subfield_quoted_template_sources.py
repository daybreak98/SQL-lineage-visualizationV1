"""A quoted unresolved relation is not evidence for removing JSON keys."""

import pytest

from app.services.subfield_pruning import assess_pruning


_QUOTE = chr(96)
_DOLLAR = chr(36)
_PROJECTION = ("SELECT get_json_object(a.payload,'$.used'), "
               "get_json_object(b.payload,'$.hidden') FROM db_us.events a CROSS JOIN ")
_TARGET = [{"source": "db_us.events", "column": "payload", "paths": ["$.used", "$.hidden", "$.unused"]}]


def result(sql, dialect):
    return {r["path"]: r["status"] for r in assess_pruning(sql, dialect, _TARGET, {}, {}, [])["entries"]}


@pytest.mark.parametrize("dialect", ("hive", "spark"))
@pytest.mark.parametrize("relation", (
    f"{_QUOTE}db_{_DOLLAR}{{region}}{_QUOTE}.events",
    f"{_QUOTE}db_{{{{region}}}}{_QUOTE}.events",
))
def test_possible_source_only_blocks_the_path_it_reads(dialect, relation):
    assert result(_PROJECTION + relation + " b", dialect) == {
        "$.used": "KEEP", "$.hidden": "UNKNOWN", "$.unused": "PRUNE",
    }


@pytest.mark.parametrize("dialect", ("hive", "spark"))
def test_proven_different_table_does_not_taint_the_target(dialect):
    relation = f"{_QUOTE}db_{_DOLLAR}{{region}}{_QUOTE}.events_history"
    assert result(_PROJECTION + relation + " b", dialect) == {
        "$.used": "KEEP", "$.hidden": "PRUNE", "$.unused": "PRUNE",
    }


@pytest.mark.parametrize("dialect", ("hive", "spark"))
def test_dynamic_source_used_for_output_or_filter_still_creates_its_own_gap(dialect):
    source = f"{_QUOTE}db_{_DOLLAR}{{region}}{_QUOTE}.events"
    status = result(f"SELECT get_json_object(a.payload,'$.used'), b.payload "
                    f"FROM db_us.events a CROSS JOIN {source} b", dialect)
    assert status == {"$.used": "KEEP", "$.hidden": "UNKNOWN", "$.unused": "UNKNOWN"}
    status = result(f"SELECT get_json_object(a.payload,'$.used') FROM db_us.events a "
                    f"JOIN {source} b ON get_json_object(b.payload,'$.hidden') = 'x'", dialect)
    assert status == {"$.used": "KEEP", "$.hidden": "UNKNOWN", "$.unused": "PRUNE"}


@pytest.mark.parametrize("dialect", ("hive", "spark"))
@pytest.mark.parametrize("relation", (
    f"db_us.{_QUOTE}{_DOLLAR}{{event_table}}{_QUOTE}",
    f"{_QUOTE}{_DOLLAR}{{source}}{_QUOTE}",
    f"{_QUOTE}db_{_DOLLAR}{{pick(region)}}{_QUOTE}.events",
    f"{_QUOTE}db_{{# label #}}{_QUOTE}.events",
    f"{_QUOTE}db_<#if cond>us</#if>{_QUOTE}.events",
    f"{_QUOTE}db_[=region]{_QUOTE}.events",
))
def test_unmodeled_template_relation_retains_broader_uncertainty(dialect, relation):
    assert result(_PROJECTION + relation + " b", dialect) == {
        "$.used": "KEEP", "$.hidden": "UNKNOWN", "$.unused": "UNKNOWN",
    }


@pytest.mark.parametrize("dialect", ("hive", "spark"))
def test_same_and_different_renderings_need_different_decisions(dialect):
    assert result(_PROJECTION + "db_us.events b", dialect)["$.hidden"] == "KEEP"
    assert result(_PROJECTION + "db_eu.events b", dialect)["$.hidden"] == "PRUNE"


@pytest.mark.parametrize("dialect", ("hive", "spark"))
def test_ordinary_date_parameter_and_known_quoted_source_remain_reviewable(dialect):
    sql = (f"SELECT get_json_object(a.payload,'$.used') FROM {_QUOTE}db_us.events{_QUOTE} a "
           "WHERE a.dt='{{ ds_nodash }}'")
    assert result(sql, dialect) == {"$.used": "KEEP", "$.hidden": "PRUNE", "$.unused": "PRUNE"}


@pytest.mark.parametrize("dialect", ("hive", "spark"))
def test_a_possible_source_alone_is_not_a_confirmed_target_binding(dialect):
    sql = (f"SELECT get_json_object(b.payload,'$.hidden') "
           f"FROM {_QUOTE}db_{_DOLLAR}{{region}}{_QUOTE}.events b")
    assert set(result(sql, dialect).values()) == {"UNKNOWN"}


@pytest.mark.parametrize("dialect", ("hive", "spark"))
def test_localized_namespace_gap_survives_cte_and_write_wrapping(dialect):
    source = f"{_QUOTE}db_{_DOLLAR}{{region}}{_QUOTE}.events"
    sql = (
        f"WITH q AS (SELECT payload FROM {source}) INSERT OVERWRITE TABLE db_us.sink "
        "SELECT get_json_object(a.payload,'$.used'), get_json_object(b.payload,'$.hidden') "
        "FROM db_us.events a CROSS JOIN q b"
    )
    assert result(sql, dialect) == {"$.used": "KEEP", "$.hidden": "UNKNOWN", "$.unused": "PRUNE"}
