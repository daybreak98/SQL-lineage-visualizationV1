"""Source-level candidates for the pinned Hive/Spark CLI; never assigns pruning states."""
import re
from collections import defaultdict
from bisect import bisect_right
from hashlib import sha256
from typing import NamedTuple, Optional

from sqlglot import Dialect, exp
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.tokens import TokenType

from app.services.subfield import analyze_subfields, has_generator_alias
from app.services.subfield_hive_path import written_path as hive_path
from app.services.subfield_spark_path import written_path as spark_path
from app.services.subfield_parser import parse_with_json_path_positions
from app.services.subfield_pruning import array_prefix, decode_candidate, decode_selector, opaque_path_sites, render_path
from app.services.subfield_result_demands import JSON_REPARSE, join_bindings, scope_inputs, split_part
from app.services.subfield_result_parser import spark_generator_contract

TEMPLATE = re.compile(r"[$#]\{[^}\r\n]*\}|\{\{[\s\S]*?\}\}|\{%[\s\S]*?%\}|[$#]\{|\{\{|\{%")
FUNCTIONS = {"get_json_object", "json_tuple"}
SORT_ROLES = {"ORDER", "SORT", "CLUSTER", "DISTRIBUTE"}
OTHER_JSON = {"from_json", "to_json", "json_query", "json_value", "json_map", "parse_json"}
SIMPLE_NAME = re.compile(r"^[\w]+$")


def _marker_rows(sql, tokens, tokenized):
    starts = [token.start for token in tokens]
    rows = []
    for match in TEMPLATE.finditer(sql):
        context = "sql"
        index = bisect_right(starts, match.start()) - 1
        if index >= 0 and tokens[index].end >= match.end() - 1:
            token = tokens[index]
            if token.token_type == TokenType.STRING:
                context = "string"
            elif token.token_type == TokenType.IDENTIFIER:
                context = "identifier"
        elif tokenized and (index < 0 or tokens[index].end < match.start()) and (
                index + 1 == len(tokens) or tokens[index + 1].start >= match.end()):
            context = "comment"
        rows.append({"text": match.group(), "start": match.start(), "end": match.end(),
                     "line": sql.count("\n", 0, match.start()) + 1, "context": context})
    return rows


def _call_tokens(tokens, index):
    """Get exact original call and top-level arguments, including nested expressions."""
    if index + 1 >= len(tokens) or tokens[index + 1].token_type != TokenType.L_PAREN:
        return None, []
    args, current, depth = [], [], 0
    for token in tokens[index + 2:]:
        kind = token.token_type
        if depth == 0 and kind == TokenType.R_PAREN:
            args.append(current)
            return token.end + 1, args
        if depth == 0 and kind == TokenType.COMMA:
            args.append(current)
            current = []
            continue
        if kind in (TokenType.L_PAREN, TokenType.L_BRACKET, TokenType.L_BRACE):
            depth += 1
        elif kind in (TokenType.R_PAREN, TokenType.R_BRACKET, TokenType.R_BRACE):
            depth -= 1
        current.append(token)
    return None, []


def _static_path(sql, tokens, function, dialect):
    if len(tokens) != 1 or tokens[0].token_type != TokenType.STRING:
        return None
    token = tokens[0]
    raw = sql[token.start:token.end + 1]
    if TEMPLATE.search(raw):
        return None
    if function == "json_tuple":
        if not (raw.startswith("'") and raw.endswith("'") and raw[1:-1] == token.text
                and "\\" not in raw and "\n" not in raw):
            return None
        return render_path((("key", token.text),))
    selectors, exact = (hive_path if dialect == "hive" else spark_path)(raw)
    path = render_path(selectors)
    return path if exact and path and decode_selector(path) == selectors else None


def _relation_name(table):
    names = [part.name for part in table.parts]
    return ".".join(names) if names and all(SIMPLE_NAME.fullmatch(name) for name in names) else None


class SourceBinding(NamedTuple):
    source: Optional[str]
    column: Optional[str]
    branches: tuple = ()
    has_default: bool = False


def _positional_union(scope):
    query = scope.expression
    if (type(query) is exp.Union and query.args.get("distinct") is False and not scope.outer_columns
            and not any(query.args.get(k) for k in ("by_name", "side", "kind", "on"))
            and len(scope.set_operation_scopes) == 2):
        return scope.set_operation_scopes
    return ()


def _output_names(scope):
    if scope.outer_columns:
        return None
    if type(scope.expression) is exp.Select:
        names = [p.alias_or_name for p in scope.expression.selects]
        if all(names) and not any(p.is_star or isinstance(p, exp.Aliases) or spark_generator_contract(p)
                                  for p in scope.expression.selects):
            return names
    if branches := _positional_union(scope):
        left, right = map(_output_names, branches)
        if left is not None and right is not None and len(left) == len(right):
            return left
    return None


def _relation_columns(relation, source, schemas):
    alias = relation.args.get("alias")
    if isinstance(relation, exp.Lateral) and isinstance(relation.this, exp.Anonymous) and alias:
        keys = relation.this.expressions[1:]
        names = alias.args.get("columns") or []
        if (relation.this.name.casefold()=="json_tuple" and len(keys)==len(names) and names
                and all(isinstance(n,exp.Identifier) for n in names)):
            return [n.name for n in names]
    if relation.args.get("pivots") or (alias and alias.args.get("columns")):
        return None
    if isinstance(source, exp.Table):
        spec = (schemas or {}).get(_relation_name(source))
        if isinstance(spec, dict) and spec.get("complete") is True:
            columns = spec.get("columns")
            if isinstance(columns, list) and all(isinstance(name, str) for name in columns):
                return columns
    elif isinstance(source, Scope):
        return _output_names(source)
    return None


def _projection_bindings(scope, slot, schemas, visited, branches, allow_default):
    if scopes := _positional_union(scope):
        bindings = []
        for branch, child in enumerate(scopes, 1):
            route = (*branches, branch)
            rows = _projection_bindings(child, slot, schemas, visited, route, allow_default)
            # Track an unresolved branch even when its sibling provides a read witness.
            bindings.extend(rows or [SourceBinding(None, None, route)])
        return tuple(bindings)
    projection = scope.expression.selects[slot]
    node = projection.this if isinstance(projection, exp.Alias) else projection
    has_default = (allow_default and type(node) is exp.Coalesce
                   and type(node.this) is exp.Column
                   and all(isinstance(arg, (exp.Literal, exp.Null)) for arg in node.expressions))
    if has_default:
        node = node.this
    if type(node) is not exp.Column or len(node.parts) > 2 or node.is_star:
        return ()
    bindings = direct_sources(scope, node.name, node.table, schemas, visited,
                              branches=branches, allow_default=allow_default)
    return tuple(SourceBinding(src, col, route, default or has_default)
                 for src, col, route, default in bindings)


def direct_sources(scope, column, qualifier, schemas, visited=frozenset(), *,
                   branches=(), allow_default=False, selected=None):
    """Trace named bare projections, preserving each positional UNION ALL branch."""
    if not scope or not column or TEMPLATE.search(column) or id(scope) in visited or len(visited) >= 32:
        return ()
    if isinstance(scope.expression, exp.Lateral) and scope.parent:
        prefix=scope.lateral_sources
        if qualifier in prefix or (not qualifier and len(prefix)==1):
            alias=qualifier or next(iter(prefix))
            return direct_sources(scope.parent,column,alias,schemas,visited | {id(scope)},
                                  branches=branches,allow_default=allow_default)
        return ()
    if set(scope.expression.args) & {"pivots", "match", "match_recognize"}:
        return ()
    if selected is None:
        selected = scope.selected_sources
    if qualifier:
        if qualifier not in selected:
            return ()
        key = qualifier
    elif scope.can_be_correlated or scope.lateral_sources:
        return ()
    elif len(selected) == 1:
        key = next(iter(selected))
    else:
        matches, open_sources = [], []
        for key, (relation, source) in selected.items():
            columns = _relation_columns(relation, source, schemas)
            if columns is None:
                open_sources.append(key)
            else:
                matches.extend([key] * sum(n.casefold() == column.casefold() for n in columns))
        if (not matches and len(open_sources)==1
                and isinstance(selected[open_sources[0]][1], exp.Table)):
            matches=open_sources
        elif open_sources:
            return ()
        if len(matches) != 1:
            return ()
        key = matches[0]
    relation, source = selected[key]
    if relation.args.get("pivots") or (relation.args.get("alias") and
                                        relation.args["alias"].args.get("columns")):
        # Named projections and renamed base-table slots need ordinal evidence.
        return ()
    if isinstance(source, exp.Table):
        name = _relation_name(source)
        if not name or not isinstance(source.this, exp.Identifier):
            return ()
        columns = _relation_columns(relation, source, schemas)
        if columns is not None and column not in columns:
            return ()
        return (SourceBinding(name, column, branches),)
    if not isinstance(source, Scope) or source.outer_columns:
        return ()
    visited = visited | {id(scope)}
    names = _output_names(source)
    if names is not None:
        matches = [i for i, name in enumerate(names) if name.casefold() == column.casefold()]
        if len(matches) == 1 and names[matches[0]] == column:
            return _projection_bindings(source, matches[0], schemas, visited, branches, allow_default)
    elif type(source.expression) is exp.Select:
        projections = source.expression.selects
        if has_generator_alias(projections, column):
            return ()
        stars = [p for p in projections if p.is_star]
        explicit = [i for i, p in enumerate(projections)
                    if not p.is_star and p.alias_or_name.casefold() == column.casefold()]
        if len(explicit) == 1 and not stars and projections[explicit[0]].alias_or_name == column:
            return _projection_bindings(source, explicit[0], schemas, visited, branches, allow_default)
        if len(stars) == 1 and not explicit:
            # A qualified star exports only the named relation, even when
            # multiple JOIN inputs have the requested column. A generator
            # may itself produce another slot with the same output name.
            if any(spark_generator_contract(p) for p in projections):
                return ()
            star, alias = stars[0], ""
            if type(star) is exp.Column and len(star.parts) == 2:
                alias, star = star.table, star.this
            if type(star) is exp.Star and not any(star.args.values()):
                return direct_sources(source, column, alias, schemas, visited, branches=branches,
                                      allow_default=allow_default)
    return ()


def _clause(call):
    parent = call.parent
    while parent is not None:
        for name in ("Where", "Having", "Join", "Qualify", "Window", "Order", "Sort", "Cluster",
                     "Distribute", "Group", "Lateral"):
            if type(parent).__name__ == name:
                if name == "Order" and isinstance(parent.parent, exp.Window):
                    return "WINDOW"
                return "ON" if name == "Join" else name.upper()
        if isinstance(parent, exp.Query):
            return "SELECT"
        parent = parent.parent
    return "EXPRESSION"


def _generated_sort_alias(scope, node):
    # Forward facts may see a physical homonym where the query orders by
    # one of the named outputs of a multi-column generator.
    return (scope and type(scope.expression) is exp.Select and isinstance(node, exp.Column)
            and not node.table and _clause(node) in SORT_ROLES
            and has_generator_alias(scope.expression.selects, node.name))


def _site_sources(scope, node, schemas, selected):
    """Resolve output-first sorting aliases before considering physical inputs."""
    if scope and not node.table and _clause(node) in SORT_ROLES and type(scope.expression) is exp.Select:
        projections = scope.expression.selects
        matches = [i for i, p in enumerate(projections) if p.alias_or_name.casefold() == node.name.casefold()]
        if any(isinstance(projections[i], exp.Alias) for i in matches):
            if (len(matches) != 1 or projections[matches[0]].alias_or_name != node.name
                    or any(p.is_star for p in projections)):
                return ()
            return _projection_bindings(scope, matches[0], schemas, frozenset(), (), False)
    return direct_sources(scope, node.name, node.table, schemas, selected=selected)


def scan(sql, dialect, table, schemas=None, review_columns=(), *, facts=None):
    """Return original syntax sites. Supplied facts must use this SQL, dialect and schema."""
    review_names = {col.casefold() for col in review_columns or ()}
    report = {"occurrences": [], "template_markers": [], "errors": [], "tables": [],
              "statement_count": 0, "target_table": table, "coverage_notes": [], "source_anchors":[]}
    try:
        tokens = Dialect.get_or_raise(dialect).tokenize(sql)
    except Exception as exc:
        report["template_markers"] = _marker_rows(sql, [], False)
        report["errors"].append("tokenizer: %s" % exc)
        return report
    report["template_markers"] = _marker_rows(sql, tokens, True)
    try:
        statements = parse_with_json_path_positions(sql, dialect)
    except Exception as exc:
        report["errors"].append("AST: %s" % exc)
        return report
    report["statement_count"] = sum(node is not None for node in statements)
    starts = {t.start: i for i, t in enumerate(tokens)}
    uses = defaultdict(list)
    column_uses = defaultdict(set)
    opaque_paths = defaultdict(list)
    try:
        if facts is None:
            facts = analyze_subfields(sql, dialect, schemas)
        elif facts:
            coverage = facts.get("coverage", {})
            if coverage.get("dialect") != dialect or coverage.get("sql_sha256") != sha256(sql.encode()).hexdigest():
                raise ValueError("候选扫描与预解析的 SQL 或方言不一致")
        for use in facts.get("uses", []):
            if (review_names and use.get("kind") == "WHOLE_RAW" and use.get("path") == "$"
                    and not use.get("binding_status") and not use.get("macro")):
                pos = use.get("position") or {}
                column_uses[use.get("statement"), pos.get("start"), pos.get("end")].add(
                    (use.get("source"), use.get("column")))
            if use.get("kind") in ("EXTRACT", "TUPLE_REQUEST"):
                pos = use.get("position") or {}
                uses[(use.get("statement"), pos.get("start"), use["kind"])].append(use)
        for site in opaque_path_sites(sql, dialect, facts):
            opaque_paths[(site["statement"], site["function_start"])].append(site)
    except Exception as exc:
        report["errors"].append("engine facts: %s" % exc)
    # A same-name registration makes the spelling alone insufficient. A conservative
    # veto also covers catalog-qualified overloads and opaque CREATE MACRO commands.
    shadowed = {name for name in FUNCTIONS | {"split","coalesce","nvl"} if re.search(
        r"\b(?:FUNCTION|MACRO)\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:[\w`\"]+\.)*[`\"]?" +
        name + r"\b", sql, re.I)}
    tables = set()
    carrier_links = {}
    for ordinal, statement in enumerate(statements, 1):
        if statement is None:
            continue
        if isinstance(statement, exp.Command):
            report["coverage_notes"].append({"statement": ordinal, "type": "opaque_command"})
        owners, predicate_inputs, physical_inputs = {}, {}, set()
        try:
            for num, scope in enumerate(traverse_scope(statement), 1):
                _, inputs = scope_inputs(scope)
                for _, _, source in inputs.values():
                    if isinstance(source, exp.Table) and _relation_name(source):
                        tables.add(_relation_name(source))
                        physical_inputs.add(id(source))
                # A SEMI/ANTI right alias can be reused by another JOIN.
                # Only the local ON expression may resolve through this map.
                for join, bindings in join_bindings(scope, inputs):
                    on = join.args.get("on")
                    if on is None:
                        continue
                    visible = {inputs[id(ref)][0]: (ref, src) for ref, src in bindings.values()}
                    for operand in on.walk(prune=lambda item: isinstance(item, exp.Query)):
                        if isinstance(operand, exp.Column):
                            predicate_inputs[id(operand)] = visible
                for node in scope.walk():
                    owners.setdefault(id(node), (scope, "%s:%s" % (ordinal, num)))
        except Exception as exc:
            report["errors"].append("scope %s: %s" % (ordinal, exc))
        if review_columns:
            for node in statement.find_all(exp.Column, exp.Table):
                scope, scope_id = owners.get(id(node), (None, None))
                if not scope:
                    continue
                if isinstance(node, exp.Table):
                    if (_relation_name(node) or "").casefold()!=table.casefold() or id(node) not in physical_inputs:
                        continue
                    columns = [None]
                elif type(node.this) is exp.Identifier and len(node.parts)<=2:
                    if _generated_sort_alias(scope, node):
                        continue
                    columns = [col for src,col,_,_ in _site_sources(
                                   scope,node,schemas,predicate_inputs.get(id(node)))
                               if (src or "").casefold()==table.casefold() and col
                               and col.casefold() in review_names]
                    # The engine can bind a renamed input by ordinal even
                    # where the lexical source walk has no column names.
                    # Join strictly on this occurrence, never the tail name.
                    pos = node.this.meta
                    bound = column_uses.get((ordinal, pos.get("start"), pos.get("end", -1) + 1), ())
                    if not columns and len(bound) == 1:
                        source, col = next(iter(bound))
                        if (source or "").casefold() == table.casefold() and col and col.casefold() in review_names:
                            columns = [col]
                else:
                    continue
                if not columns:
                    continue
                start, end = node.parts[0].meta.get("start"), node.parts[-1].meta.get("end")
                if start is None or end is None:
                    continue
                for col in set(columns):
                    report["source_anchors"].append({"source":table,"column":col,"scope":scope_id,
                        "kind":"column_token" if col else "table_input", "start":start,"end":end+1,
                        "line":node.parts[0].meta.get("line"),"sql":sql[start:end+1]})
        for call in statement.walk():
            if not isinstance(call, exp.Func):
                continue
            start = call.meta.get("start")
            index = starts.get(start)
            if index is None:
                continue
            function = tokens[index].text.lower()
            for site in opaque_paths.get((ordinal, start), ()):
                expression = call.parent if isinstance(call.parent, exp.Dot) else call
                alias = expression.parent if isinstance(expression.parent, exp.Alias) else None
                report["occurrences"].append({
                    **site, "slot": 1, "input_path": site["path"], "binding": "engine_argument",
                    "path_kind": "written_argument",
                    **({"output": alias.alias} if alias is not None else {})})
            if function in OTHER_JSON:
                report["coverage_notes"].append({"statement": ordinal, "type": "other_json_call",
                                                 "function": function, "start": start, "line": tokens[index].line})
            if function not in FUNCTIONS or not isinstance(call, (exp.JSONExtractScalar, exp.Anonymous)):
                continue
            end, args = _call_tokens(tokens, index)
            if end is None or len(args) < 2 or not args[0]:
                report["errors"].append("unmapped call at %s" % start)
                continue
            source_expr = call.this if isinstance(call, exp.JSONExtractScalar) else next(iter(call.expressions), None)
            literal_default = (type(source_expr) is exp.Coalesce and type(source_expr.this) is exp.Column
                               and all(isinstance(v,(exp.Literal,exp.Null)) for v in source_expr.expressions)
                               and not {"nvl","coalesce"}.intersection(shadowed))
            if literal_default:
                source_expr=source_expr.this
            qualifier = source_expr.table if isinstance(source_expr, exp.Column) else None
            raw = sql[args[0][0].start:args[0][-1].end + 1]
            scope, scope_id = owners.get(id(call), (None, None))
            role = _clause(call)
            qualified = index > 0 and tokens[index - 1].token_type == TokenType.DOT
            kind = "EXTRACT" if function == "get_json_object" else "TUPLE_REQUEST"
            for slot, arg in enumerate(args[1:] if function == "json_tuple" else args[1:2], 1):
                input_path = _static_path(sql, arg, function, dialect)
                refs = uses.get((ordinal, start, kind), [])
                if function == "json_tuple":
                    refs = [u for u in refs if u.get("slot") == slot]
                blocked = (qualified or function in shadowed or TEMPLATE.search(raw) or
                           _generated_sort_alias(scope, source_expr) or
                           (function == "get_json_object" and len(args) != 2))
                if function == "get_json_object" and input_path and not blocked:
                    inner, steps = source_expr, (JSON_REPARSE,)
                    fixed = split_part(source_expr,spark_sql=sql if dialect=="spark" else None)
                    if fixed and "split" not in shadowed:
                        inner, operation = fixed
                        steps = (operation, JSON_REPARSE)
                    if isinstance(inner, exp.JSONExtractScalar) and inner.meta.get("start") in starts:
                        carrier_links[(ordinal, start)] = (inner.meta["start"], steps)
                if blocked or not input_path:
                    refs = []
                hard_gap = any(u.get("binding_status") or u.get("macro") for u in refs)
                pairs = {(u.get("source"), u.get("column"), u.get("path")) for u in refs
                         if u.get("source") and u.get("column") and u.get("path") and not u.get("binding_status")}
                bindings = []
                if len(pairs) == 1 and not hard_gap:
                    source, column, path = next(iter(pairs))
                    bindings.append((source, column, path, "engine", ()))
                elif (not pairs and not any(u.get("macro") for u in refs) and not blocked and type(source_expr) is exp.Column
                      and not source_expr.is_star and len(source_expr.parts) <= 2
                      and (qualifier or role in SORT_ROLES or role in ("SELECT", "WHERE", "ON", "LATERAL"))):
                    try:
                        resolved = _site_sources(scope, source_expr, schemas, predicate_inputs.get(id(source_expr)))
                    except Exception:
                        resolved = ()
                    bindings.extend((src, col, input_path, "ast" if src else "unresolved", branches)
                                    for src, col, branches, _ in resolved)
                literal_start = arg[0].start if arg else None
                literal_end = arg[-1].end + 1 if arg else None
                for source, column, path, binding, branches in bindings or [(None, None, input_path, "unresolved", ())]:
                    report["occurrences"].append({
                        "statement": ordinal, "scope": scope_id, "function": function, "slot": slot,
                        "start": start, "end": end, "line": tokens[index].line,
                        "literal_start": literal_start, "literal_end": literal_end,
                        "sql": sql[start:end], "raw_column": raw, "relation_ref": qualifier,
                        "source": source, "column": column, "path": path, "input_path": input_path,
                        "role": role, "binding": binding,
                        **({"literal_default":True} if literal_default else {}),
                        **({"path_kind":"computed_or_unverified",
                            "path_expression":sql[literal_start:literal_end]} if input_path is None and arg else {}),
                        **({"union_branch": branches} if branches else {})})
    grouped = defaultdict(list)
    for row in report["occurrences"]:
        grouped[row["statement"], row["start"]].append(row)
    # In the source text, every nested function begins after its enclosing call.
    for key, (inner_start, steps) in sorted(carrier_links.items(), reverse=True):
        inner_rows = grouped.get((key[0], inner_start), ())
        if not inner_rows:
            continue
        linked = []
        for outer in grouped[key][:1]:
            suffix = decode_selector(outer["input_path"])
            for inner in inner_rows:
                # A wildcard output has unknown shape. Never project another
                # selector through it as if the array were a concrete item.
                prefix = decode_candidate(inner.get("path"))
                if not suffix or not prefix or not inner.get("source"):
                    continue
                path = render_path((*prefix, *steps, *suffix))
                linked.append(dict(outer, source=inner["source"], column=inner["column"],
                                   path=path, binding="expression_chain", carrier_path=inner["path"],
                                   path_kind="derived" if steps[0][0] in {"split_part","split_sql"} else "reparsed",
                                   operations=[{"kind":kind, "value":value} for kind,value in steps],
                                   **({"union_branch":inner["union_branch"]} if inner.get("union_branch") else {})))
        if linked:
            grouped[key] = linked + [r for r in grouped[key] if not r.get("source") and
                                     any(not inner.get("source") for inner in inner_rows)]
    report["occurrences"] = sorted((r for group in grouped.values() for r in group),
                                   key=lambda row: (row["start"], row["slot"]))
    # Only shorten after linking nested expressions. Preserve the entire
    # selector and the original argument text as evidence for the fixed prefix.
    for row in report["occurrences"]:
        path = row.get("path")
        if path and "[*]" in path:
            prefix = array_prefix(decode_selector(path) or ())
            if prefix is not None:
                row["selector_path"] = path
                row["path"] = render_path(prefix) if prefix else None
    report["tables"] = sorted(tables)
    return report
