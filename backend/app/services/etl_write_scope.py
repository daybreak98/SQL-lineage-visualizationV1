"""Isolated, request-local static INSERT value/control scope. No pruning contract."""

import json
from itertools import islice

from sqlglot import exp
from sqlglot.optimizer.scope import Scope


_MAX_BYTES = 8192
_MAX_WORK = 512
_MAX_TARGET_COLUMNS = 64


def _only(node, keys):
    return not any(value for name, value in node.args.items() if name not in keys)


def _table(node):
    if (type(node) is exp.Table and node.parts
            and all(type(p) is exp.Identifier and p.name and "." not in p.name for p in node.parts)):
        return ".".join(p.name for p in node.parts)


def _write_overlap_key(name):
    # The directory/current catalog is not bound. Ignore leading qualifiers
    # for the veto, without collapsing actual write or read identities.
    return tuple(name.casefold().rsplit(".", 2)[-2:])


def _span(position):
    return (position["start"], position["end"]) if position else None


def _key(port):
    return port["statement"], port["scope"], port["slot"]


class WriteScope:
    def __init__(self):
        self.writes = []
        self.unverified = []
        self.temp_views = []
        self.prior_targets = set()
        self.prior_command = False
        self.current = None
        self.failed = False

    def observe_statement(self, a, *args):
        try:
            self.statement(a, *args)
        except Exception:
            self.failed = True

    def observe_query(self, a, event):
        try:
            self.query(a, event)
        except Exception:
            self.failed = True

    def statement(self, analysis, index, tree, parsed):
        self.current = None
        self.offsets = (len(analysis.uses), len(analysis.unknowns))
        if type(tree) is exp.Semicolon:
            return
        target = tree.args.get("this") if isinstance(tree, exp.Expression) else None
        relation = target.this if type(target) is exp.Schema else target
        name = _table(relation)
        site = analysis.evidence(relation.this)["position"] if name else None
        if (type(tree) is exp.Create and tree.args.get("kind") == "VIEW"
                and any(isinstance(p, exp.TemporaryProperty)
                        for p in (tree.args.get("properties") or exp.Properties()).expressions)):
            self.temp_views.append({"statement": index, "object": name, "position": site,
                                    "status": "TEMP_VIEW_BINDING_UNVERIFIED"})
            if name:
                self.prior_targets.add(_write_overlap_key(name))
            # This observer does not resolve prior-statement views. Unqualified
            # inputs are never accepted as named terminals below.
            return
        if isinstance(tree, exp.Query):
            return
        if type(tree) is not exp.Insert:
            self.unverified.append({"statement": index, "position": site, "object": name,
                                    "statement_kind": type(tree).__name__,
                                    "reason": "STATEMENT_WRITE_EFFECT_UNVERIFIED"})
            self.prior_command = True
            return
        columns = target.expressions if type(target) is exp.Schema else ()
        layout = (parsed and name and site and _only(relation, {"this", "db", "catalog"})
                  and 0 < len(columns) <= _MAX_TARGET_COLUMNS and _only(target, {"this", "expressions"})
                  and all(type(c) is exp.Identifier and c.name and
                                      analysis.evidence(c)["position"] for c in columns)
                  and len({c.name.casefold() for c in columns}) == len(columns))
        self.current = row = {"statement": index, "branch": 1, "target": name, "target_position": site,
                              "status": "UNKNOWN", "reason": "QUERY_BINDING_UNVERIFIED",
                              "columns": [{"ordinal": i, "name": c.name,
                                           "position": analysis.evidence(c)["position"]}
                                          for i, c in enumerate(columns, 1)] if layout else []}
        self.writes.append(row)
        self.blocked_sources = self.prior_targets.copy()
        if name:
            self.prior_targets.add(_write_overlap_key(name))
            # A read of the destination itself is not a verified snapshot.
            self.blocked_sources.add(_write_overlap_key(name))
        if not name:
            self.prior_command = True
        if len(columns) > _MAX_TARGET_COLUMNS:
            row["reason"] = "TARGET_LAYOUT_BUDGET_EXCEEDED"
        elif not layout:
            row["reason"] = "TARGET_LAYOUT_UNVERIFIED"
        elif not _only(tree, {"this", "expression", "with_"}):
            row["reason"] = "WRITE_FORM_UNVERIFIED"
        elif self.prior_command:
            row["reason"] = "PRIOR_STATEMENT_EFFECT_UNVERIFIED"

    def query(self, a, event):
        row = self.current
        if not row or row["reason"] != "QUERY_BINDING_UNVERIFIED":
            return
        root = event["query"]
        root_scope = next((s for s in event["scope_ids"] if s.expression is root), None)
        if type(root) is not exp.Select or root_scope is None:
            row["reason"] = "QUERY_LAYOUT_UNVERIFIED"
            return
        ports = {p["slot"]: p for p in event["ports"][root_scope]}
        slots = tuple(range(1, len(root.selects) + 1))
        if (len(slots) != len(row["columns"]) or tuple(sorted(ports)) != slots
                or any(p.is_star for p in root.selects)):
            row["reason"] = "OUTPUT_ALIGNMENT_UNVERIFIED"
            return
        try:
            read = _Read(a, event, self.blocked_sources, self.offsets)
            read.rows(root_scope)
            for c in row["columns"]:
                port = ports[c["ordinal"]]
                read.value(root_scope, c["ordinal"])
                c.update(query_output=port, value=read.finish())
            row["control"] = read.finish_control()
        except (ValueError, KeyError, RecursionError):
            for c in row["columns"]:
                c.pop("value", None)
                c.pop("query_output", None)
            row["reason"] = "STATIC_SCOPE_PROOF_INCOMPLETE"
            return
        row["status"] = ("STATIC_SCOPE_CLOSED" if row["control"]["status"] == "STATIC_SCOPE_CLOSED"
                         and all(c["value"]["status"] == "STATIC_SCOPE_CLOSED" for c in row["columns"])
                         else "UNKNOWN")
        row["reason"] = (None if row["status"] == "STATIC_SCOPE_CLOSED"
                         else "VALUE_OR_CONTROL_NOT_CLOSED")

    def result(self, parsed):
        if self.failed:
            return {"version": "etl-write-scope:1", "statement_census": "UNKNOWN",
                    "reason": "WRITE_SCOPE_CAPTURE_INCOMPLETE", "writes_seen": len(self.writes)}
        if parsed and not (self.writes or self.temp_views or self.unverified):
            return None
        body = {"version": "etl-write-scope:1", "basis": "STATIC_SQL_NAMED_BINDING",
                "statement_census": ("PARSED" if parsed and not self.unverified else "UNKNOWN"),
                "runtime_binding_verified": False,
                "writes": self.writes, "temporary_views": self.temp_views,
                "unverified_statements": self.unverified}
        if len(json.dumps(body, ensure_ascii=True, separators=(",", ":"))) > _MAX_BYTES:
            return {"version": body["version"], "statement_census": "UNKNOWN",
                    "reason": "WRITE_SCOPE_RESPONSE_BUDGET_EXCEEDED", "writes_seen": len(self.writes)}
        return body


class _Read:
    def __init__(self, a, event, blocked, offsets):
        self.a = a
        self.event = event
        self.blocked = blocked
        self.work = _MAX_WORK
        self.used = set()
        self.gaps = []
        self.control_sites = []
        self.rows_seen = set()
        self.stack = set()
        self.control_result = None
        self.bound_edges = []
        self.sites = {}
        self.unknown = {}
        if len(a.uses) - offsets[0] + len(a.unknowns) - offsets[1] > _MAX_WORK:
            raise ValueError("write proof inputs")
        for i in range(offsets[0], len(a.uses)):
            use = a.uses[i]
            if use["statement"] == a.statement and use["position"]:
                self.sites.setdefault((use["clause"], _span(use["position"])), []).append((i, use))
        for i in range(offsets[1], len(a.unknowns)):
            gap = a.unknowns[i]
            if gap["statement"] == a.statement and gap.get("position"):
                self.unknown.setdefault((gap["clause"], _span(gap["position"])), []).append(gap)

    def tick(self):
        self.work -= 1
        if self.work < 0:
            raise ValueError("write proof work")

    def position(self, node):
        return self.a.evidence(node)["position"]

    def gap(self, code, node, **extra):
        pos = self.position(node) if node is not None else None
        self.gaps.append({"reason": code, "position": pos, **extra})

    def finish(self):
        result = {"status": "UNKNOWN" if self.gaps else "STATIC_SCOPE_CLOSED",
                  "use_indices": sorted(self.used), "producer_edges": self.bound_edges,
                  "gaps": self.gaps}
        self.used, self.gaps, self.bound_edges = set(), [], []
        return result

    def finish_control(self):
        if self.control_result is None:
            raise ValueError("no control")
        return self.control_result

    def rows(self, root):
        self._rows(root)
        self.control_result = {**self.finish(), "predicates": self.control_sites}

    def _rows(self, scope):
        self.tick()
        if scope in self.rows_seen:
            raise ValueError("cyclic row input")
        self.rows_seen.add(scope)
        select = scope.expression
        if (type(select) is not exp.Select or scope in self.a.open_scopes
                or not _only(select, {"expressions", "from_", "where", "with_"})
                or any(item.is_star for item in select.selects)
                or not self._with_supported(select.args.get("with_"))):
            self.gap("ROW_OPERATOR_UNVERIFIED", select)
            return
        if not all(self._scalar_shape(item) for item in select.selects):
            self.gap("PROJECTION_ROW_EFFECT_UNVERIFIED", select)
        sources = scope.selected_sources
        frm = select.args.get("from_")
        if len(sources) != 1 or type(frm) is not exp.From or not _only(frm, {"this"}):
            self.gap("RELATION_INPUT_UNVERIFIED", select)
            return
        name, (ref, source) = next(iter(sources.items()))
        if self._row_producer(scope, frm.this, name, ref, source):
            self._rows(source)
        elif not self._terminal(scope, ref, source):
            self.gap("RELATION_OR_TEMP_PROVENANCE_UNVERIFIED",
                     frm.this.this if type(frm.this) is exp.Table else frm.this)
        where = select.args.get("where")
        if where is None:
            return
        predicate = self._unwrap(where.this)
        if type(where) is not exp.Where or type(predicate) is not exp.EQ or not _only(predicate, {"this", "expression"}):
            self.gap("WHERE_OPERATOR_UNVERIFIED", predicate)
            self._where_locations(scope, where)
            return
        sides = [self._unwrap(predicate.this), self._unwrap(predicate.expression)]
        literal = [x for x in sides if type(x) in (exp.Literal, exp.Boolean)]
        if len(literal) != 1:
            self.gap("WHERE_OPERANDS_UNVERIFIED", predicate)
            return
        arg = sides[1] if literal[0] is sides[0] else sides[0]
        literal_anchor = _scalar_guard_position(self.a, literal[0])
        if not literal_anchor or not self.position(arg):
            self.gap("WHERE_OPERAND_ANCHOR_UNVERIFIED", arg)
            return
        self.control_sites.append({"scope": self.event["scope_ids"][scope],
                                   "operand_position": self.position(arg),
                                   "literal_position": literal_anchor})
        self.expr(scope, arg, "WHERE")

    def _where_locations(self, scope, where):
        if type(where) is not exp.Where or where.parent is not scope.expression:
            return

        # This is an occurrence reference, not a traversal of control
        # semantics. Do not cross query or conditional-evaluation boundaries.
        boundary = (exp.Query, exp.Subquery, exp.Lambda, exp.UDTF, exp.Case, exp.If)
        for node in islice(where.this.walk(prune=lambda n: isinstance(n, boundary)), 64):
            if type(node) not in (exp.JSONExtractScalar, exp.JSONExtract):
                continue
            position = self.position(node)
            hits = self.unknown.get(("WHERE", _span(position)), ())
            if not position or len(hits) != 1 or hits[0]["code"] != "UNSUPPORTED_JSON_PATH":
                continue
            extra = {"scope": self.event["scope_ids"][scope], "basis": "AST_WHERE_OCCURRENCE"}
            inputs = self._dynamic_inputs(scope, node, hits[0])
            if len(inputs) == 1:
                extra["inputs"] = inputs
            self.gap("JSON_PATH_UNRESOLVED", node, **extra)

    def _row_producer(self, scope, relation, name, ref, source):
        if not isinstance(source, Scope) or source not in self.event["scope_ids"]:
            return False
        if source.is_cte:
            return ref is relation
        # SQLGlot's selected_sources entry for FROM (SELECT ...) is the
        # actual inner Select, while the FROM owns its Subquery wrapper.
        # The alias anchors the instance; it is never used to infer the edge.
        if (not source.is_derived_table or source.parent is not scope
                or type(relation) is not exp.Subquery or type(ref) is not exp.Select
                or relation.this is not ref or source.expression is not ref
                or not _only(relation, {"this", "alias"})):
            return False
        alias = relation.args.get("alias")
        return bool(type(alias) is exp.TableAlias and self.a.identifier_anchor(alias.this, name))

    @staticmethod
    def _unwrap(expr):
        while type(expr) in (exp.Paren, exp.Alias):
            expr = expr.this
        return expr

    @staticmethod
    def _with_supported(with_):
        if with_ is None:
            return True
        if type(with_) is not exp.With or not _only(with_, {"expressions"}):
            return False
        names = [cte.alias_or_name.casefold() for cte in with_.expressions if type(cte) is exp.CTE]
        return len(names) == len(with_.expressions) and all(names) and len(set(names)) == len(names)

    def _scalar_shape(self, node):
        node = self._unwrap(node)
        if type(node) in (exp.Column, exp.Literal, exp.Boolean, exp.Null):
            return not node.is_star
        # The AST is sufficient for syntax-only input reachability. This
        # deliberately does not identify the current session's function.
        if type(node) in (exp.JSONExtractScalar, exp.JSONExtract) and _only(node, {"this", "expression"}):
            return (type(self._unwrap(node.this)) is exp.Column
                    and type(self._unwrap(node.expression)) in (exp.JSONPath, exp.Literal, exp.Column))
        return False

    def _terminal(self, scope, ref, source):
        name = _table(source)
        overlap = _write_overlap_key(name) if name else ()
        return (name and type(ref) is exp.Table and ref is source
                and scope.expression.args.get("from_") is not None
                and ref is scope.expression.args["from_"].this
                and source.db and source.db.casefold() != "global_temp"
                and _only(source, {"this", "db", "catalog", "alias"})
                and not source.alias_column_names
                and overlap not in self.blocked
                # An unqualified write could resolve in the read namespace.
                and overlap[-1:] not in self.blocked)

    def value(self, scope, slot):
        self.tick()
        hits = [p for p in self.event["ports"][scope] if p["slot"] == slot]
        if (len(hits) != 1 or scope not in self.rows_seen
                or type(scope.expression) is not exp.Select or not 1 <= slot <= len(scope.expression.selects)):
            self.gap("PRODUCER_PORT_UNVERIFIED", scope.expression)
            return
        k = _key(hits[0])
        if k in self.stack:
            raise ValueError("cyclic value")
        self.stack.add(k)
        try:
            self.expr(scope, self._unwrap(scope.expression.selects[slot - 1]), "SELECT")
        finally:
            self.stack.remove(k)

    def expr(self, scope, node, clause):
        self.tick()
        node = self._unwrap(node)
        if type(node) in (exp.JSONExtractScalar, exp.JSONExtract):
            self.json(scope, node, clause)
        elif type(node) is exp.Column:
            observed = self.a.projection_occurrences.get((scope, id(node)))
            if observed:
                producer, _, binding, position = observed
                if (_span(position) != _span(self.position(node)) or not position
                        or producer not in self.rows_seen
                        or not any(_key(p) == _key(binding["producer"])
                                   for p in self.event["ports"][producer])):
                    self.gap("PRODUCER_EDGE_UNVERIFIED", node)
                else:
                    self.bound_edges.append({"consumer_scope": self.event["scope_ids"][scope],
                                             "clause": clause, "position": position,
                                             "producer": binding["producer"]})
                    self.value(producer, binding["producer"]["slot"])
            else:
                self.leaf(scope, node, node, clause, "WHOLE_RAW")
        elif type(node) not in (exp.Literal, exp.Boolean, exp.Null):
            self.gap("EXPRESSION_UNVERIFIED", node)

    def json(self, scope, node, clause):
        gap = self.unknown.get((clause, _span(self.position(node))), ())
        if len(gap) == 1 and gap[0]["code"] == "UNSUPPORTED_JSON_PATH":
            inputs = self._dynamic_inputs(scope, node, gap[0])
            if len(inputs) == 1:
                self.gap("JSON_PATH_UNRESOLVED", node, inputs=inputs)
                self.expr(scope, node.expression, clause)
                return
            self.gap("JSON_SCOPE_UNVERIFIED", node)
            return
        self.leaf(scope, self._unwrap(node.this), node, clause, "EXTRACT")

    def _dynamic_inputs(self, scope, node, gap):
        body = self._unwrap(node.this)
        _, source = self._base(scope, body)
        if source is None:
            return []
        source_name = _table(source)
        return [i for i in gap["inputs"]
                if i["source"] == source_name and i["column"] == body.name and not i["path_tokens"]]

    def _base(self, scope, column):
        if type(column) is not exp.Column or not column.table or column.db or column.catalog:
            return None, None
        pair = tuple(v for k, v in scope.selected_sources.items() if k.casefold() == column.table.casefold())
        if len(pair) == 1 and self._terminal(scope, *pair[0]):
            return pair[0]
        return None, None

    def leaf(self, scope, column, node, clause, kind):
        _, source = self._base(scope, column)
        uses = self.sites.get((clause, _span(self.position(node))), ())
        if source is not None and len(uses) == 1:
            i, use = uses[0]
            if (use["source"] == _table(source) and use["column"] == column.name and use["kind"] == kind
                    and (kind != "EXTRACT" or use.get("json_path_position") and not use.get("path_derivation"))):
                self.used.add(i)
                return
        self.gap("BOUND_READ_UNVERIFIED", node)

def _scalar_guard_position(a, node):
    boolean = type(node) is exp.Boolean
    if boolean and type(node.this) is bool and _only(node, {"this"}):
        position = node.meta.get("boolean_token_position")
    elif type(node) is exp.Literal and _only(node, {"this", "is_string"}):
        position = a.evidence(node)["position"]
    else:
        return None
    site = _span(position)
    if not site or not 0 <= site[0] < site[1] <= len(a.sql):
        return None
    if boolean and a.sql[site[0]:site[1]].casefold() != ("true" if node.this else "false"):
        return None
    return position


class SelectedRootReads:
    """Only attach an already emitted literal-key read to its actual root."""
    def __init__(self, protected, *, joint_enabled=False):
        self.joint_enabled = joint_enabled
        self.ports = {(p.statement, p.scope, p.slot) for p in protected[:64]}
        self.reads = {}
        self.joint_review = None
        self.all_ports = len(protected) <= 64

    def observe(self, a, event):
        try:
            self._observe(a, event)
        except (KeyError, TypeError, ValueError, AttributeError):
            self.reads.clear()
        if self.joint_enabled and self.all_ports and len(self.ports) > 1:
            try:
                from app.services.subfield_selected_key_review import capture

                self.joint_review = capture(a, event, self.ports)
            except (KeyError, TypeError, ValueError, AttributeError, RecursionError):
                self.joint_review = None

    def _observe(self, a, event):
        root = event["query"]
        if event["tree"] is not root or type(root) is not exp.Select:
            return
        scope = next((s for s in event["scope_ids"] if s.expression is root), None)
        if scope is None or scope in a.open_scopes:
            return
        from app.services.subfield import path_tokens

        selected = set()
        for port in event["ports"][scope]:
            if _key(port) not in self.ports or not 1 <= port["slot"] <= len(root.selects):
                continue
            node = _Read._unwrap(root.selects[port["slot"] - 1])
            if (type(node) not in (exp.JSONExtractScalar, exp.JSONExtract)
                    or type(_Read._unwrap(node.this)) is not exp.Column):
                continue
            tokens = path_tokens(node.expression)
            position = _span(a.evidence(node)["position"])
            if position and tokens and all(kind == "key" for kind, _ in tokens):
                selected.add((position, tuple(tokens)))
        if not selected:
            return
        matches = {}
        for i, use in enumerate(a.uses):
            position = _span(use.get("position"))
            if use["statement"] != event["statement"] or not position or use["clause"] != "SELECT":
                continue
            matches.setdefault(position, []).append(i)
        for position, tokens in selected:
            indices = matches.get(position, ())
            if len(indices) != 1:
                continue
            i = indices[0]
            row = a.uses[i]
            if (row["kind"] != "EXTRACT" or row["role"] != "VALUE" or not row.get("json_path_position")
                    or row.get("path_derivation")
                    or tuple((step["kind"], step["value"]) for step in row["path_tokens"]) != tokens):
                continue
            identity = row["source"], row["column"], tokens[0][1]
            if sum(len(text) for text in identity) <= 256 and len(self.reads) < 64:
                self.reads[identity] = i

    def publish(self, result, candidates):
        review = result.get("review") or {}
        assessment = review.get("candidate_assessment")
        if not assessment or review.get("unmatched_protected_outputs"):
            return
        entries = assessment["entries"]
        from app.services.subfield_review import _ambiguous_legacy_key, _explicit_literal_identities

        existing = {(e["source"], e["column"], e["key"]): e for e in entries}
        explicit_literals = _explicit_literal_identities(candidates)
        for candidate in candidates:
            for key in candidate["keys"]:
                identity = candidate["source"], candidate["column"], key
                if identity not in explicit_literals and _ambiguous_legacy_key(key):
                    continue
                if identity not in self.reads:
                    continue
                entry = existing.get(identity)
                if entry is not None:
                    if entry["status"] != "UNKNOWN":
                        continue
                else:
                    entry = {"source": identity[0], "column": identity[1], "key": key}
                    entries.append(entry)
                    existing[identity] = entry
                entry.update(status="OBSERVED", reason="SCOPED_VALUE_READ_OBSERVED",
                             observation_scope="SELECTED_PROTECTED_OUTPUTS",
                             use_index=self.reads[identity])
        if self.joint_review:
            from app.services.subfield_selected_key_review import publish

            publish(self.joint_review, result, candidates)
