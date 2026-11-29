"""Bound two-or-more protected values and one shared row-demand graph.

This is static SQL demand, not a runtime function, rowset, or pruning proof.
"""
from collections import defaultdict
from itertools import islice
import json

from sqlglot import exp

from app.services.etl_write_scope import _Read, _key, _only, _scalar_guard_position, _span, _table
from app.services.subfield import path_tokens


MAX_STEPS = 256
MAX_RECEIPT_BYTES = 8192
JSON_NODES = (exp.JSONExtract, exp.JSONExtractScalar)
WINDOW_KEYS = ("WINDOW_PARTITION", "WINDOW_ORDER")


def capture(a, event, ports):
    root = event["query"]
    if (event["statement"] != 1 or event["tree"] is not root or type(root) is not exp.Select
            or not ports or len(ports) > 64):
        return None
    scope = next((s for s in event["scope_ids"] if s.expression is root), None)
    if scope is None or not ports <= {_key(p) for p in event["ports"][scope]}:
        return None
    graph = _Demand(a, event, scope)
    values = [graph.value(scope, slot, True) for _, _, slot in sorted(ports)]
    controls = graph.row(scope)
    detached = graph.detached_gaps()
    complete = (graph.shape and all(values) and controls and graph.values_seen <= graph.live
                and detached == {id(g) for g in a.unknowns}
                and not a.generators)
    return (frozenset(ports), tuple(a.unknowns), graph.positive, graph.demand,
            graph.blockers, complete)


class _Demand:
    def __init__(self, a, event, root):
        self.a, self.event, self.root = a, event, root
        self.reader = _Read(a, event, set(), (0, 0))
        self.positive = {}
        self.demand = set()
        self.blockers = defaultdict(dict)
        self.live = set()
        self.values_seen = set()
        self.shape = True
        self.steps = MAX_STEPS

    def step(self):
        self.steps -= 1
        if self.steps < 0:
            raise ValueError("protected demand budget")

    def scope_id(self, scope):
        return self.event["scope_ids"][scope]

    def reference(self, scope, column):
        occurrence = self.a.projection_occurrences.get((scope, id(column)))
        if not occurrence:
            return None
        producer, _, binding, pos = occurrence
        port = binding["producer"]
        if (pos and pos == self.reader.position(column) and producer in self.event["ports"]
                and any(_key(p) == _key(port) for p in self.event["ports"][producer])):
            return producer, port["slot"]

    def projection(self, scope, slot):
        select = scope.expression
        if (scope in self.a.open_scopes or type(select) is not exp.Select
                or not 1 <= slot <= len(select.selects)):
            return None
        return self.reader._unwrap(select.selects[slot - 1])

    def terminal(self, scope, column):
        self.step()
        if type(column) is not exp.Column:
            return None
        jump = self.reference(scope, column)
        if jump:
            producer, slot = jump
            return self.terminal(producer, self.projection(producer, slot))
        _, physical = self.reader._base(scope, column)
        if physical is None:
            return None
        located = self.a.direct_json_relations.get(id(column))
        p = _span(self.reader.position(column))
        exact = (located is not None and located[0] is scope and located[1] is physical)
        if not exact:
            exact = p and any(u["source"] == _table(physical) and u["column"] == column.name
                              and u["kind"] == "WHOLE_RAW"
                              for c in ("SELECT", "WHERE", *WINDOW_KEYS)
                              for _, u in self.reader.sites.get((c, p), ()))
        # Instance is the actual resolver Table; names are labels only.
        return (physical, _table(physical), column.name) if exact else None

    def value(self, scope, slot, positive):
        self.step()
        self.values_seen.add(scope)
        node = self.projection(scope, slot)
        if type(node) is exp.Window:
            return self.window(scope, slot, node)
        if node is None:
            return False
        return self.expr(scope, node, "SELECT", positive)

    def window(self, scope, slot, window):
        if (type(window.this) is not exp.RowNumber or not _only(window, {"this", "partition_by", "order", "over"})
                or window.args.get("over") != "OVER"):
            return False
        part = window.args.get("partition_by") or []
        order = window.args.get("order")
        if not part or type(order) is not exp.Order or not order.expressions:
            return False
        keys = [(n, "WINDOW_PARTITION") for n in part]
        if any(type(n) is not exp.Ordered for n in order.expressions):
            return False
        keys.extend((n.this, "WINDOW_ORDER") for n in order.expressions)
        spans = [(clause, self.reader.position(node)) for node, clause in keys]
        matching = [row for row in self.a.windows
                    if _key(row["port"]) == (1, self.scope_id(scope), slot)
                    and row["position"] == self.reader.position(window.this)
                    and [(k["clause"], k["position"]) for k in row["keys"]] == spans]
        checks = [self.expr(scope, n, clause, False) for n, clause in keys]
        return len(matching) == 1 and not matching[0]["binding_unknown"] and all(checks)

    def expr(self, scope, node, clause, positive):
        self.step()
        node = self.reader._unwrap(node)
        if type(node) in JSON_NODES and _only(node, {"this", "expression"}):
            end = self.terminal(scope, self.reader._unwrap(node.this))
            pos = self.reader.position(node)
            if not end or not pos:
                return False
            table, source, column = end
            hits = self.reader.unknown.get((clause, _span(pos)), ())
            if (len(hits) == 1 and hits[0]["code"] == "UNSUPPORTED_JSON_PATH"
                    and any(i["source"] == source and i["column"] == column and not i["path_tokens"]
                            for i in hits[0]["inputs"])):
                self.blockers[(table, source, column)][(clause, _span(pos))] = pos
                return False
            tokens = path_tokens(node.expression)
            if not tokens or any(kind != "key" for kind, _ in tokens):
                return False
            sites = self.reader.sites.get((clause, _span(pos)), ())
            if len(sites) != 1:
                return False
            i, use = sites[0]
            if (use["kind"] != "EXTRACT" or (use["source"], use["column"]) != (source, column)
                    or use.get("path_derivation") or not use.get("json_path_position")
                    or tuple((step["kind"], step["value"]) for step in use["path_tokens"]) != tuple(tokens)):
                return False
            self.demand.add((table, source, column, tokens[0][1]))
            if positive and use["role"] == "VALUE":
                self.positive[(table, source, column, tokens[0][1])] = i
            return True
        if type(node) is exp.Column:
            jump = self.reference(scope, node)
            if jump:
                producer, slot = jump
                if type(self.projection(producer, slot)) is exp.Window and clause == "WHERE":
                    matches = [r for r in self.a.row_selections if r["scope"] == self.scope_id(scope)
                               and r["position"] == self.reader.position(node)
                               and _key(r["producer"]) == (1, self.scope_id(producer), slot)]
                    checked = self.value(producer, slot, False)
                    return len(matches) == 1 and checked
                return self.value(producer, slot, positive)
            end = self.terminal(scope, node)
            if end:
                self.demand.add((*end, None))
            return end is not None
        if type(node) in (exp.Literal, exp.Boolean):
            return _scalar_guard_position(self.a, node) is not None
        # Unknown expression/operation cannot authorize absence. Still locate
        # genuine unknown calls in its own WHERE, without crossing row scopes.
        if clause == "WHERE":
            fence = (exp.Query, exp.Subquery, exp.Lambda, exp.UDTF, exp.Case, exp.If)
            for child in islice(node.walk(prune=lambda n: isinstance(n, fence)), 64):
                if type(child) in JSON_NODES:
                    self.expr(scope, child, clause, False)
        return False

    def row(self, scope):
        self.step()
        if scope in self.live or type(scope.expression) is not exp.Select:
            return False
        self.live.add(scope)
        select = scope.expression
        frm = select.args.get("from_")
        self.shape &= (scope not in self.a.open_scopes and _only(select, {"expressions", "from_", "where", "with_"})
                       and self.reader._with_supported(select.args.get("with_"))
                       and all(type(self.reader._unwrap(p)) is exp.Window or self.reader._scalar_shape(p)
                               for p in select.selects))
        sources = scope.selected_sources
        if len(sources) != 1 or type(frm) is not exp.From or not _only(frm, {"this"}):
            return False
        name, (ref, source) = next(iter(sources.items()))
        if self.reader._row_producer(scope, frm.this, name, ref, source):
            upstream = self.row(source)
        else:
            upstream = self.reader._terminal(scope, ref, source)
        where = select.args.get("where")
        if type(where) is not exp.Where:
            return upstream and where is None
        predicate = self.reader._unwrap(where.this)
        if type(predicate) is exp.EQ and _only(predicate, {"this", "expression"}):
            sides = [self.reader._unwrap(predicate.this), self.reader._unwrap(predicate.expression)]
            literals = [n for n in sides if type(n) in (exp.Literal, exp.Boolean)]
            if len(literals) == 1:
                arg = sides[1] if sides[0] is literals[0] else sides[0]
                checked = self.expr(scope, arg, "WHERE", False)
                return upstream and checked and _scalar_guard_position(self.a, literals[0]) is not None
        self.expr(scope, predicate, "WHERE", False)
        return False

    def detached_gaps(self):
        # Exclude only actual disconnected CTE producers, never a different
        # apparent column name or an unprotected sibling in a live producer.
        with_ = self.root.expression.args.get("with_")
        if type(with_) is not exp.With:
            return set()
        definitions = {id(n.this) for n in with_.expressions if type(n) is exp.CTE}
        detached = set()
        for scope in self.event["scope_ids"]:
            self.step()
            if (scope in self.live or not scope.is_cte or scope.parent is not self.root
                    or id(scope.expression) not in definitions
                    or type(scope.expression) is not exp.Select):
                continue
            for item in scope.expression.selects:
                node = self.reader._unwrap(item)
                if type(node) in JSON_NODES and self.reader.position(node):
                    hits = self.reader.unknown.get(("SELECT", _span(self.reader.position(node))), ())
                    if len(hits) == 1 and hits[0]["code"] == "UNSUPPORTED_JSON_PATH":
                        detached.add(id(hits[0]))
        return detached


def publish(plan, result, candidates):
    from app.services.subfield_review import _ambiguous_legacy_key, _explicit_literal_identities

    if not plan:
        return
    ports, unknowns, positives, demands, blockers, complete = plan
    review = result["review"]
    assessment = review["candidate_assessment"]
    if (tuple(result["unknowns"]) != unknowns or review["unmatched_protected_outputs"]
            or {_key(p) for p in review["protected_outputs"]} != ports
            or assessment["reason"] not in {"ANALYSIS_INCOMPLETE", "COMPLEX_ROW_SEMANTICS",
                                              "CONTROL_OR_STRUCTURAL_USE", "PROTECTED_PATH_UNVERIFIED"}):
        return
    existing = {(r["source"], r["column"], r["key"]) for r in assessment["entries"]}
    intent = _explicit_literal_identities(candidates)
    additions = {}
    for c in candidates:
        for key in c["keys"]:
            identity = c["source"], c["column"], key
            if identity in existing or identity in additions:
                continue
            if len(additions) >= 64 or sum(map(len, identity)) > 256:
                return
            matches = {site: i for site, i in positives.items() if site[1:] == identity}
            carriers = {(table, src, col) for table, src, col, _ in positives
                        if (src, col) == identity[:2]}
            row = dict(zip(("source", "column", "key"), identity))
            row.update(status="UNKNOWN", reason="SELECTED_CARRIER_NOT_CLOSED")
            if identity not in intent and _ambiguous_legacy_key(key):
                row["reason"] = "AMBIGUOUS_KEY_FORMAT"
            elif len(matches) == 1:
                row.update(status="OBSERVED", reason="SCOPED_VALUE_READ_OBSERVED",
                           observation_scope="SELECTED_PROTECTED_OUTPUTS", use_index=next(iter(matches.values())))
            elif len(carriers) == 1:
                carrier, = carriers
                sites = blockers.get(carrier, {})
                if len(sites) == 1:
                    (clause, _), position = next(iter(sites.items()))
                    row.update(blocker_position=position, blocker_clause=clause)
                elif (complete and not sites and not any((table is carrier[0] or src == identity[0]) and p in (None, key)
                                                        for table, src, _, p in demands)
                      and not any(u["source"] == identity[0] and u.get("path_tokens")
                                  and u["path_tokens"][0] == {"kind": "key", "value": key}
                                  for u in result["uses"])):
                    row.update(status="NOT_OBSERVED_NEEDS_VALIDATION", reason="SCOPED_CARRIER_KEY_NOT_OBSERVED",
                               observation_scope="SELECTED_PROTECTED_OUTPUTS")
            additions[identity] = row
    rows = list(additions.values())
    if len(json.dumps(rows, ensure_ascii=True, separators=(",", ":"))) <= MAX_RECEIPT_BYTES:
        assessment["entries"].extend(rows)
