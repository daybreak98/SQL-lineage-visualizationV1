"""Emit locally verifiable column consumers. No SQL or UDF is executed."""

from collections import defaultdict
import re

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope

from app.services.subfield import analyze_subfields
from scan_sql import direct_sources


_DEFAULT_REBOUND = re.compile(r"\b(?:FUNCTION|MACRO)\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:[\w`\"]+\.)*[`\"]?(?:NVL|COALESCE)\b", re.I)
_NATIVE_KINDS = {"WHOLE_VALUE_READ": "whole_usage", "WHOLE_OUTPUT": "whole_output",
                 "ROOT_NULL_TEST": "null_test", "ROOT_GAP": "root_gap"}


def _schema_columns(schemas, table):
    """Only trust a caller-supplied, versioned table column declaration."""
    spec = (schemas or {}).get(table)
    if not isinstance(spec, dict) or spec.get("complete") is not True:
        return set()
    for key, fallback in (("version", "local"), ("evidence", "--schema")):
        value = spec.get(key)
        if not isinstance(value, str) or not value.strip() or value.strip() == fallback:
            return set()
    columns = spec.get("columns")
    if not isinstance(columns, list) or not all(isinstance(c, str) and c.strip() for c in columns):
        return set()
    if len({c.casefold() for c in columns}) != len(columns):
        return set()
    return set(columns)


def _bare(node):
    while isinstance(node, (exp.Alias, exp.Paren)):
        node = node.this
    return node


def _local_root(trees):
    statements = [tree for tree in trees if isinstance(tree, (exp.Query, exp.Insert))
                  or (isinstance(tree, exp.Create) and isinstance(tree.expression, exp.Query))]
    if len(statements) != 1:
        return None, None
    statement = statements[0]
    query = statement.expression if isinstance(statement, (exp.Insert, exp.Create)) else statement
    return statement, query if type(query) is exp.Select else None


def column_facts(sql, dialect, table, schemas=None, *, analysis=None, trees=None, native=None):
    """Collect consumption modes, independently of JSON type or per-key verdicts.

    Optional precomputed analysis/trees must come from this exact SQL/dialect/schema.
    Without them the corresponding parser is called once, irrespective of column count.
    """
    declared = _schema_columns(schemas, table)
    seen = set()
    facts = []
    warnings = []
    result = {"facts": facts, "known_columns": [], "bound_columns": [], "warnings": warnings}
    lines = sql.splitlines()
    native = native or {}
    if analysis is None:
        analysis = analyze_subfields(sql, dialect, schemas)
    uses = analysis.get("uses", [])
    mappings = analysis.get("mappings", [])
    # Include bindings outside SELECT (in particular WHERE and ON).
    for row in uses + [item for mapping in mappings for item in mapping.get("inputs", [])]:
        name = row.get("column")
        if row.get("source") == table and isinstance(name, str) and name:
            seen.add(name)
    result["bound_columns"] = sorted(seen)
    result["known_columns"] = sorted(declared | seen)

    def append_native():
        classified = {(row["column"], row["line"]) for row in facts
                      if row["kind"] in ("whole_output", "whole_with_default")}
        local = {(row["column"], row["line"], row["kind"]) for row in facts}
        recorded = set()
        for column, items in native.items():
            for item in items:
                kind, line = _NATIVE_KINDS.get(item.get("kind")), item.get("line")
                identity = (column, line, kind, item.get("reason"))
                if kind is None or (column, line, kind) in local or identity in recorded:
                    continue
                if kind in ("whole_usage", "whole_output") and item["status"] != "KEEP":
                    continue
                # A single line can also filter and sort on the projected
                # column. Only the projection itself duplicates a local fact.
                if (kind in ("whole_usage", "whole_output") and item.get("reason") == "final_projection"
                        and (column, line) in classified):
                    continue
                snippet = lines[line - 1].strip() if isinstance(line, int) and 0 < line <= len(lines) else None
                facts.append({"source": table, "column": column, "kind": kind, "line": line,
                              "sql": snippet, "reason": item["reason"], "evidence_from": "observed.json"})
                recorded.add(identity)

    for argument in analysis.get("opaque_call_arguments", []):
        source = argument.get("source") or {}
        span = argument.get("call_span") or {}
        if (argument.get("source_binding_status") == "SQL_NAMED_RELATION_COLUMN"
                and source.get("path") == "$" and source.get("source") == table):
            pos = argument["argument_position"]
            facts.append({"source": table, "column": source["column"], "kind": "opaque",
                          "line": pos["line"], "start": pos["start"], "end": pos["end"],
                          "sql": sql[span["start"]:span["end"]], "function": argument["callee"],
                          "call_span": span})
    if not analysis.get("coverage", {}).get("parsed"):
        warnings.append("原文未完整解析，列级消费方式待复核。")
        append_native()
        return result
    try:
        if trees is None:
            trees = sqlglot.parse(sql, read=dialect)
    except (SqlglotError, RecursionError):
        warnings.append("列级消费位置未能按原始 SQL 解析。")
        append_native()
        return result
    statement, root = _local_root(trees)
    if root is None:
        append_native()
        return result

    # Bind each token to its own engine occurrence, retaining *all* relations
    # for ambiguity detection (including relations other than the target).
    carriers = defaultdict(set)
    for use in uses:
        if use.get("kind") == "WHOLE_RAW" and use.get("path") == "$":
            key = (use.get("position") or {}).get("start")
            if key is not None:
                carriers[key].add((use.get("source"), use.get("column")))
    raw_outputs = {
        row.get("slot"): row["inputs"][0]
        for row in mappings if row.get("root") and row.get("kind") == "WHOLE_RAW"
        and len(row.get("inputs", [])) == 1 and row["inputs"][0].get("path") == "$"
    }
    def add(kind, node, extra=None):
        if type(node) is not exp.Column or type(node.this) is not exp.Identifier:
            return
        position = node.this.meta
        start = position.get("start")
        end = position.get("end")
        line = position.get("line")
        identities = carriers.get(start, set())
        if len(identities) != 1 or start is None or end is None or not line:
            return
        relation, column = next(iter(identities))
        if relation != table or not column:
            return
        if extra is not None and (extra.get("source"), extra.get("column")) != (relation, column):
            return
        facts.append({"source": relation, "column": column, "kind": kind, "line": line,
                      "start": start, "end": end + 1, "sql": lines[line - 1].strip()})

    projected = {(column, item["line"]) for column, items in native.items() for item in items
                 if item["kind"] in ("WHOLE_OUTPUT", "WHOLE_VALUE_READ") and item["status"] == "KEEP"
                 and item["reason"] == "final_projection"}
    root_scope = next((scope for scope in traverse_scope(statement) if scope.expression is root), None) if projected else None
    allow_default = bool(projected) and not _DEFAULT_REBOUND.search(sql)
    for slot, item in enumerate(root.selects, 1):
        node = _bare(item)
        if type(node) is not exp.Column:
            continue
        if slot in raw_outputs:
            add("whole_output", node, extra=raw_outputs[slot])
            continue
        pos = node.this.meta
        for source, column, branches, has_default in direct_sources(
                root_scope, node.name, node.table, schemas, allow_default=allow_default):
            if source != table or (column, pos.get("line")) not in projected:
                continue
            facts.append({"source": source, "column": column,
                          "kind": "whole_with_default" if has_default else "whole_output", "line": pos["line"],
                          "start": pos["start"], "end": pos["end"] + 1, "sql": lines[pos["line"] - 1].strip(),
                          "output": item.alias_or_name, "slot": slot, "union_branch": branches,
                          "reason": "final_projection", "evidence_from": "observed.json"})
    for node in root.walk():
        if node.find_ancestor(exp.Select) is not root:
            continue
        if type(node) is exp.Is and type(node.expression) is exp.Null:
            add("null_test", _bare(node.this))
    append_native()
    return result
