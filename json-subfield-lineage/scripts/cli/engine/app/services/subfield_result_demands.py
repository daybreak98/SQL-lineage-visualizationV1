"""Backward demand walk from final result values and row controls."""
from __future__ import annotations
from collections import Counter
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass

from sqlglot import exp
from sqlglot.errors import OptimizeError, SqlglotError
from sqlglot.jsonpath import parse as parse_path
from sqlglot.optimizer import scope as sqlglot_scope
from sqlglot.optimizer.scope import Scope, ScopeType, build_scope

from app.services.subfield_input_order import declared_input_order
from app.services.subfield_result_parser import spark_generator_array, spark_generator_call, spark_generator_contract
from app.services.subfield_template_relations import DYNAMIC_NAMESPACE, possibly_names_source

from app.services.subfield_branch_guards import (
    carries_guards,
    conjunction,
    guarded_union_slots,
    guards_in,
    literal_guard,
    plain,
    simple_name,
)


JSON_REPARSE = ("parse", "json")


def split_part(node, *, spark_sql=None):
    """Return the string input and typed operation for a two-argument SQL split."""
    if not isinstance(node, exp.Bracket) or len(node.expressions) != 1:
        return None
    call, index = node.this, node.expressions[0]
    if (type(call) is not exp.RegexpSplit or set(call.args) != {"this", "expression"}
            or not isinstance(call.expression, exp.Literal) or not call.expression.is_string
            or not isinstance(index, exp.Literal) or not index.is_int):
        return None
    token=call.expression.meta.get("pruning_split_literal")
    if spark_sql is not None and "start" in call.expression.meta:
        token=spark_sql[call.expression.meta["start"]:call.expression.meta["end"]+1]
    if token and token.startswith('"'):
        return None
    if token and "\\" in token:
        # Preserve the actual SQL spelling across Spark string escape settings.
        return call.this, ("split_sql", (token, int(index.this)))
    return call.this, ("split_part", (call.expression.this, int(index.this)))


_READ_WITHOUT_TEXT_PROOF = "read_without_text_proof"
_GAP_WITHOUT_TEXT_PROOF = "gap_without_text_proof"
_ROOT_NULL_TEST = "root_null_test"
JSON_TUPLE_ESCAPE_GAP = "spark_json_tuple_key_escape"
SPARK_QUOTED_VALUE_GAP = "spark_double_quoted_value"
CONDITIONAL_VIEW_GAP = "conditional_view_definition"
TEMP_VIEW_REBIND_GAP = "spark_temp_view_rebinding"


def _possible_spark_column(node):
    if isinstance(node, exp.Literal) and (name := node.meta.get("pruning_possible_spark_identifier")) is not None:
        # Dots in this token are part of a single quoted name.
        return exp.Column(this=exp.to_identifier(name, quoted=True))
    return None


def _without_text_proof(mode):
    # Only new reparse evidence depends on this flag; preserve the existing
    # direct path/column reads and existing gaps across coercion.
    return _READ_WITHOUT_TEXT_PROOF if mode in {"read", _READ_WITHOUT_TEXT_PROOF} else _GAP_WITHOUT_TEXT_PROOF


@dataclass(frozen=True)
class _HiveMemberLookup:
    anchor: exp.Expression
    selectors: tuple


def _hive_lookup_selectors(evidence):
    return evidence.selectors if isinstance(evidence, _HiveMemberLookup) else ()


def _opaque_call_site(node):
    if not isinstance(node, exp.Anonymous) or not isinstance(node.this, (str, exp.Identifier)):
        return None
    line = node.meta.get("line")
    if type(line) is not int or line < 1:
        return None
    names = [node.name]
    if isinstance(node.parent, exp.Dot) and node.parent.expression is node:
        prefix = node.parent.this
        if isinstance(prefix, exp.Dot) and isinstance(prefix.expression, exp.Identifier):
            names.insert(0, prefix.expression.name)
            prefix = prefix.this
        if not isinstance(prefix, exp.Identifier):
            return None
        names.insert(0, prefix.name)
    if all(len(name) <= 64 and simple_name(name) for name in names):
        return ".".join(names), line
    return None


def _name(x):
    return str(x or "").strip().replace(chr(96), "").replace('"', "").lower()


def _table_parts(t):
    return tuple(_name(p.name) for p in t.parts)


def _table(t):
    return ".".join(_table_parts(t))


def _tokens(node):
    """Return the modeled path prefix and whether the entire path is modeled."""
    if isinstance(node, exp.Literal) and node.is_string:
        try:
            node = parse_path(node.this)
        except (SqlglotError, ValueError):
            return (), False
    if not isinstance(node, exp.JSONPath) or not node.expressions or not isinstance(node.expressions[0], exp.JSONPathRoot):
        return (), False
    out = []
    for p in node.expressions[1:]:
        if isinstance(p, exp.JSONPathKey) and isinstance(p.this, str):
            out.append(("key", p.this))
        elif isinstance(p, exp.JSONPathSubscript) and type(p.this) is int and p.this >= 0:
            out.append(("index", p.this))
        elif isinstance(p, exp.JSONPathSubscript) and isinstance(p.this, exp.JSONPathWildcard):
            out.append(("any_element", None))
        else:
            return tuple(out), False
    return tuple(out), True


def _nonnull_operand(term):
    test = plain(term.this) if isinstance(term, exp.Not) else None
    return plain(test.this) if isinstance(test, exp.Is) and isinstance(test.expression, exp.Null) else None


def _native_json_nonnull_column(term):
    first = value = _nonnull_operand(term)
    while isinstance(value, exp.JSONExtractScalar) and value.meta.get("pruning_json_text_extraction"):
        if "pruning_native_path_gap" in value.meta:
            return None
        keys, exact = _tokens(value.expression)
        if not exact or not keys or any(kind != "key" for kind, _ in keys):
            return None
        value = plain(value.this)
    if value is not first and isinstance(value, exp.Column) and not value.is_star:
        return value
    return None


def _where_without_implied_empty_checks(predicate):
    terms = tuple(conjunction(predicate))
    if len(terms) < 2:
        return None
    nonempty = {column for term in terms if (column := _native_json_nonnull_column(term)) is not None}
    if not nonempty:
        return None
    kept = []
    for term in terms:
        # Raw NULL also cannot yield a non-null result from this lookup.
        operand = _nonnull_operand(term)
        if isinstance(operand, exp.Column) and operand in nonempty:
            continue
        if isinstance(term, exp.NEQ):
            left, right = plain(term.this), plain(term.expression)
            if isinstance(left, exp.Literal):
                left, right = right, left
            # The same native named lookup cannot succeed on either of
            # these inputs. Only a non-null test in the same AND proves
            # this comparison redundant; OR must remain opaque here.
            if (isinstance(left, exp.Column) and left in nonempty
                    and isinstance(right, exp.Literal) and right.is_string
                    and right.meta.get("pruning_plain_text_literal") and right.this in {"", "{}"}):
                continue
        kept.append(term)
    return kept if len(kept) != len(terms) else None


def _shared_lateral_aliases(query):
    """Find generated aliases whose spelling is not used as a qualifier.

    Hive can expose named LATERAL VIEW columns beside a regular relation
    with the same alias. SQLGlot puts both into one mapping. Renaming only an
    unreferenced generator alias preserves exposed column names and order.
    Ordinary duplicate relation aliases and qualified uses stay untouched.
    """
    for select in query.find_all(exp.Select):
        laterals = select.args.get("laterals") or ()
        if not laterals:
            continue
        from_ = select.args.get("from_")
        sources = ([from_.this] if from_ is not None else []) + [
            j.this for j in select.args.get("joins") or ()
        ]
        source_names = [_name(source.alias_or_name) for source in sources]
        if len(source_names) != len(set(source_names)):
            continue
        used_qualifiers = {
            _name(part.name)
            for column in select.find_all(exp.Column)
            for part in column.parts[:-1]
        }
        for lateral in laterals:
            alias = lateral.args.get("alias")
            name = _name(lateral.alias)
            if (lateral.args.get("view") and isinstance(alias, exp.TableAlias)
                    and alias.columns and name in source_names and name not in used_qualifiers):
                yield alias


def _result_query(statement):
    query = statement.expression if isinstance(statement, (exp.Insert, exp.Create)) else statement
    while isinstance(query, exp.Subquery):
        query = query.this
    if not isinstance(query, exp.Query):
        return None

    # Hive/Spark put WITH that precedes INSERT on the write statement, not
    # on the SELECT/UNION. Keep it in scope without treating the sink as input.
    outer_with = statement.args.get("with_") if isinstance(statement, (exp.Insert, exp.Create)) else None
    if outer_with is None and next(_shared_lateral_aliases(query), None) is None:
        return query
    query = query.copy()
    if outer_with is not None:
        if query.args.get("with_") is not None:
            # Separate names at the two levels are lexical, not merged.
            query = exp.select("*").from_(query.subquery("_lineage_insert_input", copy=False), copy=False)
        query.set("with_", outer_with.copy())

    aliases = list(_shared_lateral_aliases(query))
    if aliases:
        used = {_name(node.name) for node in query.find_all(exp.Identifier)}
        suffix = 0
        for alias in aliases:
            while True:
                name = f"_lineage_lateral_{suffix}"
                suffix += 1
                if name not in used:
                    break
            alias.set("this", exp.to_identifier(name))
            used.add(name)
    return query


@dataclass(frozen=True)
class _AliasReference:
    """Visible names on one FROM reference. The shared CTE/view keeps its own names."""
    source: Scope
    outer_columns: tuple

    @property
    def expression(self):
        return self.source.expression


@dataclass(frozen=True)
class _OutputSlot:
    name: str | None
    projection: exp.Expression
    position_only: bool = False
    generator_index: int | None = None


def _is_projected_generator(projection):
    return spark_generator_contract(projection) is not None


def _output_slots(query):
    for projection in query.selects:
        contract = spark_generator_contract(projection)
        if contract is None:
            yield _OutputSlot(None if projection.is_star else projection.alias_or_name, projection)
            continue
        if isinstance(projection, exp.Aliases):
            names = [alias.name for alias in projection.expressions]
        elif projection.alias:
            names = [projection.alias]
        else:
            names = contract.columns or (None,)
        known_slots = contract.columns is not None and len(names) == len(contract.columns)
        for index, name in enumerate(names):
            yield _OutputSlot(name, projection, known_slots and contract.has_position and index == 0,
                              index if known_slots else None)


def _control_slots(control):
    """Only bare sort/group keys can denote output positions, never operands."""
    if isinstance(control, (exp.Group, exp.GroupingSets, exp.Rollup, exp.Cube, exp.Tuple)):
        for item in control.iter_expressions():
            value = plain(item)
            if isinstance(value, (exp.GroupingSets, exp.Rollup, exp.Cube, exp.Tuple)):
                yield from _control_slots(value)
            else:
                yield value
    else:
        for item in control.expressions:
            yield plain(item.this if isinstance(item, exp.Ordered) else item)


def _result_scopes(root):
    scopes = list(root.traverse())
    # Use the same branch traversal as upstream, without depending on a
    # private import at startup. If unavailable, evaluation records a gap
    # for the missing scalar scope instead of certifying a negative.
    traverse_branch = getattr(sqlglot_scope, "_traverse_scope", None)
    if not callable(traverse_branch):
        return scopes
    registered = {id(scope.expression) for scope in scopes}
    for scope in scopes:
        if not isinstance(scope.expression, exp.UDTF):
            continue
        # SQLGlot descends into a direct LATERAL subquery, but stops at a
        # generator expression. A scalar query inside its arguments still
        # belongs to this scope, with its existing CTEs and correlation rules.
        for node in scope.expression.walk(prune=lambda item: isinstance(item, exp.Query)):
            if not isinstance(node, exp.Query) or id(node.unnest()) in registered:
                continue
            nested = list(traverse_branch(scope.branch(node, scope_type=ScopeType.SUBQUERY)))
            if nested:
                scope.subquery_scopes.append(nested[-1])
                scopes.extend(nested)
                registered.update(id(child.expression) for child in nested)
    return scopes


def _join_steps(query):
    """Yield each JOIN with the visible inputs of its left and right operands.

    SQLGlot stores joins inside an unaliased parenthesized group on its table
    or wrapper. A SELECT or aliased group instead owns its own child scope.
    Match Scope.references by node identity, not the spelling of an alias.
    """
    def visit(node):
        if isinstance(node, exp.Select):
            from_ = node.args.get("from_")
            if from_ is None:
                return []
            left = yield from visit(from_.this)
        elif (isinstance(node, exp.Subquery) and not node.alias and not node.args.get("pivots")
              and not isinstance(node.this, exp.UNWRAPPED_QUERIES)):
            left = yield from visit(node.this)
        else:
            left = [id(node if node.args.get("pivots") else node.unnest())]
        for join in node.args.get("joins") or ():
            right = yield from visit(join.this)
            yield join, left, right
            if not join.is_semi_or_anti_join:
                left.extend(right)
        return left

    if isinstance(query, (exp.Select, exp.Table, exp.Subquery)):
        yield from visit(query)


def scope_inputs(scope):
    """Return SELECT bindings and all row inputs, keyed by reference identity."""
    # SQLGlot deliberately excludes SEMI/ANTI right inputs from
    # selected_sources. They still control row membership. Repeated
    # aliases on separate SEMI/ANTI joins must retain distinct bindings.
    hidden = {key for join, _, right in _join_steps(scope.expression)
              if join.is_semi_or_anti_join for key in right}
    if not hidden and not isinstance(scope.expression, exp.Table):
        selected = scope.selected_sources
        inputs = {id(node): (name, node, source) for name, (node, source) in selected.items()}
    else:
        selected, inputs = {}, {}
        refs = list(scope.references)
        if isinstance(scope.expression, exp.Table):
            # SQLGlot omits the leftmost table of an aliased JOIN group
            # from references when that same table is the scope root.
            refs.insert(0, (scope.expression.alias_or_name, scope.expression))
        children = {id(s.expression): s for s in (*scope.derived_table_scopes, *scope.udtf_scopes)}
        for name, node in refs:
            child = children.get(id(node))
            if child is not None:
                source = child
            elif isinstance(node, exp.Table):
                source = scope.cte_sources.get(node.name, node) if not node.db else node
            else:
                raise OptimizeError("Unresolved JOIN input")
            inputs[id(node)] = (name, node, source)
            if id(node) not in hidden:
                if name in selected:
                    raise OptimizeError("Duplicate JOIN alias")
                selected[name] = (node, source)
        if not hidden.issubset(inputs):
            raise OptimizeError("Missing SEMI/ANTI input")
    return selected, inputs


def join_bindings(scope, inputs):
    """Pair each JOIN with the operand references visible to its predicate."""
    for join, left, right in _join_steps(scope.expression):
        visible = {}
        for ref in (*left, *right):
            if ref not in inputs or _name(inputs[ref][0]) in visible:
                visible = {}
                break
            alias, node, source = inputs[ref]
            visible[_name(alias)] = (node, source)
        yield join, visible


class _Walker:
    def __init__(self, source, column, schemas, exact_temp_names=(), udf_fields=(), *, spark=False):
        self.target, self.column = _name(source), _name(column)
        self.schemas, self.schema_spellings = {}, {}
        self.input_orders = {}
        self.slot_layouts = {}
        schema_counts = Counter(_name(key) for key in (schemas or {})) if spark else {}
        for table, spec in (schemas or {}).items():
            columns = spec.get("columns") if isinstance(spec, Mapping) else spec
            if not isinstance(columns, (Mapping, list, tuple, set)):
                continue
            complete = (isinstance(spec, Mapping) and spec.get("complete") is True
                        and all(isinstance(spec.get(k), str) and spec[k].strip()
                                for k in ("version", "evidence")))
            spellings = [c.get("name") if isinstance(c, Mapping) else c for c in columns]
            self.schemas[_name(table)] = ({_name(c) for c in spellings}, complete)
            self.schema_spellings[_name(table)] = {c for c in spellings if isinstance(c, str)}
            if (spark and complete and spec.get("select_star_order") and schema_counts[_name(table)] == 1
                    and isinstance(columns, list) and len(self.schemas[_name(table)][0]) == len(columns)
                    and all(isinstance(c, str) and simple_name(c) for c in columns)):
                order = declared_input_order(spec["select_star_order"], spec["version"], self.schemas[_name(table)][0])
                if order:
                    self.input_orders[table] = tuple(_name(c) for c in order)
        self.ambiguous_target = False
        self.reads, self.gaps = [], []
        self.scopes, self.definitions, self.links = {}, {}, {}
        self.spark_local_views = {}
        self.exact_temp_names = exact_temp_names
        self.conditional_views, self.conditional_links = {}, {}
        self.view_clock = None
        self.view_versions, self.view_names, self.view_refs, self.captured_at = {}, {}, {}, {}
        self.task = 0
        self.rows_seen, self.values_seen, self.slots_seen, self.binding = set(), set(), set(), set()
        self.found = False
        self.selected, self.uncertain_scopes = {}, set()
        self.row_inputs, self.join_context = {}, {}
        self.direct_result_scopes = set()
        # Diagnostic-only state. Never wrap the existing evidence: Hive's
        # member lookup and reparse checks need the original anchor and tags.
        self.opaque_inputs = {}
        # A bound path can survive a nested wrapper even when there is no
        # longer an exact UDF argument location to report.
        self.opaque_paths = set()
        self._active_opaque_input = None
        self.udf_fields = udf_fields
        self.udf_field_sites = set()

    @contextmanager
    def _at_opaque_input(self, located):
        previous = self._active_opaque_input
        self._active_opaque_input = located
        try:
            yield
        finally:
            self._active_opaque_input = previous

    @contextmanager
    def _at_view_time(self, position):
        previous, self.view_clock = self.view_clock, position
        try:
            yield
        finally:
            self.view_clock = previous

    def _temp_name(self, table):
        folded = _table(table)
        return table.name if (self.task, folded) in self.exact_temp_names else folded

    def _view_version(self, relation):
        if self.view_clock is None:
            return None
        versions = self.view_versions.get(self.view_refs.get(id(relation)), ())
        return next((r for r in reversed(versions) if r[0] < self.view_clock), None)

    def note(self, path, node, reason, gap=False, *, root_null_test=False):
        direct_hive_lookup = bool(path and path == _hive_lookup_selectors(node))
        if isinstance(node, _HiveMemberLookup):
            node = node.anchor
        line = next((n.meta["line"] for n in node.walk() if n.meta.get("line")), None) if node is not None else None
        evidence = self.gaps if gap else self.reads
        if gap and node is not None and "pruning_possible_spark_identifier" in node.meta:
            reason = SPARK_QUOTED_VALUE_GAP
        row = dict(path=path, line=line, reason=reason)
        if direct_hive_lookup:
            row["hive_member_lookup"] = True
        if root_null_test and not path and not gap:
            row["root_null_test"] = True
        if row not in evidence:
            evidence.append(row)

    def register(self, query):
        try:
            root = build_scope(query)
            scopes = _result_scopes(root) if root is not None else ()
        except OptimizeError:
            return None
        if root:
            for scope in scopes:
                self.scopes[id(scope.expression)] = scope
                try:
                    selected, inputs = scope_inputs(scope)
                except OptimizeError:
                    # Duplicate relation aliases cannot bind a column safely.
                    # Defer the gap until this scope affects an actual result.
                    self.uncertain_scopes.add(id(scope))
                    continue
                self.selected[id(scope)] = selected
                self.row_inputs[id(scope)] = inputs
                for _, _, source in inputs.values():
                    if not isinstance(source, exp.Table):
                        continue
                    name = _table(source)
                    local = (self.spark_local_views.get(self._temp_name(source))
                             if len(source.parts) == 1 and DYNAMIC_NAMESPACE not in source.meta else None)
                    definition = local or self.definitions.get(name)
                    if definition is not None:
                        self.links[id(source)] = definition
                        if name := self.view_names.get(id(definition)):
                            self.view_refs[id(source)] = name
                    elif self.conditional_views:
                        parts = _table_parts(source)
                        for view, declaration in self.conditional_views.items():
                            # An omitted database/catalog can be the same
                            # object, but doesn't prove an exact binding.
                            n = min(len(parts), len(view))
                            if n and parts[-n:] == view[-n:]:
                                self.conditional_links[id(source)] = declaration
                                break
        return root

    def _note_conditional_view(self, relation):
        declaration = self.conditional_links.get(id(relation))
        if declaration is None:
            return False
        self.note((), declaration, CONDITIONAL_VIEW_GAP, True)
        return True

    def sources(self, scope):
        if id(scope) in self.uncertain_scopes:
            return {}
        if id(scope) in self.join_context:
            return self.join_context[id(scope)]
        relations = {_name(k): self._linked_source(s) for k, s in scope.lateral_sources.items()}
        relations.update({_name(k): self._reference_source(node, s)
                          for k, (node, s) in self.selected[id(scope)].items()})
        return relations

    def _reference_source(self, node, source):
        source = self._linked_source(source)
        if isinstance(source, Scope) and isinstance(node, exp.Table) and node.alias_column_names:
            return _AliasReference(source, tuple(node.alias_column_names))
        return source

    def row_sources(self, scope):
        for source in scope.lateral_sources.values():
            yield self._linked_source(source)
        for _, _, source in self.row_inputs.get(id(scope), {}).values():
            yield self._linked_source(source)

    def _linked_source(self, source):
        version = self._view_version(source)
        return version[1] if version is not None else self.links.get(id(source), source)

    def target_match(self, table):
        if (parts := table.meta.get(DYNAMIC_NAMESPACE)) is not None:
            return -1 if possibly_names_source(parts, self.target) else 0
        other = _table(table)
        if other == self.target or ("." not in self.target and other.rsplit(".", 1)[-1] == self.target):
            return -1 if self.ambiguous_target else 1
        return -1 if self.target.endswith("." + other) else 0

    @staticmethod
    def branches(scope):
        return getattr(scope, "set_operation_scopes", getattr(scope, "union_scopes", []))

    @staticmethod
    def names(scope):
        return ([_name(x) for x in scope.outer_columns] if scope.outer_columns else
                [None if out.name is None else _name(out.name) for out in _output_slots(scope.expression)])

    def star_sources(self, scope, projection):
        qualifier = _name(projection.table) if isinstance(projection, exp.Column) else ""
        return [s for k, s in self.sources(scope).items() if not qualifier or k == qualifier]

    def can_bind(self, relation, name):
        if isinstance(relation, _AliasReference):
            return name in self.names(relation)
        capture = self.captured_at.get(id(relation))
        if capture is not None and capture != self.view_clock:
            with self._at_view_time(capture):
                return self.can_bind(relation, name)
        if isinstance(relation, exp.Table):
            if aliases := relation.alias_column_names:
                # An alias list replaces the visible column names even when
                # we lack the order needed to map them back to storage.
                return name in {_name(alias) for alias in aliases}
            columns, complete = self.schemas.get(_table(relation), (set(), False))
            if name in columns or (self.target_match(relation) and name == self.column):
                return True
            return False if complete else None
        key = id(relation), name, self.view_clock
        if key in self.binding:
            return None
        self.binding.add(key)
        try:
            if isinstance(relation.expression, exp.Table) and not relation.outer_columns:
                # An aliased JOIN group exports the visible input slots.
                choices = [self.can_bind(r, name) for r in self.sources(relation).values()]
                return True if True in choices else None if None in choices else False
            names = self.names(relation)
            if name in names:
                return True
            if None in names:
                results = [self.can_bind(r, name) for p in relation.expression.selects if p.is_star
                           for r in self.star_sources(relation, p)]
                if True in results:
                    return True
                if None in results or any(
                    out.name is None and not out.projection.is_star for out in _output_slots(relation.expression)
                ):
                    return None
            return False
        finally:
            self.binding.remove(key)

    def exact_udf_column(self, scope, node):
        """Bind a plain argument through unique, whole-column projection aliases."""
        for _ in range(32):
            node = plain(node)
            if not isinstance(node, exp.Column) or node.is_star or node.db or node.catalog:
                return False
            name = _name(node.name)
            sources = self.sources(scope)
            if node.table:
                relation = sources.get(_name(node.table))
            else:
                choices = [rel for rel in sources.values() if self.can_bind(rel, name) is not False]
                relation = choices[0] if len(choices) == 1 else None
            if isinstance(relation, exp.Table):
                columns, complete = self.schemas.get(_table(relation), (set(), False))
                return (name == self.column and _table_parts(relation) == tuple(self.target.split("."))
                        and self.target_match(relation) == 1 and not relation.alias_column_names
                        and (not complete or name in columns))
            if (not isinstance(relation, Scope) or type(relation.expression) is not exp.Select
                    or relation.outer_columns or any(p.is_star for p in relation.expression.selects)):
                return False
            choices = [p for p in relation.expression.selects if _name(p.alias_or_name) == name]
            if len(choices) != 1:
                return False
            scope, node = relation, choices[0]
        return False

    def _physical_order(self, relation):
        if DYNAMIC_NAMESPACE in relation.meta or not all(simple_name(p.name) for p in relation.parts):
            return None
        return self.input_orders.get(".".join(part.name for part in relation.parts))

    def _physical_alias_slot(self, relation, slot):
        order = self._physical_order(relation)
        aliases = relation.alias_column_names
        if not order or len(aliases) != len(order) or not all(simple_name(a) for a in aliases):
            return None
        folded = [_name(a) for a in aliases]
        if len(set(folded)) != len(folded) or slot not in folded:
            return None
        return order[folded.index(slot)]

    def _excluded_input(self, relation, exclusions):
        if not isinstance(relation, exp.Table):
            return False
        if relation.alias_column_names:
            return any(self._physical_alias_slot(relation, name) == self.column for name in exclusions)
        return self.column in exclusions

    def relation(self, relation, slot, path, mode, evidence, reason):
        if isinstance(relation, _AliasReference):
            self.select(relation.source, slot, path, mode, evidence, reason,
                        reference_columns=relation.outer_columns)
        elif isinstance(relation, Scope):
            self.select(relation, slot, path, mode, evidence, reason)
        elif self._note_conditional_view(relation):
            return
        elif match := self.target_match(relation):
            if slot is not None and relation.alias_column_names:
                slot = self._physical_alias_slot(relation, slot)
                if slot is None:
                    self.note(path, evidence, "unverified_table_column_order", True)
                    return
            if slot is not None and slot != self.column:
                return
            exact = match == 1
            if not exact:
                reason = ("unresolved_source_namespace" if DYNAMIC_NAMESPACE in relation.meta
                          else "unqualified_source")
            gap = not exact or mode not in {"read", _READ_WITHOUT_TEXT_PROOF, _ROOT_NULL_TEST}
            self.note(path, evidence, reason, gap, root_null_test=mode == _ROOT_NULL_TEST)
            if exact and mode == "opaque" and path and slot == self.column:
                self.opaque_paths.add(path)
            site = self._active_opaque_input
            if exact and mode == "opaque" and path and site is not None:
                function, line, argument, context = site
                if context == reason:
                    self.opaque_inputs.setdefault(path, (function, line, argument))

    @staticmethod
    def _is_plain_text_value(node):
        node = plain(node)
        return (node is None or isinstance(node, exp.Null)
                or isinstance(node, exp.Literal) and node.meta.get("pruning_plain_text_literal")
                or isinstance(node, exp.JSONExtractScalar) and node.meta.get("pruning_json_text_extraction"))

    def _set_slot_is_text(self, branches, slot):
        for branch in branches:
            if not isinstance(branch.expression, exp.Select):
                return False
            outputs = list(_output_slots(branch.expression))
            if any(out.name is None for out in outputs):
                return False
            if isinstance(slot, str):
                matches = [out for name, out in zip(self.names(branch), outputs) if name == slot]
            elif isinstance(slot, int) and 0 <= slot < len(outputs):
                matches = [outputs[slot]]
            else:
                return False
            if len(matches) != 1:
                return False
            out = matches[0]
            contract = spark_generator_contract(out.projection)
            tuple_text = out.generator_index is not None and contract is not None and contract.values == "tuple"
            if not tuple_text and not self._is_plain_text_value(out.projection):
                return False
        return True

    def _slot_layout(self, scope):
        """Cumulative output widths, without materializing repeated nested stars."""
        key = id(scope), self.view_clock
        if key in self.slot_layouts:
            return self.slot_layouts[key]
        self.slot_layouts[key] = None  # recursive references have no proven width here
        if not isinstance(scope.expression, exp.Select) or id(scope) in self.uncertain_scopes:
            return None
        layout, end = [], 0
        for out in _output_slots(scope.expression):
            p = out.projection
            relation = order = None
            if p.is_star:
                star = p.this if isinstance(p, exp.Column) else p
                candidates = self.star_sources(scope, p)
                # A bare join star can merge/reorder USING columns. Modified
                # stars also need a separate proof of the exported order.
                if len(candidates) != 1 or any(star.args.values()):
                    return None
                relation = candidates[0]
                if isinstance(relation, exp.Table):
                    order = self._physical_order(relation)
                    if not order:
                        return None
                    aliases = relation.alias_column_names
                    if aliases:
                        if len(aliases) != len(order):
                            return None
                        order = tuple(_name(name) for name in aliases)
                    end += len(order)
                elif relation.outer_columns:
                    end += len(relation.outer_columns)
                else:
                    nested = self._slot_layout(relation)
                    if not nested:
                        return None
                    end += nested[-1][0]
            else:
                if out.name is None or (_is_projected_generator(p) and out.generator_index is None):
                    return None
                end += 1
            layout.append((end, out, relation, order))
        self.slot_layouts[key] = layout
        return layout

    def select(self, scope, slot=None, path=(), mode="read", evidence=None, reason="final_projection",
               *, reference_columns=()):
        capture = self.captured_at.get(id(scope))
        if capture is not None and capture != self.view_clock:
            with self._at_view_time(capture):
                return self.select(scope, slot, path, mode, evidence, reason, reference_columns=reference_columns)
        if mode == _ROOT_NULL_TEST and (slot is None or path or not isinstance(scope.expression, exp.Select)):
            mode = "read"
        key = id(scope), slot, path, mode, reason, _hive_lookup_selectors(evidence), self.view_clock, reference_columns
        if key in self.slots_seen:
            return
        self.slots_seen.add(key)
        query = scope.expression
        self.rows(scope, mode)
        if id(scope) in self.uncertain_scopes:
            return
        branches = self.branches(scope)
        # Resolve the consumer's names to producer ordinals before looking
        # through '*'. A name may coincide with a different input slot.
        aliases = reference_columns or scope.outer_columns
        if slot is not None and aliases and (isinstance(query, exp.Select) or reference_columns):
            names = [_name(a) for a in aliases]
            if (len(set(names)) != len(names) or (isinstance(slot, str) and slot not in names)
                    or (scope.outer_columns and len(scope.outer_columns) != len(names))
                    or (branches and len(self.names(scope)) != len(names))):
                self.select(scope, None, path, "gap", evidence, "unbound_output_slot")
                return
            if isinstance(slot, str):
                slot = names.index(slot)
        if branches:
            if isinstance(slot, str):
                names = self.names(scope)
                if slot in names and None not in names:
                    slot = names.index(slot)
                else:
                    slot, mode = None, "gap"
            if isinstance(slot, int) and any(None in self.names(s) for s in branches):
                slot, mode = None, "gap"
            if query.args.get("by_name") and slot is not None:
                slot = self.names(scope)[slot] if isinstance(slot, int) and 0 <= slot < len(self.names(scope)) else None
            if path and not self._set_slot_is_text(branches, slot):
                mode = _without_text_proof(mode)
            for branch in branches:
                self.select(branch, slot, path, mode, evidence, reason)
            return
        if isinstance(query, exp.Lateral):
            call = query.this
            keys = call.meta.get("pruning_json_tuple_keys") if self.native_json_tuple(call) else None
            if keys is None:
                self.value(call, scope, (), "opaque", evidence, reason)
                return
            names = self.names(scope)
            for n in range(len(keys)):
                if slot in (None, n, names[n] if n < len(names) else None):
                    self._json_tuple_slot(call, n, keys[n], scope, path, mode, evidence, reason)
            return
        if isinstance(query, exp.Table):
            # An aliased parenthesized group has a table-rooted Scope and
            # no SELECT list. Keep its implicit projection separate from ON.
            visible = list(self.sources(scope).values())
            if slot is not None and (scope.outer_columns or isinstance(slot, int)):
                slot, mode, reason = None, "gap", "unbound_output_slot"
            if slot is not None:
                visible = [r for r in visible if self.can_bind(r, slot) is not False]
                if len(visible) > 1:
                    mode, reason = "gap", "ambiguous_relation_scope"
            for relation in visible:
                self.relation(relation, slot, path, mode, evidence or query, reason)
            return
        if not isinstance(query, exp.Select):
            return
        if isinstance(slot, int):
            layout = self._slot_layout(scope)
            if not layout and not aliases:
                # ORDER/GROUP BY n can use a fixed prefix even when a later
                # star has no known width.
                for i, out in enumerate(_output_slots(query)):
                    if out.name is None or (_is_projected_generator(out.projection) and out.generator_index is None):
                        break
                    if i == slot:
                        if not out.position_only:
                            self._projected_value(out, scope, path, mode, evidence, reason)
                        return
            if not layout or not 0 <= slot < layout[-1][0] or (aliases and len(aliases) != layout[-1][0]):
                self.select(scope, None, path, "gap", evidence, "unbound_output_slot")
                return
            start = 0
            for end, out, relation, order in layout:
                if slot < end:
                    if relation is not None:
                        member = order[slot - start] if order else slot - start
                        self.relation(relation, member, path, mode, evidence or out.projection, reason)
                    elif not out.position_only:
                        self._projected_value(out, scope, path, mode, evidence, reason)
                    break
                start = end
            return
        outputs = list(_output_slots(query))
        explicit = {n for n, name in enumerate(self.names(scope)) if slot is not None and slot == name}
        for n, out in enumerate(outputs):
            if out.position_only:
                # Position depends on row generation, not element contents.
                continue
            p = out.projection
            if p.is_star:
                star = p.this if isinstance(p, exp.Column) else p
                exclusions = {
                    _name(node.name) for node in star.args.get("except_") or []
                    if isinstance(node, exp.Column) and not node.table and not node.is_star
                }
                for relation in self.star_sources(scope, p):
                    if slot in exclusions or (slot is None and self._excluded_input(relation, exclusions)):
                        continue
                    binding = True if slot is None else self.can_bind(relation, slot)
                    if binding is False or (explicit and binding is not True):
                        continue
                    self.relation(relation, slot, path, "gap" if explicit or any(star.args.values()) else mode,
                                  evidence or p, reason)
            elif slot is None or n in explicit:
                self._projected_value(out, scope, path, mode, evidence, reason)
            elif isinstance(slot, str) and out.name is None:
                self.value(p, scope, path, "opaque", evidence, reason)

    def _projected_value(self, out, scope, path, mode, evidence, reason, *, alias_operand=False):
        if out.position_only:
            return
        p = out.projection
        contract = spark_generator_contract(p)
        if contract is not None:
            index = out.generator_index
            call = spark_generator_call(p)
            if index is not None and contract.values == "tuple":
                self._json_tuple_slot(call, index, contract.tuple_keys[index], scope, path, mode, evidence, reason)
                return
            if index is not None and contract.values == "inline":
                for struct in spark_generator_array(call).expressions:
                    self.value(struct.expressions[index].expression, scope, path, mode, evidence or call, reason)
                return
            if index is not None and contract.values == "tvf_array":
                # The value is an element, not the original array; do not
                # treat a later JSON path as a selector on that original input.
                self.value(spark_generator_array(call), scope, (), "opaque" if path else mode,
                           evidence or call, reason)
                return
            if index is not None and contract.values == "stack":
                for value in call.expressions[index::len(contract.columns)]:
                    self.value(value, scope, path, mode, evidence or call, reason)
                return
            if contract.values == "opaque" or contract.columns is not None and index is None:
                mode = "opaque"
        value = p.this if alias_operand and isinstance(p, exp.Alias) else p
        self.value(value, scope, path, mode, evidence, reason)

    def _json_tuple_slot(self, call, index, possible_keys, scope, path, mode, evidence, reason):
        args = call.expressions
        if possible_keys is None:
            self.extract(args[0], args[index + 1], scope, path, mode, evidence or call, reason, key_literal=True,
                         json_text_result=True, native_path_gap=((), "dynamic_json_key"))
            return
        single = len(possible_keys) == 1
        gap_mode = (_GAP_WITHOUT_TEXT_PROOF if mode in {_READ_WITHOUT_TEXT_PROOF, _GAP_WITHOUT_TEXT_PROOF}
                    else "gap")
        for key in possible_keys:
            self.extract(args[0], exp.Literal.string(key), scope, path, mode if single else gap_mode,
                         evidence or call, reason if single else JSON_TUPLE_ESCAPE_GAP,
                         key_literal=True, json_text_result=True)

    def qualified_col(self, node, scope, path, mode, evidence, reason):
        name, qualifier = _name(node.name), _name(node.table)
        parts = tuple(_name(part.name) for part in node.parts)
        visible = []
        current = scope
        while current is not None:
            sources = self.sources(current)
            visible.append(sources)
            if qualifier in sources:
                relation = sources[qualifier]
                # Multi-part relation references also need to agree on the
                # physical name's namespace; an alias alone is insufficient.
                if not node.db or (isinstance(relation, exp.Table)
                        and _name(relation.db) == _name(node.db)
                        and (not node.catalog or _name(relation.catalog) == _name(node.catalog))):
                    self.relation(relation, name, path, mode, evidence or node, reason)
                    return

            # SQLGlot represents some struct/column field accesses as
            # Columns with a table component. A known input struct slot can
            # be traced, but MIN(struct) and other opaque transforms do not
            # justify claiming a particular input field is definitely read.
            if len(parts) >= 3 and parts[0] in sources:
                explicit, carrier = sources[parts[0]], parts[1]
                carriers = [explicit] if self.can_bind(explicit, carrier) is not False else []
            else:
                carrier = parts[0]
                carriers = [r for r in sources.values() if self.can_bind(r, carrier) is True]
            if carriers:
                for relation in carriers:
                    self.relation(relation, carrier, (), "gap", evidence or node, "qualified_struct_field")
                return
            current = (current.parent if current.can_be_correlated
                       or isinstance(current.expression, exp.Lateral) else None)

        # A required unresolved reference isn't proof that a same-named
        # input is unused. Don't contaminate unrelated carriers or sources.
        for sources in visible:
            for relation in sources.values():
                if self.can_bind(relation, name) is not False:
                    self.relation(relation, name, (), "gap", evidence or node, "unresolved_result_column")

    def lateral_prefix(self, scope):
        """Use the FROM order, not SQLGlot's partial lateral_sources snapshot."""
        owner = scope.parent
        if owner is not None and isinstance(owner.expression, exp.Select) and id(owner) in self.selected:
            query = owner.expression
            from_ = query.args.get("from_")
            roots = ([from_.this] if from_ is not None else []) + [
                join.this for join in query.args.get("joins") or ()
            ] + list(query.args.get("laterals") or ())
            stack = list(reversed(roots))
            seen = set()
            while stack:
                relation = stack.pop()
                if relation is scope.expression:
                    return [self._reference_source(node, source) for node, source
                            in self.selected[id(owner)].values() if id(node) in seen], True
                seen.add(id(relation))
                children = []
                if isinstance(relation, exp.Subquery):
                    inner = relation.this
                    if isinstance(inner, exp.Subquery) or not isinstance(inner, exp.Query):
                        # Keep walking through nested parentheses on a join
                        # group, including each wrapper's own attached joins.
                        children.append(inner)
                    else:
                        # SQLGlot may index the derived table by its inner
                        # query node. Its private FROM sources stay hidden.
                        seen.add(id(inner))
                children.extend(join.this for join in relation.args.get("joins") or ())
                stack.extend(reversed(children))
        # Some unsupported FROM layouts have no provable syntactic prefix.
        # Retain solely path-local uncertainty for their feasible bindings.
        possible = list(self.sources(scope).values())
        if owner is not None:
            possible.extend(self.sources(owner).values())
        return list({id(relation): relation for relation in possible if relation is not scope}.values()), False

    def unqualified_bindings(self, scope, name):
        """Collect viable bindings up to the first scope that owns the column."""
        has_nearer_bindings = False
        candidates = []
        correlated_overlap = False
        while scope is not None:
            lateral_scope = isinstance(scope.expression, exp.Lateral)
            visible, certain_order = (self.lateral_prefix(scope) if lateral_scope
                                      else (self.sources(scope).values(), True))
            bindings = [(relation, self.can_bind(relation, name)) for relation in visible]
            bindings = [(relation, certainty if certain_order else None)
                        for relation, certainty in bindings if certainty is not False]
            lateral = [(relation, certainty) for relation, certainty in bindings
                       if isinstance(relation, Scope) and isinstance(relation.expression, exp.Lateral)]
            if lateral and name != self.column and all(
                isinstance(relation, exp.Table) or isinstance(relation.expression, exp.Lateral)
                for relation, _ in bindings
            ):
                bindings = lateral
            if bindings:
                correlated_overlap |= has_nearer_bindings or not certain_order
                has_nearer_bindings = True
                candidates.extend(relation for relation, _ in bindings)
            # A confirmed local column shadows the outer scopes. With only
            # possible matches (incomplete column lists), continue looking.
            if any(certainty is True for _, certainty in bindings):
                break
            if lateral_scope:
                # The owner prefix has been considered; any later JOINs
                # in that SELECT are not visible inside this lateral scope.
                owner = scope.parent
                scope = owner.parent if owner and owner.can_be_correlated else None
            else:
                scope = scope.parent if scope.can_be_correlated else None
        return candidates, correlated_overlap

    def col(self, node, scope, path, mode, evidence, reason, alias_first, *, projection_site=None):
        name, qualifier = _name(node.name), _name(node.table)
        sources = self.sources(scope)
        alias_collision = False
        if alias_first and not qualifier:
            aliases = [out for out in _output_slots(scope.expression)
                       if out.name is not None and _name(out.name) == name and (
                           isinstance(out.projection, exp.Alias)
                           or _is_projected_generator(out.projection)
                       )]
            if aliases:
                # GROUP BY resolves an existing input before a SELECT alias.
                # HAVING behavior varies by engine: preserve both feasible
                # origins as localized gaps when a same-named input exists.
                input_context = reason in {"group_control", "having_control"}
                bindings = [self.can_bind(s, name) for s in sources.values()] if input_context else []
                input_possible = any(binding is not False for binding in bindings)
                group_input_proven = reason == "group_control" and True in bindings
                if not group_input_proven:
                    for out in aliases:
                        self._projected_value(out, scope, path, "gap" if input_possible else mode,
                                              evidence or node, reason, alias_operand=True)
                if not input_possible:
                    return
                alias_collision = not group_input_proven
        if qualifier:
            self.qualified_col(node, scope, path, mode, evidence, reason)
            return
        preceding_aliases = []
        if isinstance(scope.expression, exp.Select):
            # A preceding result alias is a possible lexical source when no
            # physical column is known to shadow it (Spark lateral aliases).
            projection = projection_site if projection_site is not None else node
            while projection.parent is not None and projection.parent is not scope.expression:
                projection = projection.parent
            previous = []
            for item in scope.expression.selects:
                if item is projection:
                    bindings = [self.can_bind(s, name) for s in sources.values()]
                    if True not in bindings:
                        preceding_aliases = previous
                    break
                if isinstance(item, exp.Alias) and _name(item.alias) == name:
                    previous.append(item)
        # A prior projection alias may take precedence, but that behavior
        # depends on the SQL engine version/session. It does not exclude a
        # feasible outer binding in a request without that runtime evidence.
        candidates, correlated_overlap = self.unqualified_bindings(scope, name)
        for alias in preceding_aliases:
            self.value(alias.this, scope, path, "gap" if candidates else mode, evidence or node, reason)
        ambiguous = correlated_overlap or len(candidates) != 1 or alias_collision or bool(preceding_aliases)
        for relation in candidates:
            self.relation(relation, name, path, "gap" if ambiguous else mode, evidence or node,
                          "ambiguous_correlated_column" if correlated_overlap else reason)

    @staticmethod
    def native_json_tuple(call):
        return isinstance(call, exp.Anonymous) and call.meta.get("pruning_native_json_tuple") is True

    def _fixed_explode_row_control(self, scope, mode):
        lateral = scope.expression
        if (key := lateral.meta.get("pruning_fixed_explode_key")) is None:
            return False
        read = lateral.this.this.this
        column = read.this
        path, exact = _tokens(read.expression)
        if not exact or path != (("key", key),):
            return False
        visible, certain_order = self.lateral_prefix(scope)
        if not certain_order:
            return False
        name = _name(column.name)
        if column.table:
            source = self.sources(scope.parent).get(_name(column.table))
            if not any(source is relation for relation in visible):
                return False
        else:
            bindings = [relation for relation in visible if self.can_bind(relation, name) is not False]
            source = bindings[0] if len(bindings) == 1 else None
        if not isinstance(source, exp.Table) or self.can_bind(source, name) is False:
            return False
        columns, complete = self.schemas.get(_table(source), (set(), False))
        # The pruning target is usually itself positive evidence to can_bind;
        # it cannot override a complete source schema excluding the column.
        if complete and not source.alias_column_names and name not in columns:
            return False
        # Ordinary explode emits zero rows for a null array, unlike OUTER.
        # Only the original extractor can witness this row-count dependency.
        self.relation(source, name, path, mode, read, "inner_explode_row_control")
        return True

    def _input_has_exact_name(self, relation, name):
        if isinstance(relation, exp.Table):
            if relation.alias_column_names:
                return DYNAMIC_NAMESPACE not in relation.meta and name in relation.alias_column_names
            return (DYNAMIC_NAMESPACE not in relation.meta
                    and name in self.schema_spellings.get(_table(relation), ()))
        # Here the relation is an input to the sorting scope, so its
        # exported aliases (as seen by its consumer) are the visible names.
        return name in (relation.outer_columns or [
            out.name for out in _output_slots(relation.expression) if out.name is not None
        ])

    def _spark_order_all(self, scope, ref, mode, *, evidence=None):
        query, name = scope.expression, ref.name
        evidence = ref if evidence is None else evidence
        folded = _name(name)
        reason = "order_control"
        # The sort lives inside this query. A column alias applied to the
        # whole subquery is visible to its caller, not to this ORDER BY.
        outputs = [(i, out.name) for i, out in enumerate(_output_slots(query))
                   if out.name is not None and _name(out.name) == folded]
        exact_output = any(spelling == name for _, spelling in outputs)
        for index, _ in outputs:
            self.select(scope, index, mode=mode if exact_output and len(outputs) == 1 else "gap",
                        evidence=evidence, reason=reason)
        if exact_output:
            return

        # Spark can fetch a missing ORDER BY attribute from a regular
        # SELECT's inputs. For grouping/distinct it is not necessarily a
        # usable sort key, so such a candidate does not disprove expansion.
        inputs = [src for src in self.sources(scope).values() if self.can_bind(src, folded) is not False]
        simple_select = (isinstance(query, exp.Select) and not query.args.get("group")
                         and not query.args.get("distinct")
                         and not any(p.find(exp.AggFunc) for p in query.selects))
        exact_input = simple_select and any(self._input_has_exact_name(src, name) for src in inputs)
        for src in inputs:
            chosen = exact_input and not outputs and len(inputs) == 1
            self.relation(src, folded, (), mode if chosen else "gap", evidence, reason)
        if exact_input:
            return

        # Both name-binding and expansion are feasible with incomplete
        # metadata or a case-only match in a session of unknown case mode.
        unknown_output = isinstance(query, exp.SetOperation) and any(p.is_star for p in query.selects)
        self.select(scope, mode="gap" if outputs or inputs or unknown_output else mode,
                    evidence=evidence, reason=reason)

    def _expand_group_all(self, scope, mode, evidence=None):
        for index, out in enumerate(_output_slots(scope.expression)):
            if out.position_only:
                continue
            projection = out.projection
            value = projection.this if isinstance(projection, exp.Alias) else projection
            if isinstance(value, exp.AggFunc):
                continue
            if projection.is_star:
                self.select(scope, mode="gap", evidence=evidence, reason="group_all_control")
            else:
                self.select(scope, index, mode="gap" if value.find(exp.AggFunc) else mode,
                            evidence=evidence, reason="group_all_control")

    def _spark_group_all(self, scope, ref, mode, *, evidence=None):
        name = ref.name
        evidence = ref if evidence is None else evidence
        folded = _name(name)
        inputs = [src for src in self.sources(scope).values() if self.can_bind(src, folded) is not False]
        exact_input = any(self._input_has_exact_name(src, name) for src in inputs)
        for src in inputs:
            chosen = exact_input and len(inputs) == 1
            self.relation(src, folded, (), mode if chosen else "gap", evidence, "group_control")
        if exact_input:
            # GROUP BY binds an input before considering output aliases, the
            # reverse of ORDER BY's output-first resolution.
            return

        aliases = [(i, out.name) for i, out in enumerate(_output_slots(scope.expression))
                   if isinstance(out.projection, exp.Alias) and _name(out.name) == folded
                   and out.projection.find(exp.AggFunc) is None]
        if not inputs and len(aliases) == 1 and aliases[0][1] == name:
            # In either alias-binding or expansion, this non-aggregate
            # expression participates. Other projections may not.
            self.select(scope, aliases[0][0], mode=mode, evidence=evidence, reason="group_control")
        self._expand_group_all(scope, "gap" if inputs or aliases else mode, evidence)

    def _scalar_generator_rows(self, generator, scope, mode, reason, rows):
        arg = spark_generator_array(generator)
        if rows == "scalar_value":
            self.value(arg, scope, (), mode, generator, reason)
        elif (query_scope := self.scopes.get(id(arg.unnest()))) is not None:
            self.rows(query_scope, mode)
        else:
            self.note((), generator, reason, True)

    def rows(self, scope, mode="read"):
        capture = self.captured_at.get(id(scope))
        if capture is not None and capture != self.view_clock:
            with self._at_view_time(capture):
                return self.rows(scope, mode)
        if self._active_opaque_input is not None:
            # Filters, joins, and deduplication can determine which rows
            # supply the input without passing their own values into it.
            with self._at_opaque_input(None):
                return self.rows(scope, mode)
        # A downstream null test does not weaken independent row controls.
        if mode == _ROOT_NULL_TEST:
            mode = "read"
        key = id(scope), mode, self.view_clock
        if key in self.rows_seen:
            return
        self.rows_seen.add(key)
        query = scope.expression
        if id(scope) in self.uncertain_scopes:
            self.note((), query, "ambiguous_relation_scope", True)
            return
        if isinstance(query, exp.Lateral):
            contract = spark_generator_contract(query)
            if contract is not None and contract.rows in {"scalar_value", "scalar_rows"}:
                self._scalar_generator_rows(query.this, scope, mode, "lateral_row_control", contract.rows)
            elif not self.native_json_tuple(query.this) and not self._fixed_explode_row_control(scope, mode):
                self.value(query.this, scope, (), "opaque", None, "lateral_row_control")
            return
        if isinstance(query, exp.UDTF):
            self.value(query, scope, (), "opaque", None, "table_generator_row_control")
            return
        for relation in self.row_sources(scope):
            if isinstance(relation, Scope):
                self.rows(relation, mode)
            elif self._note_conditional_view(relation):
                continue
            elif self.target_match(relation):
                if self.target_match(relation) == 1:
                    self.found = True
                elif DYNAMIC_NAMESPACE not in relation.meta:
                    self.note((), relation, "unqualified_source", True)
                # Modeled dynamic inputs only contribute a gap if an actual
                # value or row control is traced to them via relation().
        for _, node, source in self.row_inputs[id(scope)].values():
            # PIVOT implicitly groups the remaining inputs. UNPIVOT can
            # drop null rows. Their output names do not identify input slots.
            if pivots := node.args.get("pivots"):
                self.relation(self._reference_source(node, source), None, (), "gap",
                              pivots[0], "unsupported_pivot")
        for branch in self.branches(scope):
            self.rows(branch, mode)
        if isinstance(query, exp.Select):
            for projection in query.selects:
                contract = spark_generator_contract(projection)
                if contract is None or contract.rows == "fixed":
                    continue
                reason = ("table_generator_row_control" if projection.meta.get("pruning_from_generator")
                          else "projection_generator_row_control")
                if contract.rows == "input":
                    generator = spark_generator_call(projection)
                    self.value(spark_generator_array(generator).this, scope, (), mode, generator, reason)
                elif contract.rows in {"scalar_value", "scalar_rows"}:
                    self._scalar_generator_rows(spark_generator_call(projection), scope, mode, reason, contract.rows)
                else:
                    self.value(projection, scope, (), "opaque", projection, reason)
        if query.args.get("distinct") or isinstance(query, (exp.Except, exp.Intersect)):
            self.select(scope, mode=mode, reason="distinct_control")
        group = query.args.get("group")
        if group is not None and group.args.get("all"):
            self._expand_group_all(scope, mode)
        for clause in ("where", "group", "having", "qualify", "order", "sort", "cluster",
                       "distribute", "connect", "match", "limit", "offset"):
            control = query.args.get(clause)
            for item in control if isinstance(control, list) else [control] if control else []:
                reason = clause + "_control"
                if clause == "where" and isinstance(item, exp.Where):
                    remaining = _where_without_implied_empty_checks(item.this)
                    if remaining is not None:
                        for term in remaining:
                            self.value(term, scope, (), mode, None, reason)
                        continue
                if (clause == "group" and len(item.expressions) == 1
                        and not any(item.args.get(k) for k in ("rollup", "cube", "grouping_sets", "totals"))):
                    group_ref = plain(item.expressions[0])
                    if item.meta.get("pruning_spark_group_all"):
                        self._spark_group_all(scope, group_ref, mode)
                        continue
                    possible = _possible_spark_column(group_ref)
                    if possible is not None and _name(possible.name) == "all":
                        self._spark_group_all(scope, possible, "gap", evidence=group_ref)
                        continue
                if clause == "order" and len(item.expressions) == 1:
                    sort = item.expressions[0]
                    if sort.meta.get("pruning_spark_order_all"):
                        self._spark_order_all(scope, sort.this, mode)
                        continue
                    possible = _possible_spark_column(sort.this)
                    if possible is not None and _name(possible.name) == "all":
                        # The text interpretation reads nothing. Only the
                        # identifier interpretation may bind or expand ALL.
                        self._spark_order_all(scope, possible, "gap", evidence=sort.this)
                        continue
                for value in _control_slots(item) if clause in {"group", "order", "sort"} else ():
                    if isinstance(value, exp.Literal) and value.is_int and int(value.this) > 0:
                        self.select(scope, int(value.this) - 1, mode=mode, reason=reason)
                    elif isinstance(query, exp.SetOperation):
                        if isinstance(value, exp.Column) and not value.table:
                            self.select(scope, _name(value.name), mode=mode, reason=reason)
                        else:
                            self.select(scope, mode="gap", reason=reason)
                self.value(item, scope, (), mode, None, reason,
                           alias_first=clause in {"group", "having", "qualify", "order", "sort", "cluster", "distribute"})
        for join, bindings in join_bindings(scope, self.row_inputs[id(scope)]):
            if not bindings:
                self.note((), join, "ambiguous_relation_scope", True)
                continue
            visible = {name: self._reference_source(node, src) for name, (node, src) in bindings.items()}
            self._join_controls(join, scope, mode, visible)

    def _join_controls(self, join, scope, mode, visible):
        # Only this join can see its own SEMI/ANTI RHS. Later inputs must
        # not capture an unqualified name or participate in USING/NATURAL.
        self.join_context[id(scope)] = visible
        try:
            self.value(join.args.get("on"), scope, (), mode, None, "join_control")
            for key in join.args.get("using") or []:
                for relation in visible.values():
                    self.relation(relation, _name(key.name), (), mode, key, "join_control")
            # A pivot after the ON clause belongs to the joined result.
            if pivots := join.args.get("pivots"):
                for relation in visible.values():
                    self.relation(relation, None, (), "gap", pivots[0], "unsupported_pivot")
            if str(join.args.get("method") or "").upper() == "NATURAL":
                for relation in visible.values():
                    self.relation(relation, None, (), "gap", join, "unsupported_natural_join")
        finally:
            del self.join_context[id(scope)]

    def extract(self, value, field, scope, path, mode, evidence, reason, alias_first=False,
                key_literal=False, json_text_result=False, hive_member_lookup=False, native_path_gap=None):
        if native_path_gap is not None:
            tokens, gap_reason = native_path_gap
            exact = False
        elif key_literal:
            tokens, exact = (((("key", field.this),), True)
                             if isinstance(field, exp.Literal) and field.is_string else ((), False))
        else:
            tokens, exact = _tokens(field)
        wildcard = exact and any(kind == "any_element" for kind, _ in tokens)
        if (hive_member_lookup and (not path or wildcard or native_path_gap is not None)
                and any(kind == "key" for kind, _ in tokens[1:]) and not _hive_lookup_selectors(evidence)):
            # Keep the original lookup tag even when a wildcard obscures
            # the later result shape. Never attach it to a different path.
            evidence = _HiveMemberLookup(evidence, tokens)
        if native_path_gap is not None:
            # Proven selectors locate the input, not the result shape of
            # an unverified suffix. Never push a later path through it.
            self.value(value, scope, tokens, "gap", evidence, gap_reason, alias_first)
            self.value(field, scope, (), "gap", None, gap_reason, alias_first)
        elif wildcard and path:
            # A wildcard can aggregate matches into a new JSON result. An
            # index into that result is not an index into the input array.
            # Allow candidate discovery only if this input still binds to a
            # specific column. The indeterminate output shape remains a gap.
            input_mode = "opaque" if mode in {"read", "opaque"} else "gap"
            self.value(value, scope, tokens, input_mode, evidence, "wildcard_result_shape", alias_first)
        elif exact:
            # A downstream JSON path on a proven text extraction parses its
            # result again; it does not traverse the original JSON object.
            if path and json_text_result and mode in {_READ_WITHOUT_TEXT_PROOF, _GAP_WITHOUT_TEXT_PROOF}:
                self.value(value, scope, tokens, "gap", evidence, "json_text_coercion", alias_first)
                return
            boundary = (JSON_REPARSE,) if path and path[0][0] not in {"split_part","split_sql","dynamic_split"} and json_text_result else ()
            self.value(value, scope, tokens + boundary + path, mode, evidence, reason, alias_first)
        else:
            self.value(value, scope, tokens, "gap", evidence, "dynamic_json_key", alias_first)
            self.value(field, scope, (), mode, None, "dynamic_json_key", alias_first)

    def _plain_branch_projection(self, scope, slot):
        expr = plain(scope.expression.selects[slot])
        if isinstance(expr, exp.Null) or isinstance(expr, exp.Literal) and expr.meta.get("pruning_plain_text_literal"):
            return True
        if (type(expr) is not exp.JSONExtractScalar or set(expr.args) - {"this", "expression"}
                or "pruning_native_path_gap" in expr.meta):
            return False
        path, exact = _tokens(expr.expression)
        # Only fixed member extraction over one actual table column is
        # treated as a pure text projection. Do not suppress UDFs, casts,
        # nested scopes or indexing even if the conditional value is dead.
        carrier = plain(expr.this)
        if (not exact or not path or any(kind != "key" for kind, _ in path)
                or not isinstance(carrier, exp.Column) or carrier.is_star or carrier.db):
            return False
        sources = self.sources(scope)
        relations = ([sources.get(_name(carrier.table))] if carrier.table else list(sources.values()))
        return len(relations) == 1 and isinstance(relations[0], exp.Table)

    def _guarded_column(self, node, scope, mode, evidence, reason, guards):
        if (not guards or len(node.parts) != 2 or not simple_name(node.table)
                or not simple_name(node.name)):
            return False
        alias = node.table
        qualifiers = (*scope.lateral_sources, *self.selected.get(id(scope), ()))
        if alias not in qualifiers or len(qualifiers) != len({_name(q) for q in qualifiers}):
            return False
        constraints = [(key, value) for rel, key, value in guards if rel == alias]
        if not constraints:
            return False
        relation = self.sources(scope).get(_name(alias))
        if not isinstance(relation, Scope):
            return False
        proof = guarded_union_slots(relation, node.name, constraints)
        if proof is None:
            return False
        slot, leaves, excluded = proof
        # The value also needs a common text type on all leaves. A mixed
        # type could force an unsafe conversion even before IF is evaluated.
        if not all(self._plain_branch_projection(branch, slot) for branch in leaves):
            return False
        reachable = [branch for branch in leaves if id(branch) not in excluded]
        # Conditions only narrow this value use. UNION branches still
        # contribute rows, and independent demands on the same slot remain.
        self.rows(relation, mode)
        for branch in reachable:
            self.select(branch, slot, (), mode, evidence or node, reason)
        return True

    def _final_struct_output(self, node, scope, path, mode, reason):
        if (path or mode != "read" or reason != "final_projection"
                or id(scope) not in self.direct_result_scopes):
            return False
        # Empty path alone also occurs inside opaque, truncating, and other
        # consumers. Only a direct final projection observes this whole JSON.
        projection = node
        while isinstance(projection.parent, (exp.Alias, exp.Paren)):
            projection = projection.parent
        return projection.parent is scope.expression and projection.arg_key == "expressions"

    def _star_value(self, node, scope, path, mode, reason):
        """An argument star expands a relation. COUNT(*) only counts rows."""
        star = node.this if isinstance(node, exp.Column) else node
        parent = node.parent
        if (type(parent) is exp.Count and type(node) is exp.Star and parent.this is node
                and not parent.expressions and not any(star.args.values())):
            return
        complete = (not path and not any(star.args.values()) and
                    (parent.meta.get("pruning_struct_star") or
                     (type(parent) is exp.Distinct and type(parent.parent) is exp.Count)))
        relations = self.star_sources(scope, node)
        if not relations:
            # A struct qualifier can itself denote a column rather than a
            # relation. No resolved expansion means no proof of absence.
            self.note((), node, "opaque_star_argument", True)
            return
        exclusions = {_name(col.name) for col in star.args.get("except_") or ()
                      if isinstance(col, exp.Column) and not col.table and not col.is_star}
        for relation in relations:
            if self._excluded_input(relation, exclusions):
                continue
            if complete and mode in ("read", _READ_WITHOUT_TEXT_PROOF):
                self.relation(relation, None, (), mode, node, reason)
            else:
                self.relation(relation, None, (), "gap", node, "opaque_star_argument")

    @staticmethod
    def _observable_struct_value(node):
        node = plain(node)
        if isinstance(node, (exp.Column, exp.JSONExtract, exp.JSONExtractScalar)):
            return True
        if isinstance(node, exp.Case) and node.this is None:
            # Recognize route labels: the predicates choose between distinct
            # constants, including the implicit NULL when no arm matches.
            options = [plain(branch.args.get("true")) for branch in node.args.get("ifs") or ()]
            options.append(plain(node.args.get("default")) or exp.Null())
            return (all(isinstance(x, (exp.Literal, exp.Null)) for x in options)
                    and len(set(options)) > 1)
        # A constructed or transformed field can erase a nested input.
        return False

    def value(self, node, scope, path, mode, evidence, reason, alias_first=False,
              guards=(), infer_guards=False):
        if node is None:
            return
        if self._active_opaque_input is not None and (
            mode != "opaque" or not isinstance(node, (
                exp.Alias, exp.Paren, exp.Column, exp.JSONExtract, exp.JSONExtractScalar, exp.Coalesce,
            ))
        ):
            with self._at_opaque_input(None):
                return self.value(node, scope, path, mode, evidence, reason, alias_first, guards, infer_guards)
        if mode == _ROOT_NULL_TEST and not isinstance(node, (exp.Column, exp.Alias, exp.Paren)):
            # Only a forwarded column keeps raw SQL nullness. A cast, JSON
            # extraction, or other expression can depend on its actual value.
            mode = "read"
        key = (id(node), id(scope), path, mode, reason, alias_first, guards, infer_guards, self.view_clock,
               _hive_lookup_selectors(evidence))
        if key in self.values_seen:
            return
        self.values_seen.add(key)
        if isinstance(node, (exp.Alias, exp.Paren)):
            self.value(node.this, scope, path, mode, evidence, reason, alias_first, guards, infer_guards)
        elif isinstance(node, (exp.Column, exp.Star)) and node.is_star:
            self._star_value(node, scope, path, mode, reason)
        elif isinstance(node, exp.Column):
            if path or not self._guarded_column(node, scope, mode, evidence, reason, guards):
                self.col(node, scope, path, mode, evidence, reason, alias_first)
        elif (mode == "read" and not path and isinstance(node, exp.Is) and isinstance(node.expression, exp.Null)
              and (column := (operand if isinstance(operand := plain(node.this), exp.Column)
                              else _possible_spark_column(operand))) is not None and not column.is_star):
            if column is operand:
                self.value(column, scope, (), _ROOT_NULL_TEST, evidence or node, reason, alias_first, guards)
            else:
                # Literal has no input dependence; a forwarded column only
                # contributes its SQL nullness, not the content of every key.
                self.col(column, scope, (), _ROOT_NULL_TEST, operand, reason, alias_first, projection_site=operand)
        elif (possible := _possible_spark_column(node)) is not None:
            gap_mode = (_GAP_WITHOUT_TEXT_PROOF if mode in {_READ_WITHOUT_TEXT_PROOF, _GAP_WITHOUT_TEXT_PROOF}
                        else "gap")
            self.col(possible, scope, path, gap_mode, node, reason, alias_first, projection_site=node)
        elif isinstance(node, exp.And) and not path and (guards or infer_guards):
            terms = tuple(conjunction(node))
            conditions = [literal_guard(term) if infer_guards else None for term in terms]
            for index, term in enumerate(terms):
                siblings = tuple(g for i, g in enumerate(conditions) if i != index and g is not None)
                self.value(term, scope, (), mode, evidence, reason, alias_first, (*guards, *siblings))
        elif guards and not path and carries_guards(node):
            for child in node.iter_expressions():
                self.value(child, scope, (), mode, evidence, reason, alias_first, guards)
        elif isinstance(node, (exp.JSONExtract, exp.JSONExtractScalar)):
            self.extract(node.this, node.expression, scope, path, mode, evidence or node, reason, alias_first,
                         json_text_result=node.meta.get("pruning_json_text_extraction", False),
                         hive_member_lookup=node.meta.get("pruning_hive_member_lookup", False),
                         native_path_gap=node.meta.get("pruning_native_path_gap"))
        elif isinstance(node, (exp.FromJson, exp.JSONFormat, exp.ParseJSON)):
            # SQL serialization can validate, normalize, omit, and reorder
            # fields. Do not push an output path through as an input path or
            # turn uncertainty into a whole-subtree definite read.
            final = (isinstance(node, exp.JSONFormat) and
                     self._final_struct_output(node, scope, path, mode, reason))
            if final and node.meta.get("pruning_struct_star_json"):
                self.value(node.this, scope, (), mode, evidence, reason, alias_first)
            elif final and node.meta.get("pruning_fixed_named_json"):
                for field in node.this.expressions:
                    value = field.expression
                    if self._observable_struct_value(value):
                        self.value(value, scope, (), mode, evidence, reason, alias_first)
                    else:
                        self.value(value, scope, (), "gap", evidence or node, "json_conversion", alias_first)
            else:
                for child in node.iter_expressions():
                    self.value(child, scope, (), "gap", evidence or node, "json_conversion", alias_first)
        elif isinstance(node, exp.Exists) and id(node.this) in self.scopes:
            self.rows(self.scopes[id(node.this)], mode)
        elif isinstance(node, exp.Query):
            query_scope = self.scopes.get(id(node.unnest()))
            if query_scope is not None:
                self.select(query_scope, None, path, mode, evidence, reason)
            elif isinstance(scope.expression, exp.UDTF):
                self.note((), node, "unbound_generator_argument_query", True)
        elif isinstance(node, exp.If) and not path:
            self.value(node.this, scope, (), mode, evidence, reason, alias_first, infer_guards=True)
            self.value(node.args.get("true"), scope, (), mode, evidence, reason, alias_first,
                       guards=guards_in(node.this))
            self.value(node.args.get("false"), scope, (), mode, evidence, reason, alias_first)
        elif isinstance(node, exp.Case):
            # In searched CASE only a true predicate admits its result arm.
            # Simple CASE operands and default arms keep existing behavior.
            self.value(node.this, scope, (), mode, evidence, reason, alias_first)
            searched = node.this is None
            arms = node.args.get("ifs") or ()
            default = node.args.get("default")
            value_mode = mode
            if path and not all(self._is_plain_text_value(part) for part in
                                [*(arm.args.get("true") for arm in arms), default]):
                value_mode = _without_text_proof(mode)
            for branch in arms:
                self.value(branch.this, scope, (), mode, evidence, reason, alias_first,
                           infer_guards=searched and not path)
                self.value(branch.args.get("true"), scope, path, value_mode, evidence, reason,
                           alias_first, guards=guards_in(branch.this) if searched and not path else ())
            self.value(default, scope, path, value_mode, evidence, reason, alias_first)
        elif isinstance(node, exp.Window):
            for child in node.iter_expressions():
                self.value(child, scope, (), mode, evidence, reason, alias_first)
            alias = _name(node.args.get("alias").name) if node.args.get("alias") is not None else ""
            if alias:
                for definition in scope.expression.args.get("windows") or ():
                    if _name(definition.this.name) == alias:
                        self.value(definition, scope, (), mode, evidence, reason, alias_first)
        elif (isinstance(node, exp.Bracket)
              and isinstance(node.this, (exp.Split, exp.RegexpSplit))
              and node.this.meta.get("pruning_builtin_split") and len(node.expressions) == 1):
            fixed = split_part(node)
            if fixed and path:
                carrier, operation = fixed
                self.value(carrier, scope, (operation, JSON_REPARSE, *path), mode, evidence, reason, alias_first)
            elif path:
                self.value(node.this.this, scope, (("dynamic_split", None),), mode, evidence, reason, alias_first)
                for item in (node.this.expression, node.this.args.get("limit"), *node.expressions):
                    self.value(item, scope, (), mode, evidence, reason, alias_first)
            else:
                # Even a runtime index consumes the carrier and the index expression.
                for child in node.iter_expressions():
                    self.value(child, scope, (), mode, evidence, reason, alias_first)
        elif isinstance(node, exp.Dot) and isinstance(node.expression, exp.Anonymous):
            self.value(node.expression, scope, path, mode, evidence, reason, alias_first)
        else:
            site = _opaque_call_site(node) if mode == "read" else None
            if isinstance(node, (exp.Anonymous, exp.Bracket, exp.Dot)) or path:
                mode = "opaque" if mode != "gap" else mode
            for child in node.iter_expressions():
                if site and child.arg_key == "expressions" and type(child.index) is int:
                    carrier = plain(child)
                    if self.udf_fields and isinstance(carrier, exp.Column):
                        function, line = site
                        field = _name(carrier.name)
                        identity = (function.casefold(), field)
                        if (identity in self.udf_fields and (carrier.table or not alias_first)
                                and self.exact_udf_column(scope, carrier)):
                            self.udf_field_sites.add((*identity, line, child.index + 1))
                    with self._at_opaque_input((*site, child.index + 1, reason)):
                        self.value(child, scope, (), mode, evidence, reason, alias_first)
                else:
                    self.value(child, scope, (), mode, evidence, reason, alias_first)


def _is_local_spark_view(statement, table):
    if (statement.kind != "VIEW" or not isinstance(table, exp.Table)
            or len(table.parts) != 1 or DYNAMIC_NAMESPACE in table.meta):
        return False
    properties = (statement.args.get("properties") or exp.Properties()).expressions
    return (any(isinstance(p, exp.TemporaryProperty) for p in properties)
            and not any(isinstance(p, exp.GlobalProperty) for p in properties))


def _spark_view_rebinding(statements):
    spellings = {}
    repeated = False
    for statement in statements:
        if not isinstance(statement, exp.Create):
            continue
        table = statement.this
        if isinstance(table, exp.Schema):
            table = table.this
        if _is_local_spark_view(statement, table):
            identity = statement.meta.get("pruning_export_task", 0), _table(table)
            repeated = repeated or identity in spellings
            spellings.setdefault(identity, set()).add(table.name)
    collisions = {name for name, names in spellings.items() if len(names) > 1}
    temp_tasks = {task for task, _ in spellings}
    for statement in statements:
        task = statement.meta.get("pruning_export_task", 0)
        if task not in temp_tasks:
            continue
        query = _result_query(statement)
        if query is None:
            continue
        for table in query.find_all(exp.Table):
            if len(table.parts) != 1 or DYNAMIC_NAMESPACE in table.meta:
                continue
            identity = task, _table(table)
            declared = spellings.get(identity)
            # A differently cased reference can bypass the temp view even if
            # every declaration has the same spelling, and reach a real table.
            if declared and table.name not in declared:
                collisions.add(identity)
    return repeated, collisions


def collect_result_demands(statements, source, column, source_schemas=None,
                           selected_slots=None, macros=None, *, script_complete=False, spark=False,
                           udf_fields=()):
    """Return path-specific definite reads and bounded gaps for a source carrier."""
    def walk(default, exact_names=()):
        return _collect_result_demands(statements, source, column, source_schemas,
                                       selected_slots, script_complete, spark, default, exact_names, udf_fields)

    repeated, collisions = _spark_view_rebinding(statements) if spark else (False, ())
    if not repeated and not collisions:
        return walk(None)
    policies = [(), collisions] if collisions else [()]
    storage_modes = (False, True) if repeated else (None,)
    results = [walk(default, exact) for exact in policies for default in storage_modes]
    # Compare plausible bindings rather than marking an entire carrier.
    def key(read):
        return read["path"], read.get("root_null_test", False)

    common = set.intersection(*({key(r) for r in result["reads"]} for result in results))
    reads, gaps = [], []
    for result in results:
        for row in result["reads"]:
            if key(row) in common or row.get("root_null_test"):
                if row not in reads:
                    reads.append(row)
            else:
                gap = dict(row, reason=TEMP_VIEW_REBIND_GAP)
                if gap not in gaps:
                    gaps.append(gap)
        for row in result["gaps"]:
            if row not in gaps:
                gaps.append(row)
    opaque = {p: loc for p, loc in results[0]["opaque_inputs"].items()
              if all(result["opaque_inputs"].get(p) == loc for result in results[1:])}
    opaque_paths = set.intersection(*(r["opaque_paths"] for r in results))
    udf_field_sites = set.intersection(*(r["udf_field_sites"] for r in results))
    return {"reads": reads, "gaps": gaps, "complete": all(result["complete"] for result in results),
            "opaque_inputs": opaque, "opaque_paths": opaque_paths, "udf_field_sites": udf_field_sites}


def _collect_result_demands(statements, source, column, source_schemas, selected_slots,
                            script_complete, spark, default_temp_plan, exact_temp_names, udf_fields):
    walk = _Walker(source, column, source_schemas, exact_temp_names, udf_fields, spark=spark)
    view_times = {}
    roots = []
    bare = None
    bare_error = None
    current_task = 0
    known_existing_views = set()

    def flush_bare():
        if bare is not None:
            roots.append(bare)
        elif bare_error is not None:
            walk.note((), bare_error, "unsupported_output_statement", True)

    for time, statement in enumerate(statements):
        task = statement.meta.get("pruning_export_task", 0)
        walk.task = task
        if task != current_task:
            flush_bare()
            bare = bare_error = None
            walk.definitions.clear()
            walk.spark_local_views.clear()
            walk.conditional_views.clear()
            known_existing_views.clear()
            current_task = task
        is_create = isinstance(statement, exp.Create)
        temporary = is_create and any(isinstance(p, exp.TemporaryProperty)
                                      for p in (statement.args.get("properties") or exp.Properties()).expressions)
        sink = statement.this if is_create else None
        table = sink.this if isinstance(sink, exp.Schema) else sink
        view = is_create and statement.kind == "VIEW"
        identity = (tuple(part.name for part in table.parts)
                    if (view and not temporary and isinstance(table, exp.Table)
                        and DYNAMIC_NAMESPACE not in table.meta) else None)
        conditional = view and statement.args.get("exists")
        local_spark_view = spark and is_create and _is_local_spark_view(statement, table)
        if conditional and script_complete and identity and identity in known_existing_views:
            # The exact view already exists at this point in the task.
            continue
        query = _result_query(statement)
        if query is None:
            continue
        root = walk.register(query)
        if root is not None and default_temp_plan is not None:
            view_times[id(root)] = time
        if default_temp_plan is not None and local_spark_view and root is not None and not conditional:
            # A persistent view with the same spelling does not replace a
            # Spark local temporary view. Keep separate identities.
            view_name = task, walk._temp_name(table)
            walk.view_versions.setdefault(view_name, []).append((time, root))
            walk.view_names[id(root)] = view_name
            if statement.meta.get("pruning_spark_store_temp_plan", default_temp_plan):
                walk.captured_at[id(root)] = time
        if root is not None and isinstance(sink, exp.Schema):
            root.outer_columns = [c.name for c in sink.expressions]
        if conditional:
            if isinstance(table, exp.Table):
                walk.definitions.pop(_table(table), None)
                walk.conditional_views.setdefault(_table_parts(table), statement)
            if identity:
                # It exists after successful DDL, but its live definition
                # is not established by this text.
                known_existing_views.add(identity)
            # A lone terminal declaration describes its proposed SELECT.
            # A later consumer resolves the live relation, not this scope.
            bare, bare_error = root, statement if root is None else None
            continue
        if root is None:
            walk.note((), statement, "unsupported_output_statement", True)
            continue
        if is_create:
            if isinstance(table, exp.Table):
                if local_spark_view:
                    walk.spark_local_views[walk._temp_name(table)] = root
                else:
                    walk.definitions[_table(table)] = root
                if not temporary and not statement.args.get("exists"):
                    walk.conditional_views.pop(_table_parts(table), None)
            if identity:
                known_existing_views.add(identity)
            if temporary:
                continue
        bare_error = None
        if isinstance(statement, (exp.Create, exp.Insert)):
            roots.append(root)
            bare = None
        else:
            bare = root
    flush_bare()
    if "." not in walk.target:
        physical = {
            _table(relation)
            for root in roots for scope in root.traverse()
            for relation in walk.row_sources(scope)
            if isinstance(relation, exp.Table)
            and _table(relation).rsplit(".", 1)[-1] == walk.target
        }
        walk.ambiguous_target = len(physical) > 1
    walk.direct_result_scopes = {id(root) for root in roots}
    selections = [selected_slots] if isinstance(selected_slots, (str, int)) else selected_slots
    for root in roots:
        visit_time = None if default_temp_plan is None else view_times[id(root)]
        with walk._at_view_time(visit_time):
            if not selections:
                walk.select(root)
            else:
                for slot in selections:
                    if isinstance(slot, str):
                        slot = _name(slot)
                        if walk.can_bind(root, slot) is False:
                            walk.select(root, mode="gap", reason="unbound_output_slot")
                            continue
                    if isinstance(slot, (str, int)):
                        walk.select(root, slot)
                    else:
                        walk.select(root, mode="gap", reason="unbound_output_slot")
    if not walk.found:
        walk.note((), None, "source_not_bound_in_result", True)
    return {"reads": walk.reads, "gaps": walk.gaps, "complete": walk.found,
            "opaque_inputs": walk.opaque_inputs, "opaque_paths": walk.opaque_paths,
            "udf_field_sites": walk.udf_field_sites}
