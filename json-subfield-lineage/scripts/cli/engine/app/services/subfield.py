"""W05: deterministic SQLGlot facts, not an engine or a pruning verifier."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
import hashlib
import json
import re

import sqlglot
from sqlglot import exp
from sqlglot.dialects import Dialect
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, traverse_scope
from sqlglot.tokens import TokenType

from app.services.subfield_input_order import declared_input_order
from app.services.subfield_parser import neutral_spark_prefix_ordinal, parse_one_slice, parse_with_json_path_positions
from app.services.subfield_result_parser import read_macro_signature


@dataclass(frozen=True)
class ConcatLiteralArgument:
    value: str
    span: tuple[int, int]


@dataclass(frozen=True)
class ConcatLiteralSite:
    """Syntactic nomination only; a live engine binder must prove the invocation."""
    statement: int
    concat_span: tuple[int, int]
    extractor_span: tuple[int, int]
    arguments: tuple[ConcatLiteralArgument, ...]


@dataclass(frozen=True)
class VerifiedConcatPath:
    """Request-local proof supplied by the live function authority."""
    sql_sha256: str
    site: ConcatLiteralSite
    tokens: tuple[tuple[str, str | int], ...]


@dataclass(frozen=True)
class VerifiedHiveRootPath:
    sql_sha256: str
    statement: int
    call_span: tuple[int, int]
    path_span: tuple[int, int]
    tokens: tuple[tuple[str, str | int], ...]


@dataclass(frozen=True)
class Origin:
    source: str
    column: str
    tokens: tuple = ()

    def as_dict(self):
        path = "$"
        for kind, value in self.tokens:
            if kind == "key":
                path += "." + value if re.fullmatch(r"[A-Za-z0-9_]+", value) else "[" + json.dumps(
                    value, ensure_ascii=False
                ) + "]"
            elif kind == "index":
                path += f"[{value}]"
            elif kind == "decode":
                path += f"::decode({value})"
            elif kind == "any_element":
                path += "[*]"
            else:
                path += "::json"
        return {"source": self.source, "column": self.column, "path": path,
                "path_tokens": [{"kind": k, "value": v} for k, v in self.tokens]}


@dataclass(frozen=True)
class Value:
    inputs: tuple[Origin, ...] = ()
    slots: frozenset[int] = frozenset()
    # Only passthrough and builtin extraction retain a path-addressable identity.
    kind: str = "DERIVED"
    exact: Origin | None = None
    generator_ports: frozenset[str] = frozenset()
    source_binding_status: str | None = None
    # None: type not proved; (): raw STRINGs; a parse hop: extracted JSON strings.
    union_json_hops: tuple | None = None


def combine(values, kind="DERIVED"):
    values = tuple(values)
    return Value(tuple(dict.fromkeys(o for v in values for o in v.inputs)),
                 frozenset().union(*(v.slots for v in values)), kind,
                 generator_ports=frozenset().union(*(v.generator_ports for v in values)))


def passthrough(origin):
    return Value((origin,), kind="WHOLE_RAW", exact=origin,
                 source_binding_status="SQL_NAMED_RELATION_COLUMN")


def path_tokens(node):
    if not isinstance(node, exp.JSONPath):
        return None
    parts = node.expressions
    if not parts or not isinstance(parts[0], exp.JSONPathRoot):
        return None
    result = []
    for part in parts[1:]:
        if isinstance(part, exp.JSONPathKey) and isinstance(part.this, str):
            result.append(("key", part.this))
        elif isinstance(part, exp.JSONPathSubscript) and type(part.this) is int and part.this >= 0:
            result.append(("index", part.this))
        else:
            return None
    return tuple(result)


def original_simple_json_path(sql, node, tokens, *, hive_double_quotes=False):
    """Accept only a single original literal whose spelling agrees with its tokens."""
    if tokens is None:
        return False
    position = node.meta.get("json_path_position")
    if not position:
        return False
    pieces = ["$"]
    for kind, value in tokens:
        if kind == "key" and re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", value):
            pieces.append("." + value)
        elif kind == "index" and value <= 2**31 - 1:
            pieces.append(f"[{value}]")
        else:
            return False
    raw = sql[position["start"]:position["end"]]
    path = "".join(pieces)
    return raw == f"'{path}'" or (hive_double_quotes and raw == f'"{path}"')


def literal_text_map_key(node):
    """Recognize one fixed Hive text-map lookup, not JSON or a general subscript."""
    call = node.this
    if (type(call) is not exp.StrToMap or type(call.this) is not exp.Column
            or call.this.is_star or len(node.expressions) != 1
            or set(node.args) - {"this", "expressions"}
            or set(call.args) - {"this", "pair_delim", "key_value_delim"}):
        return None
    key = node.expressions[0]
    if type(key) is not exp.Literal or not key.is_string:
        return None
    for name, delimiter in (("pair_delim", "&"), ("key_value_delim", "=")):
        arg = call.args.get(name)
        if type(arg) is not exp.Literal or not arg.is_string or arg.this != delimiter:
            return None
    return key.this


def has_generator_alias(projections, name):
    """The names in AS (a, b) are not exposed by projection.alias_or_name."""
    folded = name.casefold()
    return any(isinstance(item, exp.Aliases) and any(alias.name.casefold() == folded
                                                    for alias in item.expressions)
               for item in projections)


def only_projection_args(node, allowed):
    # SQLGlot materializes absent arguments as None and some empty lists.
    return all(name in allowed or value is None or value == []
               for name, value in node.args.items())


def finite_case_keys(node):
    """Return syntactic candidate keys, without evaluating guard reachability."""
    if type(node) is not exp.Concat or len(node.expressions) != 2:
        return None
    prefix, case = node.expressions
    if (not isinstance(prefix, exp.Literal) or not prefix.is_string or prefix.this != "$."
            or not isinstance(case, exp.Case) or case.this is not None):
        return None
    arms = case.args.get("ifs") or []
    if not 1 <= len(arms) <= 7 or any(arm.this is None for arm in arms):
        return None
    values = [arm.args.get("true") for arm in arms] + [case.args.get("default")]
    if not all(isinstance(v, exp.Literal) and v.is_string
               and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", v.this) for v in values):
        return None
    return tuple(dict.fromkeys(v.this for v in values)), tuple(arm.this for arm in arms)


class SourceSchemaConflict(ValueError):
    def __init__(self, relations):
        self.relations = sorted(relations)
        super().__init__("Conflicting complete source schemas: " + ", ".join(self.relations))


def unquoted_relation_identity(relation, dialect):
    """Group only exact, unquoted multipart names recognized by the dialect."""
    try:
        table = sqlglot.parse_one(relation, read=dialect, into=exp.Table)
    except SqlglotError:
        return None
    if not isinstance(table, exp.Table):
        return None
    parts = table.parts
    if (len(parts) < 2 or any(not isinstance(part, exp.Identifier) or part.quoted for part in parts)
            or ".".join(part.name for part in parts) != relation):
        return None
    normalizer = Dialect.get_or_raise(dialect)
    return tuple(normalizer.normalize_identifier(part.copy()).name for part in parts)


def binding_declarations(source_schemas, dialect):
    """Only complete, evidenced caller declarations prove column absence or raw STRING type."""
    usable = {}
    ignored = {}
    string_columns = {}
    if source_schemas is None:
        return usable, ignored, string_columns
    if not isinstance(source_schemas, Mapping):
        raise TypeError("source_schemas must be a mapping or None")
    for relation, item in source_schemas.items():
        if not isinstance(relation, str):
            raise TypeError("source_schemas keys must be relation names")
        if not isinstance(item, Mapping) or item.get("complete") is not True:
            ignored[relation] = "INCOMPLETE_DECLARATION"
            continue
        if not all(isinstance(item.get(k), str) and item[k].strip() for k in ("version", "evidence")):
            ignored[relation] = "MISSING_VERSION_OR_EVIDENCE"
            continue
        cols = item.get("columns")
        if not isinstance(cols, list) or not all(
            isinstance(c, str) and c.strip() for c in cols
        ):
            ignored[relation] = "INVALID_COLUMN_LIST"
            continue
        folded = frozenset(c.lower() for c in cols)
        if len(folded) != len(cols):
            ignored[relation] = "AMBIGUOUS_COLUMN_LIST"
            continue
        usable[relation] = (folded, {k: item[k] for k in ("complete", "version", "evidence")})
        types = item.get("column_types")
        if isinstance(types, Mapping):
            declared = frozenset(col for col in cols if isinstance(dtype := types.get(col), str)
                                 and dtype.isascii() and dtype.strip().upper() == "STRING")
            if declared:
                string_columns[relation] = declared
    if len(usable) > 1:
        aliases = {}
        for relation in usable:
            identity = unquoted_relation_identity(relation, dialect)
            if identity is not None:
                aliases.setdefault(identity, []).append(relation)
        # The resolver uses a folded column set; evidence text remains attached
        # to the exact spelling, but does not alter the declared columns/version.
        conflicts = [
            name for names in aliases.values()
            if len({(usable[name][0], usable[name][1]["version"]) for name in names}) > 1
            for name in names
        ]
        if conflicts:
            raise SourceSchemaConflict(conflicts)
        # Type evidence is never chosen between two spellings of the same table.
        for names in aliases.values():
            if len(names) > 1:
                for name in names:
                    string_columns.pop(name, None)
    return usable, ignored, string_columns


@dataclass(frozen=True)
class Macro:
    name: str
    parameters: tuple[str, ...]
    body: exp.Expr
    statement: int
    path_parameter: str | None = None


def statement_parts(sql, dialect="hive", *, reliable=False):
    """Use dialect tokens, not text splitting. Recovery rejects nested delimiters."""
    tokens = Dialect.get_or_raise(dialect).tokenize(sql)
    if reliable:
        closing = {
            TokenType.L_PAREN: TokenType.R_PAREN,
            TokenType.L_BRACKET: TokenType.R_BRACKET,
            TokenType.L_BRACE: TokenType.R_BRACE,
        }
        stack = []
        for token in tokens:
            kind = token.token_type
            if kind in closing:
                stack.append(closing[kind])
            elif kind in closing.values():
                if not stack or stack.pop() != kind:
                    raise SqlglotError("Unmatched delimiter; statement recovery disabled")
            elif kind == TokenType.SEMICOLON and stack:
                raise SqlglotError("Nested statement delimiter; statement recovery disabled")
            elif (kind not in {TokenType.STRING, TokenType.IDENTIFIER}
                  and token.text.lower() in {"begin", "declare", "delimiter", "procedure"}):
                raise SqlglotError("Possible procedural boundary; statement recovery disabled")
        if stack:
            raise SqlglotError("Unclosed delimiter; statement recovery disabled")
    first = 0
    for i, token in enumerate(tokens):
        if token.token_type == TokenType.SEMICOLON:
            if first < i:
                yield tokens[first:i], token.start, True
            first = i + 1
    if first < len(tokens):
        yield tokens[first:], len(sql), False


def parse_at(sql, start, end, dialect, *, original_recovery_slice=False):
    fragment = sql[start:end]
    node = parse_one_slice(fragment, dialect, original_recovery_slice=original_recovery_slice)
    for child in node.walk():
        for name in ("null_token_position", "json_path_position"):
            literal = child.meta.get(name)
            if not literal:
                continue
            lo, hi = literal["start"], literal["end"]
            if not 0 <= lo < hi <= len(fragment):
                child.meta.pop(name, None)
                continue
            literal["start"], literal["end"] = start + lo, start + hi
            last = literal["end"] - 1
            literal["line"] = sql.count("\n", 0, last) + 1
            literal["column_end"] = last - sql.rfind("\n", 0, last)
        if "start" in child.meta and "end" in child.meta:
            meta = child.meta
            meta["start"] += start
            meta["end"] += start
            pos = meta["end"]
            meta["line"] = sql.count("\n", 0, pos) + 1
            meta["col"] = pos - sql.rfind("\n", 0, pos)
    return node


@dataclass(frozen=True)
class StatementFailure:
    position: dict
    message: str


def parse_slice(sql, start, end, dialect, line, cache, *, original_recovery_slice=False):
    """Memoize only position-adjusted parse outcomes, before any scope analysis."""
    key = (dialect, start, end, original_recovery_slice)
    if key not in cache:
        try:
            cache[key] = parse_at(sql, start, end, dialect, original_recovery_slice=original_recovery_slice)
        except SqlglotError as err:
            errors = getattr(err, "errors", ())
            description = errors[0]["description"] if errors else type(err).__name__
            cache[key] = StatementFailure({"start": start, "end": end, "line": line}, description)
    return cache[key]


def macro_prefix(sql, tokens):
    return [sql[t.start:t.end + 1].lower() for t in tokens[:3]] == ["create", "temporary", "macro"]


def legacy_hive_macro(sql, tokens, end, terminated, index, cache):
    """Preserve the established Hive one-source/optional path-argument behavior."""
    if len(tokens) < 10 or not terminated:
        return None
    name, lparen, parameter, datatype, rparen = tokens[3:8]
    path_parameter = None
    body_index = 8
    if rparen.token_type == TokenType.COMMA and len(tokens) > 11:
        path_name, path_type, rparen = tokens[8:11]
        if (not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", sql[path_name.start:path_name.end + 1])
                or path_type.text.lower() != "string" or path_name.text.lower() == parameter.text.lower()):
            return None
        path_parameter = path_name.text.lower()
        body_index = 11
    if (not all(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", sql[t.start:t.end + 1])
                for t in (name, parameter))
            or lparen.token_type != TokenType.L_PAREN or rparen.token_type != TokenType.R_PAREN
            or sql[datatype.start:datatype.end + 1].lower() != "string"
            ):
        return None
    body_token = tokens[body_index]
    body = parse_slice(sql, body_token.start, end, "hive", body_token.line, cache)
    if isinstance(body, StatementFailure) or body is None:
        return None
    if any(col.table or col.is_star or col.name.lower() not in {parameter.text.lower(), path_parameter}
           for col in body.find_all(exp.Column)):
        return None
    if path_parameter and any(
        not (isinstance(col.parent, (exp.JSONExtractScalar, exp.JSONExtract))
             and col.parent.expression is col)
        for col in body.find_all(exp.Column) if col.name.lower() == path_parameter
    ):
        return None
    for sub in body.walk():
        if isinstance(sub, (exp.Query, exp.UDTF, exp.Star, exp.Window, exp.AggFunc)):
            return None
        if isinstance(sub, exp.Anonymous):
            if sub.name.lower() == name.text.lower():
                return None
    parameters = (parameter.text.lower(),)
    return Macro(name.text.lower(), parameters + ((path_parameter,) if path_parameter else ()),
                 body, index, path_parameter)


def json_read_base(node):
    """Follow only nested JSON extractions back to their original argument."""
    while type(node) in (exp.JSONExtractScalar, exp.JSONExtract):
        node = node.this
    return node


def fixed_read_macro(sql, tokens, end, terminated, index, cache, dialect):
    """A closed scalar macro with fixed reads on declared STRING formals."""
    if (not terminated or len(tokens) < 9 or tokens[4].token_type != TokenType.L_PAREN
            or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", sql[tokens[3].start:tokens[3].end + 1])):
        return None
    # The shared signature grammar admits primitive, ARRAY and MAP types,
    # not parenthesized type parameters. Leave those outside this proof.
    close = next((i for i, token in enumerate(tokens[5:], 5)
                  if token.token_type in {TokenType.L_PAREN, TokenType.R_PAREN}), len(tokens))
    if close >= len(tokens) - 1 or tokens[close].token_type != TokenType.R_PAREN:
        return None
    try:
        signature = read_macro_signature(sql[tokens[4].end + 1:tokens[close].start], dialect)
    except SqlglotError:
        return None
    if not signature:
        return None
    formals = dict(signature)
    name = tokens[3].text.lower()
    body_token = tokens[close + 1]
    body = parse_slice(sql, body_token.start, end, dialect, body_token.line, cache, original_recovery_slice=True)
    if body is None or isinstance(body, StatementFailure):
        return None
    fixed = False
    for node in body.walk():
        if (isinstance(node, (exp.Query, exp.UDTF, exp.Star, exp.Window, exp.AggFunc, exp.Command, exp.Alias,
                              exp.DDL, exp.DML))
                or (type(node) is exp.Column and (node.table or node.name.lower() not in formals))
                or (type(node) is exp.Anonymous and node.name.lower() == name)):
            return None
        if (dialect == "spark" and type(node) is exp.Literal and node.is_string
                and (node.meta.get("start") is None or not sql.startswith("'", node.meta["start"]))):
            return None
        if type(node) in (exp.JSONExtractScalar, exp.JSONExtract):
            base = json_read_base(node)
            if (type(base) is not exp.Column or formals.get(base.name.lower()) != exp.DType.TEXT
                    or not original_simple_json_path(sql, node.expression, path_tokens(node.expression),
                                                     hive_double_quotes=dialect == "hive")):
                return None
            fixed = True
    return Macro(name, tuple(formals), body, index) if fixed else None


class Analysis:
    def __init__(self, sql, dialect, source_schemas, *, allow_root_ordered_star=True):
        self.sql = sql
        self.dialect = dialect
        self.uses = []
        self.macro_argument_reads = {}
        self.macro_read_scopes = set()
        self.union_output_reads = []
        self.mappings = []
        self.generators = []
        self.on_query = None
        self.on_statement = None
        self.projection_occurrences = {}
        self.generator_outputs = {}
        self.tuple_overridden = False
        self.group_alias_gaps = set()
        self.windows = []
        self.row_selections = []
        self.locally_reviewable_projection_only = False
        self.projection_slot_counts = None
        self.no_json_projection = False
        self.has_unverified_root_projection = False
        self.allow_text_map_evidence = False
        self.allow_fixed_map_evidence = False
        self.fixed_map_overridden = False
        self.allow_multi_coalesce = False
        self.on_concat_literal_site = None
        self.verified_concat = None
        self.verified_hive_root = None
        self.allow_concat_literal_site = False
        self.concat_literal_sites = set()
        self.source_string_tokens = None
        self.call_closers = None
        self.opaque_call_arguments = []
        self.unknowns = []
        self.active = set()
        self.statement = 0
        self.macros = {}
        self.seen_macros = set()
        self.macro_context = None
        self.macro_path_argument = None
        self.macro_path_statement = None
        self.expanding_macros = set()
        self.json_builtin_overridden = False
        self.declarations, self.ignored_schemas, self.string_columns = binding_declarations(source_schemas, dialect)
        self.ordered_star_receipts = {name: source_schemas[name].get("select_star_order")
                                      for name in self.declarations}
        self.allow_root_ordered_star = allow_root_ordered_star
        self.applied_schemas = {}

    def evidence(self, node):
        # SQLGlot spans often cover the function-name or identifier token only.
        m = node.meta
        if "start" not in m and isinstance(node, exp.Column):
            m = node.this.meta
        position = None
        if "start" in m and "end" in m:
            position = {"start": m["start"], "end": m["end"] + 1,
                        "line": m.get("line"), "column_end": m.get("col")}
        return {"statement": self.statement, "position": position,
                "expression": node.sql(dialect=self.dialect)}

    def call_closer(self, name_end):
        # Pair lexical parentheses once; strings and comments cannot close calls.
        if self.call_closers is None:
            self.call_closers = {}
            stack = []
            previous_end = None
            try:
                tokens = Dialect.get_or_raise(self.dialect).tokenize(self.sql)
            except SqlglotError:
                return None
            for t in tokens:
                if t.token_type == TokenType.L_PAREN:
                    stack.append(previous_end)
                elif t.token_type == TokenType.R_PAREN and stack:
                    self.call_closers[stack.pop()] = t
                elif t.token_type == TokenType.SEMICOLON:
                    stack.clear()
                previous_end = t.end + 1
        return self.call_closers.get(name_end)

    def observe_opaque_arguments(self, node, operands, values, scope, clause, role):
        """Direct column operands with original call and source-binding evidence."""
        def dotted_name(parts):
            positions = [part.meta for part in parts]
            if not positions or any('start' not in p or 'end' not in p for p in positions):
                return None
            for i, (part, p) in enumerate(zip(parts, positions)):
                token = self.sql[p['start']:p['end'] + 1]
                if not re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', token) or token.lower() != part.name.lower():
                    return None
                if i and self.sql[positions[i-1]['end']+1:p['start']].strip() != '.':
                    return None
            return {'start': positions[0]['start'], 'end': positions[-1]['end'] + 1,
                    'line': positions[0].get('line'), 'column_end': positions[-1].get('col')}

        prefix = []
        if isinstance(node.parent, exp.Dot):
            if node.parent.expression is not node:
                return
            prefix = node.parent.this.flatten() if isinstance(node.parent.this, exp.Dot) else [node.parent.this]
            prefix = list(prefix)
            if not all(type(p) is exp.Identifier for p in prefix):
                return
        parts = [*prefix, node]
        call = dotted_name(parts)
        if call is None or self.macro_context is not None:
            return
        closer = self.call_closer(call['end'])
        if closer is None:
            return
        span = {**call, 'end': closer.end + 1, 'column_end': closer.col}
        for slot, (operand, value) in enumerate(zip(operands, values), 1):
            if (type(operand) is not exp.Column or operand.is_star or value.exact is None
                    or not value.source_binding_status or value.kind not in {'WHOLE_RAW', 'EXTRACT'}):
                continue
            arg = dotted_name(operand.parts)
            if arg is None or not call['end'] <= arg['start'] < arg['end'] <= closer.start:
                continue
            row = {'statement': self.statement, 'scope': self.scope_ids[scope], 'clause': clause,
                   'role': role, 'operation': 'OPAQUE_CALL_ARGUMENT', 'semantics': 'OPAQUE',
                   'callee': '.'.join(p.name.lower() for p in parts), 'call_position': call,
                   'call_span': span, 'source_binding_status': value.source_binding_status,
                   'leaf_position': self.evidence(node)['position'], 'argument_slot': slot,
                   'argument_position': arg, 'source': value.exact.as_dict()}
            if row not in self.opaque_call_arguments:
                self.opaque_call_arguments.append(row)

    def map_key_position(self, node):
        """Locate a literal only when AST and original-source tokenizer agree."""
        start, end = node.meta.get("start"), node.meta.get("end")
        if (type(start) is not int or type(end) is not int
                or not 0 <= start <= end < len(self.sql)):
            return None
        if self.source_string_tokens is None:
            try:
                self.source_string_tokens = {
                    (t.start, t.end): t for t in Dialect.get_or_raise(self.dialect).tokenize(self.sql)
                    if t.token_type == TokenType.STRING
                }
            except SqlglotError:
                self.source_string_tokens = {}
        token = self.source_string_tokens.get((start, end))
        if token is None or token.text != node.this:
            return None
        # Token bounds include quotes; API offsets are half-open code points.
        return {"start": start, "end": end + 1, "line": token.line, "column_end": token.col}

    def is_unqualified_builtin(self, node, name):
        if name == "get_json_object" and self.json_builtin_overridden:
            return False
        meta = node.meta
        return ("start" in meta and "end" in meta and not isinstance(node.parent, exp.Dot)
                and self.sql[meta["start"]:meta["end"] + 1].lower() == name)

    def verified_hive_root_position(self, extractor, path):
        proof = self.verified_hive_root
        if proof is None or proof.statement != self.statement or type(path) is not exp.Literal or not path.is_string:
            return None
        raw = self.map_key_position(path)
        end = self.call_closer(extractor.meta["end"] + 1)
        if (raw is not None and (raw["start"], raw["end"]) == proof.path_span
                and end is not None and (extractor.meta["start"], end.end + 1) == proof.call_span):
            return raw
        return None

    def observe_concat_literal_site(self, extractor, path):
        if (not self.allow_concat_literal_site or self.macro_context is not None
                or type(path) is not exp.Concat or extractor.expression is not path
                or not self.is_unqualified_builtin(path, "concat")
                or not only_projection_args(path, {"expressions", "safe", "coalesce"})
                or path.args.get("safe") is not True or path.args.get("coalesce") is not False
                or len(path.expressions) < 2):
            return
        args = []
        for arg in path.expressions:
            if (type(arg) is not exp.Literal or not arg.is_string
                    or any(c in arg.this for c in "'\\\r\n")):
                return
            pos = self.map_key_position(arg)
            if pos is None:
                return
            start, end = pos["start"], pos["end"]
            if self.sql[start:end] != "'" + arg.this + "'" or (args and args[-1].span[1] > start):
                return
            args.append(ConcatLiteralArgument(arg.this, (start, end)))
        closer = self.call_closer(path.meta["end"] + 1)
        outer_closer = self.call_closer(extractor.meta["end"] + 1)
        if closer is None or outer_closer is None:
            return
        start, end = path.meta["start"], closer.end + 1
        outer_start, outer_end = extractor.meta["start"], outer_closer.end + 1
        if not (0 <= outer_start < start < args[0].span[0] <= args[-1].span[1] < end < outer_end <= len(self.sql)):
            return
        site = ConcatLiteralSite(self.statement, (start, end), (outer_start, outer_end), tuple(args))
        if site not in self.concat_literal_sites:
            self.concat_literal_sites.add(site)
            if self.on_concat_literal_site is not None:
                self.on_concat_literal_site(site)
        return site

    def located_evidence(self, node):
        evidence = self.evidence(node)
        if self.macro_context is not None:
            macro, _, call_evidence = self.macro_context
            formal = json_read_base(node)
            slot = (macro.parameters.index(formal.name.lower()) + 1 if type(formal) is exp.Column
                    and formal.name.lower() in macro.parameters else None)
            if slot is None and (len(macro.parameters) == 1 or macro.path_parameter):
                slot = 1
            evidence["statement"] = macro.statement
            evidence["macro"] = {
                "name": macro.name, **({"parameter_slot": slot} if slot is not None else {}),
                "definition": {"statement": macro.statement, "position": evidence["position"]},
                "call": call_evidence,
            }
            if self.macro_path_argument is not None:
                evidence["macro"]["path_argument"] = {
                    "parameter_slot": 2, **self.evidence(self.macro_path_argument),
                    "statement": self.macro_path_statement}
        return evidence

    def unknown(self, code, node, clause=None, inputs=()):
        self.unknowns.append({"code": code, "clause": clause,
                              "inputs": [o.as_dict() for o in inputs], **self.located_evidence(node)})

    def use(self, origin, role, clause, kind, node, **extra):
        if kind == "EXTRACT" and type(node.expression) is exp.JSONPath:
            # Only the original-input parser supplies a verified literal span.
            path_position = node.expression.meta.get("json_path_position")
            if path_position is not None:
                extra["json_path_position"] = dict(path_position)
        if clause in {"GROUP_BY", "WINDOW_PARTITION", "WINDOW_ORDER"}:
            extra["scope"] = self.current_scope_id
        self.uses.append({**origin.as_dict(), "role": role, "clause": clause, "kind": kind,
                          **self.located_evidence(node), **extra})

    def consumed_macro_formals(self, macro, ancestors=()):
        """Prove consumption for a closed predicate, not for an opaque function."""
        if macro.name in ancestors:
            return set()

        def need(node):
            kind = type(node)
            if kind is exp.Column and not node.table:
                return {node.name.lower()}
            if kind is exp.Paren:
                return need(node.this)
            if kind is exp.If and "if" not in self.seen_macros:
                yes, no = node.args.get("true"), node.args.get("false")
                if type(node.this) is exp.Boolean:
                    return need(yes if node.this.this else no)
                if type(node.this) is exp.Null:
                    return need(no)
                if type(yes) in (exp.Literal, exp.Boolean, exp.Null) and yes == no:
                    return set()
                return need(node.this) | (need(yes) & need(no))
            if kind in (exp.And, exp.Or):
                if any(type(arg) is exp.Boolean and arg.this == (kind is exp.Or)
                       for arg in (node.this, node.expression)):
                    return set()
                return need(node.this) & need(node.expression)
            if kind is exp.Is and type(node.expression) is exp.Null:
                return need(node.this)
            if kind in (exp.EQ, exp.NEQ) and all(type(arg) is not exp.Null for arg in (node.this, node.expression)):
                return need(node.this) | need(node.expression)
            builtin = {exp.Coalesce: "coalesce", exp.ArraySize: "size", exp.RegexpSplit: "split"}.get(kind)
            if (builtin and builtin not in self.seen_macros and self.is_unqualified_builtin(node, builtin)
                    and (kind is not exp.RegexpSplit
                         or type(node.expression) is exp.Literal and node.expression.is_string)):
                return need(node.this)
            if kind is exp.Anonymous and not isinstance(node.parent, exp.Dot):
                called = self.macros.get(node.name.lower())
                if called is not None and not called.path_parameter and len(called.parameters) == len(node.expressions):
                    needed = self.consumed_macro_formals(called, (*ancestors, macro.name))
                    return set().union(*(need(arg) for name, arg in zip(called.parameters, node.expressions)
                                         if name in needed))
            return set()

        return need(macro.body) & set(macro.parameters)

    def queue_macro_argument_reads(self, macro, args, values, call, scope, role, clause):
        # A read in a pruned branch must not become evidence just because SQLGlot
        # visited that branch. Keep this new evidence to live projection paths.
        if scope not in self.macro_read_scopes or clause != "SELECT":
            return frozenset()
        where = scope.expression.args.get("where")
        if where is not None and (type(where.this) is exp.Null
                                  or type(where.this) is exp.Boolean and not where.this.this):
            return frozenset()
        child = call
        while child.parent is not None and child is not scope.expression:
            parent = child.parent
            if type(parent) is exp.Case:
                return frozenset()
            if type(parent) is exp.If and child is not parent.this:
                if (type(parent.this) not in (exp.Boolean, exp.Null)
                        or child is not parent.args.get("true" if parent.this.this else "false")):
                    return frozenset()
            if type(parent) is exp.Coalesce and child is not parent.this:
                return frozenset()
            if type(parent) in (exp.And, exp.Or):
                return frozenset()
            child = parent
        pending = set()
        consumed = self.consumed_macro_formals(macro)
        for slot, (formal, arg) in enumerate(zip(macro.parameters, args, strict=True), 1):
            if formal not in consumed or formal not in values:
                continue
            value = values[formal]
            if (type(arg) not in (exp.JSONExtractScalar, exp.JSONExtract) or type(arg.this) is not exp.Column
                    or value.kind != "EXTRACT" or value.exact is None
                    or value.source_binding_status != "SQL_NAMED_RELATION_COLUMN"
                    or value.exact.tokens != path_tokens(arg.expression)):
                continue
            origin = value.exact.as_dict()
            path = origin["path"]
            if not re.fullmatch(r"\$(?:\.[A-Za-z_][A-Za-z_0-9]*|\[[0-9]{1,9}\])+", path):
                continue
            evidence = self.evidence(arg)
            position = evidence["position"]
            closer = self.call_closer(position["end"]) if position is not None else None
            if closer is None:
                continue
            literal = re.search(r",\s*('" + re.escape(path) + r"')\s*\Z",
                                self.sql[position["end"]:closer.start])
            if literal is None:
                continue
            start = position["end"] + literal.start(1)
            end = position["end"] + literal.end(1)
            key = (self.statement, position["start"], value.exact)
            if key not in self.macro_argument_reads:
                self.macro_argument_reads[key] = (-1 - len(self.macro_argument_reads), {
                    **origin, "role": role, "clause": clause, "kind": "EXTRACT", **evidence,
                    "json_path_position": {"start": start, "end": end, "line": self.sql.count("\n", 0, end) + 1,
                                           "column_end": end - 1 - self.sql.rfind("\n", 0, end)},
                    "macro_argument": {"name": macro.name, "parameter_slot": slot, "call": self.evidence(call)},
                })
            pending.add(self.macro_argument_reads[key][0])
        return frozenset(pending)

    def expand_macro(self, call, scope, outputs, role, clause, record):
        macro = self.macros[call.name.lower()]
        if macro.name in self.expanding_macros:
            self.unknown("RECURSIVE_MACRO_UNVERIFIED", call, clause)
            return Value(kind="UNKNOWN")
        args = call.expressions
        if (len(args) != len(macro.parameters)
                or (macro.path_parameter and (type(args[1]) is not exp.Literal or not args[1].is_string))):
            children = [self.expression(a, scope, outputs, role, clause, record=record) for a in args]
            value = combine(children, "UNKNOWN")
            self.unknown("UNSUPPORTED_MACRO_ARGUMENT", call, clause, value.inputs)
            return value
        values = {name: self.expression(arg, scope, outputs, role, clause, record=False)
                  for name, arg in zip(macro.parameters, args, strict=True) if name != macro.path_parameter}
        if len(values) == 1:
            value = next(iter(values.values()))
            if value.exact is None:
                self.unknown("UNBOUND_MACRO_ARGUMENT", call, clause, value.inputs)
                return combine((value,), "UNKNOWN")
        call_evidence = self.evidence(call)
        if self.macro_context is not None:
            call_evidence["parent_call"] = self.macro_context[2]
            call_evidence["statement"] = self.macro_context[0].statement
        prev = len(self.unknowns)
        previous_context, previous_path = self.macro_context, self.macro_path_argument
        previous_path_statement = self.macro_path_statement
        self.macro_path_statement = previous_context[0].statement if previous_context else self.statement
        self.macro_context = (macro, values, call_evidence)
        self.macro_path_argument = args[1] if macro.path_parameter else None
        self.expanding_macros.add(macro.name)
        try:
            result = self.expression(macro.body, scope, outputs, role, clause, record=record)
        finally:
            self.expanding_macros.remove(macro.name)
            self.macro_context, self.macro_path_argument = previous_context, previous_path
            self.macro_path_statement = previous_path_statement
        if self.dialect == "hive" and record and previous_context is None:
            pending = self.queue_macro_argument_reads(macro, args, values, call, scope, role, clause)
            if pending:
                result = replace(result, slots=result.slots | pending)
        return combine((result,), "UNKNOWN") if len(self.unknowns) > prev else result

    @staticmethod
    def relations(scope):
        return (dict(scope.lateral_sources) if isinstance(scope.expression, exp.UDTF)
                else {k: v for k, (_, v) in scope.selected_sources.items()})

    def declared_columns(self, table):
        # Exact SQL relation spelling, no aliases, suffix matches or guessed
        # catalog. Skip multipart names that would collide when joined by dots.
        parts = table.parts
        if (table.alias_column_names or not parts
                or any(not isinstance(p, exp.Identifier) or "." in p.name for p in parts)):
            return None
        relation = ".".join(p.name for p in parts)
        declaration = self.declarations.get(relation)
        if declaration is None:
            return None
        columns, provenance = declaration
        self.applied_schemas[relation] = provenance
        return columns

    def table_may_have_column(self, table, name):
        if table.alias_column_names:
            return name in {column.lower() for column in table.alias_column_names}
        columns = self.declared_columns(table)
        return columns is None or name in columns

    @staticmethod
    def _reference_columns(scope, alias):
        if isinstance(scope.expression, exp.UDTF):
            scope = scope.parent
        ref = scope.selected_sources.get(alias, (None,))[0] if scope is not None else None
        return [s.lower() for s in ref.alias_column_names] if isinstance(ref, exp.Table) else []

    def _producer_name(self, scope, alias, producer, name):
        """A CTE's exported name and the referencing occurrence's name may differ."""
        visible = self._reference_columns(scope, alias)
        if not visible:
            return name
        items = producer.expression.selects
        original = ([s.lower() for s in producer.outer_columns] if producer.outer_columns
                    else [item.alias_or_name.lower() for item in items])
        if (producer in self.open_scopes or len(items) != len(visible) or len(original) != len(visible)
                or len(set(visible)) != len(visible) or name not in visible
                or any(item.is_star or isinstance(item, exp.Aliases) for item in items)):
            return None
        mapped = original[visible.index(name)]
        return mapped if mapped and original.count(mapped) == 1 else None

    def _declared_order(self, table):
        source = ".".join(p.name for p in table.parts)
        declaration = self.declarations.get(source)
        if (self.dialect != "spark" or not declaration or not isinstance(table.this, exp.Identifier)
                or not all(re.fullmatch(r"[A-Za-z_]\w*", p.name, re.ASCII) for p in table.parts)
                or sum(key.lower() == source.lower() for key in (*self.declarations, *self.ignored_schemas)) != 1):
            return ()
        order = declared_input_order(self.ordered_star_receipts.get(source), declaration[1]["version"], declaration[0])
        if not order:
            return ()
        self.applied_schemas[source] = declaration[1]
        return [Origin(source, column) for column in order]

    def _physical_alias_value(self, table, name):
        aliases = [item.lower() for item in table.alias_column_names]
        if (not all(re.fullmatch(r"[a-z_]\w*", s, re.ASCII) for s in aliases)
                or len(set(aliases)) != len(aliases) or name not in aliases):
            return None
        order = self._declared_order(table)
        if len(order) != len(aliases):
            return None
        origin = order[aliases.index(name)]
        # The SQL token names an alias, not the physical endpoint. Do not
        # mint the direct SQL_NAMED_RELATION_COLUMN witness for this read.
        return Value((origin,), kind="WHOLE_RAW", exact=origin)

    def column_candidates(self, node, scope, outputs):
        sources = self.relations(scope)
        name = node.name.lower()
        if node.table:
            return [alias for alias in sources if alias.lower() == node.table.lower()]
        candidates = []
        for alias, src in sources.items():
            if isinstance(src, exp.Table):
                visible = self.table_may_have_column(src, name)
            elif aliases := self._reference_columns(scope, alias):
                visible = name in aliases
            else:
                visible = name in outputs.get(src, {}) or src in self.open_scopes
            if visible:
                candidates.append(alias)
        return candidates

    def resolve(self, node, scope, outputs, clause):
        name = node.name.lower()
        candidates = self.column_candidates(node, scope, outputs)
        if len(candidates) != 1:
            code = "AMBIGUOUS_COLUMN" if candidates else "UNBOUND_COLUMN"
            self.unknown(code, node, clause)
            return Value(kind="UNKNOWN")
        src = self.relations(scope)[candidates[0]]
        if isinstance(src, exp.Table):
            if not isinstance(src.this, exp.Identifier):
                self.unknown("UNSUPPORTED_SOURCE", node, clause)
                return Value(kind="UNKNOWN")
            if node.db and (node.db.lower(), node.catalog.lower()) != (
                src.db.lower(), src.catalog.lower()
            ):
                self.unknown("UNBOUND_COLUMN", node, clause)
                return Value(kind="UNKNOWN")
            # Qualification selects a relation, but does not prove that the
            # column exists when its complete declaration explicitly excludes it.
            if src.alias_column_names:
                value = self._physical_alias_value(src, name)
                if value is None:
                    self.unknown("UNSUPPORTED_SOURCE", node, clause)
                    return Value(kind="UNKNOWN")
                return value
            if node.table and not self.table_may_have_column(src, name):
                self.unknown("UNBOUND_COLUMN", node, clause)
                return Value(kind="UNKNOWN")
            # Keep the exact selected Table for a direct JSON argument only. A
            # Scope/CTE result can carry the same Origin but is not this binding.
            parent = node.parent
            while type(parent) is exp.Paren:
                parent = parent.parent
            if type(parent) in (exp.JSONExtractScalar, exp.JSONExtract):
                self.direct_json_relations[id(node)] = (scope, src)
            origin = Origin(".".join(p.name for p in src.parts), node.name)
            self.on_column_binding(node, scope, clause, {
                "kind": "NAMED_SOURCE", "source": origin.source, "column": origin.column})
            return passthrough(origin)
        if node.db or node.catalog:
            self.unknown("UNBOUND_COLUMN", node, clause)
            return Value(kind="UNKNOWN")
        name = self._producer_name(scope, candidates[0], src, name)
        value = outputs.get(src, {}).get(name)
        if name in self.unresolved_star_outputs.get(src, ()):
            return Value(kind='UNKNOWN')
        if value is None:
            self.unknown("UNBOUND_COLUMN", node, clause)
            return Value(kind="UNKNOWN")
        generator_output = self.generator_outputs.get((self.scope_ids[src], name))
        if generator_output is not None:
            self.on_column_binding(node, scope, clause, generator_output)
            return value
        ordered = self.ordered_derived_ports.get(src, {}).get(name)
        if ordered is not None:
            binding = {"kind": "DECLARED_ORDERED_PROJECTION", "producer": ordered}
            position = self.evidence(node)["position"]
            if position:
                self.ordered_star_references[id(node)] = {**binding, "column_position": position}
            self.on_column_binding(node, scope, clause, binding)
            return value
        names = ([s.lower() for s in src.outer_columns] if src.outer_columns
                 else [item.alias_or_name.lower() for item in src.expression.selects])
        if names.count(name) == 1 and not (src.outer_columns and any(p.is_star for p in src.expression.selects)):
            producer = {"statement": self.statement, "scope": self.scope_ids[src],
                        "slot": names.index(name) + 1}
            if any(all(mapping.get(k) == v for k, v in producer.items()) for mapping in self.mappings):
                binding = {"kind": "PROJECTION", "producer": producer}
                if self.on_query is not None:
                    position = self.evidence(node)["position"]
                    if position:
                        self.projection_occurrences[(scope, id(node))] = (src, value.kind, binding, position)
                self.on_column_binding(node, scope, clause, binding)
                relay = self.union_relays.get((src, producer["slot"]))
                direct_union = type(src.expression) is exp.Union
                if (direct_union or relay) and (node.table or self.unqualified_union_column(
                    node, scope, joined_binding=(candidates[0], outputs)
                )):
                    self.union_occurrence_producers[id(node)] = (
                        relay["producer"] if relay else producer,
                        relay is not None or (src, producer["slot"]) in self.union_readable_slots,
                        candidates[0], relay,
                    )
        return value

    def unqualified_union_column(self, node, scope, own_projection=None, *, joined_binding=None):
        # The resolver already chose the unique input. Do not use bare names
        # when another relation's output names or a local alias are in doubt.
        select = scope.expression
        from_clause = select.args.get("from_")
        if (type(select) is not exp.Select or type(from_clause) is not exp.From
                or type(from_clause.this) not in {exp.Table, exp.Subquery}
                or select.args.get("laterals")):
            return False
        if select.args.get("joins"):
            if joined_binding is None or not self.union_join_inputs_verified(node, scope, *joined_binding):
                return False
        elif len(scope.selected_sources) != 1:
            return False
        aliases = self.union_projection_aliases.get(scope)
        if aliases is None:
            aliases = {}
            for item in select.expressions:
                if type(item) is exp.Alias:
                    aliases.setdefault(item.alias.lower(), []).append(item)
            self.union_projection_aliases[scope] = aliases
        matches = aliases.get(node.name.lower(), ())
        return not matches or (len(matches) == 1 and matches[0] is own_projection)

    def union_join_inputs_verified(self, node, scope, selected_alias, outputs):
        joins = scope.expression.args["joins"]
        sources = scope.selected_sources
        if len(sources) != len(joins) + 1:
            return False
        for join in joins:
            if (join.kind not in {"", "INNER", "OUTER", "CROSS"}
                    or join.side not in {"", "LEFT", "RIGHT", "FULL"}
                    or not only_projection_args(join, {"this", "kind", "side", "on"})
                    or (join.kind != "CROSS" and join.args.get("on") is None)):
                return False
        name = node.name.lower()
        for alias, (relation, source) in sources.items():
            if type(relation) is exp.Table:
                allowed = {"this", "db", "catalog", "alias"}
            elif type(relation) is exp.Subquery:
                allowed = {"this", "alias"}
            else:
                # SQLGlot uses the inner SELECT/UNION as the occurrence for
                # a derived table. Check the enclosing FROM/JOIN expression.
                relation = relation.parent
                if type(relation) is not exp.Subquery:
                    return False
                allowed = {"this", "alias"}
            if not only_projection_args(relation, allowed) or relation.alias_column_names:
                return False
            if alias == selected_alias:
                continue
            if type(source) is exp.Table:
                columns = self.declared_columns(source)
                if columns is None or name in columns:
                    return False
            elif (not isinstance(source, Scope) or type(source.expression) is not exp.Select
                  or source in self.open_scopes or source.outer_columns):
                return False
            else:
                items = source.expression.selects
                names = [item.alias_or_name.lower() for item in items]
                if (any(not n or item.is_star for n, item in zip(names, items))
                        or len(set(names)) != len(names) or set(names) != set(outputs.get(source, {}))
                        or name in names):
                    return False
        return True

    def remember_union_relay(self, scope, item, port):
        column = item.this if type(item) is exp.Alias else item
        if type(column) is not exp.Column:
            return
        evidence = self.union_occurrence_producers.get(id(column))
        if evidence is None or not evidence[1] or evidence[3] is not None:
            return  # Only one ordinary CTE projection may be crossed.
        endpoint, _, _, _ = evidence
        position = self.identifier_anchor(column.this, column.name)
        output = item.args.get("alias") if type(item) is exp.Alias else column.this
        if (position and type(output) is exp.Identifier and not output.quoted
                and self.identifier_anchor(output, output.name)):
            self.union_relays[scope, port["slot"]] = {
                "producer": endpoint, "consumer": port, "position": position,
            }

    def union_case_guard_context(self, node, scope):
        parts = []
        current = node
        while (parent := current.parent) is not None:
            if isinstance(parent, exp.Query):
                if (parent is scope.expression and type(parent) is exp.Select
                        and any(p["part"] == "GUARD" for p in parts)):
                    for slot, item in enumerate(parent.expressions, 1):
                        if item is current and item.alias_or_name:
                            return {"projection": {"statement": self.statement,
                                 "scope": self.scope_ids[scope], "slot": slot},
                                "parts": list(reversed(parts))}
                return None
            if type(parent) is exp.If and parent.arg_key == "ifs" and type(parent.parent) is exp.Case:
                arms = parent.parent.args["ifs"]
                if current is parent.this or current is parent.args.get("true"):
                    slot = next((i for i, arm in enumerate(arms, 1) if arm is parent), None)
                    if slot is not None:
                        parts.append({"part": "GUARD" if current is parent.this else "VALUE",
                                      "arm_slot": slot})
            elif type(parent) is exp.Case:
                if current is parent.this:
                    parts.append({"part": "OPERAND"})
                elif current is parent.args.get("default"):
                    parts.append({"part": "VALUE", "arm_slot": len(parent.args["ifs"]) + 1})
            current = parent
        return None

    @staticmethod
    def join_input_visible(call, scope, table):
        """Check the resolved Table by identity in this ON's input prefix."""
        query = scope.expression
        child = call
        while child.parent is not None and child.parent is not query:
            parent = child.parent
            if isinstance(parent, exp.Query):
                return False  # A nested query has its own name-resolution boundary.
            if isinstance(parent, exp.Join):
                if parent.args.get("on") is not child or parent.parent is not query:
                    return False
                from_ = query.args.get("from_")
                if from_ is None:
                    return False
                visible = [from_.this]
                for join in query.args.get("joins") or ():
                    if join is parent:
                        return join.this is table or any(src is table for src in visible)
                    # Do not model retained inputs of semi/anti or exotic joins.
                    if join.kind not in ("", "INNER", "OUTER", "CROSS"):
                        return False
                    visible.append(join.this)
                return False
            child = parent
        return False

    def named_json_read_binding(self, call, column, scope):
        resolved = self.direct_json_relations.get(id(column))
        if resolved is None or resolved[0] is not scope or self.macro_context is not None:
            return None
        table = resolved[1]
        if (call.find_ancestor(exp.Query) is not scope.expression
                or table.find_ancestor(exp.Query) is not scope.expression):
            return None

        def anchor(identifier):
            if type(identifier) is not exp.Identifier:
                return None
            pos = self.evidence(identifier)["position"]
            if pos:
                raw = self.sql[pos["start"]:pos["end"]]
                if (raw == identifier.name or (identifier.quoted and raw[:1] == raw[-1:] == "`"
                        and raw[1:-1].replace("``", "`") == identifier.name)):
                    return pos
            return None

        parts = [anchor(part) for part in table.parts]
        alias = table.args.get("alias")
        declaration = anchor(alias.this) if alias else parts[-1]
        reference = anchor(column.this)
        qualifier = anchor(column.args.get("table")) if column.table else None
        call_pos = self.evidence(call)["position"]
        if (not all(parts) or not declaration or not reference or (column.table and not qualifier)
                or not call_pos or self.sql[call_pos["start"]:call_pos["end"]].lower() != "get_json_object"):
            return None
        scope_id = self.scope_ids[scope]
        return {"kind": "SQL_NAMED_RELATION_COLUMN", "scope": scope_id, "column_position": reference,
                "qualifier_position": qualifier, "relation_instance": {
                    "statement": self.statement, "declaration_scope": scope_id, "name": table.alias_or_name,
                    "declaration_position": declaration, "table_part_positions": parts}}

    def union_path_site(self, call, column, scope, role, clause):
        if self.macro_context is not None or type(column) is not exp.Column:
            return None
        binding = self.union_occurrence_producers.get(id(column))
        if binding is None:
            return None

        select = scope.expression
        parent = call.parent
        consumer = None
        case_context = None
        if clause == "SELECT" and role == "VALUE":
            item = parent if type(parent) is exp.Alias else call
            slot = next((i for i, projection in enumerate(select.expressions, 1)
                         if projection is item), None)
            if slot is None or not item.alias_or_name:
                return
            consumer = {"statement": self.statement, "scope": self.scope_ids[scope], "slot": slot}
        elif clause == "SELECT" and role == "CONDITION":
            case_context = self.union_case_guard_context(call, scope)
            if case_context is None:
                return None
        elif clause == "WHERE" and role == "CONDITION" and type(parent) is exp.EQ:
            other = parent.expression if parent.this is call else parent.this
            where = select.args.get("where")
            if (type(other) is not exp.Literal or not other.is_string
                    or type(where) is not exp.Where or where.this is not parent):
                return
        else:
            return

        return binding, consumer, case_context

    def observe_union_path_argument(self, call, column, scope, role, clause, tokens, site):
        (producer, verified_slot, relation_alias, relay), consumer, case_context = site
        if not verified_slot or not tokens or len(tokens) != 1 or tokens[0][0] != "key":
            return
        position = self.identifier_anchor(column.this, column.name)
        call_position = self.evidence(call)["position"]
        path_position = call.expression.meta.get("json_path_position")
        if (not position or not call_position or not path_position
                or not (call_position["end"] <= position["start"] < position["end"]
                        <= path_position["start"] < path_position["end"] <= len(self.sql))):
            return
        self.union_output_reads.append({
            "statement": self.statement, "scope": self.scope_ids[scope],
            "producer": producer, "consumer": consumer, "clause": clause, "role": role,
            "relation_alias": relation_alias, "column": column.name,
            **({"qualification": "UNQUALIFIED"} if not column.table else {}),
            **({"via": [relay]} if relay else {}),
            **({"select_case": case_context} if case_context else {}),
            "position": position, "call_position": call_position,
            "json_path_position": dict(path_position),
            "operation": "JSON_PATH_ON_UNION_SLOT",
            "path_tokens": [{"kind": kind, "value": value} for kind, value in tokens],
            "value_semantics": "UNVERIFIED", "rowset_verified": False,
        })

    def on_column_binding(self, node, scope, clause, binding):
        """Extension hook reached only after the existing resolver accepts a binding."""

    def same_group_input(self, column, projection, scope, outputs):
        if projection is None:
            return False
        item, value = projection
        direct = item.this if isinstance(item, exp.Alias) else item
        if (not isinstance(direct, exp.Column) or direct.is_star or direct.db or direct.catalog
                or column.name.lower() != direct.name.lower() or value.kind == "UNKNOWN"):
            return False
        bare = self.column_candidates(column, scope, outputs)
        return len(bare) == 1 and bare == self.column_candidates(direct, scope, outputs)

    def expression(self, node, scope, outputs, role, clause, *, record=True):
        def read(child, child_role=role, *, record_child=record):
            return self.expression(child, scope, outputs, child_role, clause, record=record_child)

        if isinstance(node, (exp.Null, exp.Literal, exp.Boolean)):
            return Value(kind="CONSTANT")
        if isinstance(node, (exp.Alias, exp.Paren)):
            return read(node.this)
        if (isinstance(node, exp.Anonymous)
                and not isinstance(node.parent, exp.Dot) and node.name.lower() in self.macros
                and (self.dialect != "spark" or self.is_unqualified_builtin(node, node.name.lower()))):
            if self.macro_context is not None and node.name.lower() == self.macro_context[0].name:
                self.unknown("RECURSIVE_MACRO_UNVERIFIED", node, clause)
                return Value(kind="UNKNOWN")
            return self.expand_macro(node, scope, outputs, role, clause, record)
        if isinstance(node, exp.Column):
            if id(node) in self.group_alias_gaps:
                return Value(kind="UNKNOWN")
            if (clause == "ORDER_BY" and not node.table and isinstance(scope.expression, exp.Select)
                    and node.find_ancestor(exp.Select) is scope.expression
                    and has_generator_alias(scope.expression.selects, node.name)):
                # Keep independent sort keys and qualified physical references.
                # The result-demand pass follows the generator's slot by ordinal.
                self.unknown("POSSIBLE_OUTPUT_ALIAS", node, clause)
                return Value(kind="UNKNOWN")
            if node.is_star:
                self.unknown("UNEXPANDED_STAR", node, clause)
                return Value(kind="UNKNOWN")
            if self.macro_context is not None:
                val = self.macro_context[1].get(node.name.lower(), Value(kind="UNKNOWN"))
            else:
                val = self.resolve(node, scope, outputs, clause)
            if record:
                for o in val.inputs:
                    if role != "VALUE" or val.kind == "WHOLE_RAW":
                        self.use(o, role if role != "VALUE" else "CARRIER", clause,
                                 "BOUND_READ" if o.tokens else "WHOLE_RAW", node)
            return val
        if isinstance(node, (exp.JSONExtractScalar, exp.JSONExtract)):
            base_node = node.this
            while isinstance(base_node, exp.Paren):
                base_node = base_node.this
            body = read(node.this, record_child=record and not isinstance(base_node, exp.Column))
            path_expression = node.expression
            if (self.macro_context is not None and self.macro_path_argument is not None
                    and type(path_expression) is exp.Column and not path_expression.table
                    and path_expression.name.lower() == self.macro_context[0].path_parameter):
                path_expression = Dialect.get_or_raise(self.dialect).to_json_path(self.macro_path_argument)
            # An AST CONCAT (even literal-only) does not identify the actually
            # resolved Spark builtin. Do not treat it as an ordinary path.
            tokens = path_tokens(path_expression)
            builtin = self.is_unqualified_builtin(node, "get_json_object")
            hive_root_position = None
            if (builtin and tokens is None and clause in {"SELECT", "WHERE"} and body.exact is not None
                    and body.source_binding_status == "SQL_NAMED_RELATION_COLUMN"):
                hive_root_position = self.verified_hive_root_position(node, path_expression)
                if hive_root_position is not None:
                    tokens = self.verified_hive_root.tokens
            bound_concat = None
            if ((record or self.verified_concat is not None) and builtin
                    and tokens is None and body.exact is not None):
                site = self.observe_concat_literal_site(node, path_expression)
                if (self.verified_concat is not None and site == self.verified_concat.site
                        and clause in {"SELECT", "WHERE"}
                        and body.source_binding_status == "SQL_NAMED_RELATION_COLUMN"):
                    bound_concat = site
                    tokens = self.verified_concat.tokens
            candidate = None
            if (tokens is None and builtin and self.dialect == "spark" and body.exact is not None
                    and isinstance(node.expression, exp.Concat)
                    and self.is_unqualified_builtin(node.expression, "concat")):
                candidate = finite_case_keys(node.expression)
            if not builtin or (tokens is None and candidate is None):
                self.unknown("UNSUPPORTED_JSON_PATH", node, clause, body.inputs)
                extra = (read(node.expression) if node.expression is not None
                         and not isinstance(node.expression, exp.JSONPath) else Value())
                return combine((body, extra), "UNKNOWN")
            if (body.union_json_hops is not None and clause in {"SELECT", "WHERE"}
                    and id(base_node) in self.union_occurrence_producers
                    and original_simple_json_path(self.sql, path_expression, tokens)):
                origins = tuple(Origin(o.source, o.column, o.tokens + body.union_json_hops + tokens)
                                for o in body.inputs)
                if record:
                    for origin in origins:
                        self.use(origin, role, clause, "EXTRACT", node)
                # The call has multiple valid origins rather than one exact carrier.
                return Value(origins, body.slots, generator_ports=body.generator_ports)
            if record:
                site = self.union_path_site(node, base_node, scope, role, clause)
                if site is not None:
                    self.observe_union_path_argument(node, base_node, scope, role, clause, tokens, site)
            # A UNION layout cannot prove that the path applies to the
            # physical inputs before the unknown set conversion.
            if body.exact is None:
                self.unknown("UNKNOWN_JSON_INPUT", node, clause, body.inputs)
                return combine((body,), "UNKNOWN")
            base = body.exact
            hops = ()
            if body.kind == "ELEMENT_STRING":
                hops = (("decode", "json_string"),)
            elif body.kind == "EXTRACT":
                hops = (("parse", "json"),)
            if candidate is not None:
                keys, predicates = candidate
                origins = [Origin(base.source, base.column, base.tokens + hops + (("key", key),))
                           for key in keys]
                if record:
                    for origin in origins:
                        self.use(origin, role, clause, "EXTRACT_CANDIDATE", node)
                guards = [read(predicate, "CONDITION") for predicate in predicates]
                return combine([Value(tuple(origins), body.slots,
                                      generator_ports=body.generator_ports), *guards],
                               "FINITE_PATH_CANDIDATES")
            origin = Origin(base.source, base.column, base.tokens + hops + tokens)
            if record:
                resolved = self.direct_json_relations.get(id(base_node))
                if (clause == "JOIN" and self.macro_context is None and resolved is not None
                        and resolved[0] is scope and not self.join_input_visible(node, scope, resolved[1])):
                    reason = "JOIN_INPUT_VISIBILITY_UNVERIFIED"
                    self.unknown(reason, base_node, clause)
                    # Keep the historical syntactic read, not a verified source identity.
                    self.use(origin, role, clause, "EXTRACT", node, binding_status=reason)
                else:
                    binding = self.named_json_read_binding(node, base_node, scope)
                    ordered = self.ordered_star_references.get(id(base_node))
                    extra = {"named_source_binding": binding} if binding else (
                        {"ordered_star_binding": ordered} if ordered else {})
                    if bound_concat is not None:
                        start, end = bound_concat.concat_span
                        extra["json_path_expression_position"] = {"start": start, "end": end}
                        extra["json_path_argument_positions"] = [
                            {"start": arg.span[0], "end": arg.span[1]} for arg in bound_concat.arguments
                        ]
                    if hive_root_position is not None:
                        extra["json_path_position"] = hive_root_position
                    self.use(origin, role, clause, "EXTRACT", node, **extra)
            return Value((origin,), body.slots, "EXTRACT", origin, body.generator_ports, body.source_binding_status)
        if isinstance(node, exp.If):
            branches = [read(node.this, "CONDITION")]
            branches.extend(read(node.args[k]) for k in ("true", "false") if node.args.get(k) is not None)
            return combine(branches)
        if isinstance(node, exp.Case):
            # Simple CASE also controls on the expression before WHEN.
            values = [read(node.this, "CONDITION")] if node.this is not None else []
            values += [read(branch) for branch in node.args.get("ifs", ())]
            if node.args.get("default") is not None:
                values.append(read(node.args["default"]))
            return combine(values)
        if isinstance(node, (exp.Query, exp.Subquery, exp.UDTF, exp.Star)):
            self.unknown("UNSUPPORTED_EXPRESSION", node, clause)
            return Value(kind="UNKNOWN")
        if (isinstance(node, exp.Count) and type(node.this) is exp.Star
                and not any(node.this.args.values()) and not node.expressions):
            # COUNT(*) consumes rows via its enclosing scope, not every value column.
            return Value()
        if isinstance(node, (exp.Explode, exp.ExplodeOuter, exp.Inline, exp.GenerateSeries)):
            child_values = [read(child, "STRUCTURE") for child in node.iter_expressions()]
            value = combine(child_values, "UNKNOWN")
            self.unknown("UNSUPPORTED_GENERATOR", node, clause, value.inputs)
            return value
        if (type(node) is exp.RegexpExtract
                and self.is_unqualified_builtin(node, "regexp_extract")
                and node.this is not None and node.expression is not None):
            subject = read(node.this)
            if record and subject.exact is not None:
                kind = "WHOLE_RAW" if subject.kind == "WHOLE_RAW" else "BOUND_READ"
                self.use(subject.exact, "REPRESENTATION", clause, kind, node,
                         scope=self.current_scope_id, argument_slot=1)
            return combine([subject, *(read(child) for child in node.iter_expressions()
                                        if child is not node.this)])
        if self.allow_text_map_evidence and type(node) is exp.Bracket:
            map_key = literal_text_map_key(node)
            if map_key is not None and self.is_unqualified_builtin(node.this, "str_to_map"):
                call = node.this
                subject = read(call.this)
                if (record and subject.kind == "WHOLE_RAW" and subject.exact is not None
                        and not subject.exact.tokens):
                    self.use(subject.exact, "REPRESENTATION", clause, "WHOLE_RAW", call,
                             scope=self.current_scope_id, argument_slot=1, map_key=map_key,
                             map_key_position=self.map_key_position(node.expressions[0]),
                             function_binding="UNVERIFIED")
                # Keep the old unresolved semantics and the original operand
                # use (including CONDITION in WHERE). All other args are literals.
                self.unknown("UNSUPPORTED_EXPRESSION", node, clause, subject.inputs)
                return combine((subject,), "UNKNOWN")
        children = list(node.iter_expressions())
        child_values = [read(child) for child in children]
        merged = combine(child_values)
        if (record and type(node) is exp.Anonymous and self.macro_context is None
                and len(children) == len(node.expressions)
                and all(a is b for a, b in zip(children, node.expressions))):
            self.observe_opaque_arguments(node, children, child_values, scope, clause, role)
        if isinstance(node, (exp.Anonymous, exp.FromJson, exp.Window, exp.Bracket, exp.Dot)):
            code = "UNKNOWN_FUNCTION" if isinstance(node, exp.Anonymous) else "UNSUPPORTED_EXPRESSION"
            self.unknown(code, node, clause, merged.inputs)
            return combine(child_values, "UNKNOWN")
        return merged

    def explode(self, scope, outputs, scope_ids):
        node = scope.expression
        gen = node.this
        names = node.alias_column_names
        fixed = self.fixed_map_explode(scope, outputs, scope_ids)
        if fixed is not None:
            return fixed
        if (len(names) == 2 and len({n.lower() for n in names}) == 2
                and gen.this is not None and not gen.expressions):
            base = self.expression(gen.this, scope, outputs, "STRUCTURE", "LATERAL")
            generator_id = f"{scope_ids[scope]}:explode"
            ports = [{"id": f"{generator_id}:{slot}", "relation_alias": node.alias,
                      "column": name, "slot": slot} for slot, name in enumerate(names, 1)]
            self.generators.append({"id": generator_id, "scope": scope_ids[scope],
                "consumer_scope": scope_ids.get(scope.parent), "function": "explode",
                "input_semantics": "UNKNOWN", "row_effect": "EXPANSION",
                "mode": "OUTER" if node.args.get("outer") else "INNER",
                "structure_inputs": [o.as_dict() for o in base.inputs],
                "outputs": ports, **self.evidence(gen)})
            self.unknown("UNKNOWN_EXPLODE_INPUT_SEMANTICS", gen.this, "LATERAL", base.inputs)
            return {name.lower(): Value(base.inputs, base.slots, "UNKNOWN",
                    generator_ports=base.generator_ports | {port["id"]})
                    for name, port in zip(names, ports)}
        if not node.alias or len(names) != 1 or gen.this is None or gen.expressions:
            self.unknown("UNSUPPORTED_GENERATOR", node, "LATERAL")
            if gen.this is not None:
                self.expression(gen.this, scope, outputs, "STRUCTURE", "LATERAL")
            return {}
        arg = gen.this
        while isinstance(arg, exp.Paren):
            arg = arg.this
        schema = arg.expression if isinstance(arg, exp.FromJson) else None
        narrow_builtin = (
            self.dialect == "spark" and isinstance(schema, exp.Literal) and schema.is_string
            and re.fullmatch(r"array\s*<\s*string\s*>", schema.this.strip(), re.IGNORECASE)
            and arg.args.get("options") is None
        )
        base = self.expression(arg.this if narrow_builtin else arg,
                               scope, outputs, "STRUCTURE", "LATERAL")
        self.active.update(base.slots)
        generator_id = f"{scope_ids[scope]}:explode"
        port_id = f"{generator_id}:1"
        port = {"id": port_id, "relation_alias": node.alias, "column": names[0], "slot": 1}
        known = narrow_builtin and base.exact is not None
        self.generators.append({
            "id": generator_id, "scope": scope_ids[scope], "consumer_scope": scope_ids.get(scope.parent),
            "function": "explode", "mode": "OUTER" if node.args.get("outer") else "INNER",
            "row_effect": "EXPANSION", "input_semantics": "BUILTIN_ARRAY_STRING" if known else "UNKNOWN",
            "structure_inputs": [o.as_dict() for o in base.inputs], "outputs": [port],
            **self.evidence(gen),
        })
        if known:
            origin = base.exact
            element = Origin(origin.source, origin.column, origin.tokens + (
                ("decode", "array<string>"), ("any_element", None),
            ))
            value = Value((element,), base.slots, "ELEMENT_STRING", element, source_binding_status=base.source_binding_status)
        else:
            self.unknown("UNKNOWN_EXPLODE_INPUT_SEMANTICS", arg, "LATERAL", base.inputs)
            value = Value(base.inputs, base.slots, "UNKNOWN")
        return {names[0].lower(): Value(value.inputs, value.slots, value.kind, value.exact,
                                        base.generator_ports | {port_id}, value.source_binding_status)}

    def fixed_map_explode(self, scope, outputs, scope_ids):
        node, gen = scope.expression, scope.expression.this
        names = node.alias_column_names
        arg = gen.this
        if (not self.allow_fixed_map_evidence or len(names) != 2
                or len(set(n.lower() for n in names)) != 2 or gen.expressions
                or not self.is_unqualified_builtin(gen, "explode")
                or type(arg) is not exp.VarMap or not self.is_unqualified_builtin(arg, "map")):
            return None
        keys, values = arg.args.get("keys"), arg.args.get("values")
        if (type(keys) is not exp.Array or type(values) is not exp.Array
                or not keys.expressions or len(keys.expressions) != len(values.expressions)
                or any(type(k) is not exp.Literal or not k.is_string for k in keys.expressions)
                or len({k.this for k in keys.expressions}) != len(keys.expressions)):
            return None
        inputs = []
        entries = []
        for slot, (key, value) in enumerate(zip(keys.expressions, values.expressions), 1):
            observed = self.expression(value, scope, outputs, "VALUE", "LATERAL")
            inputs.append(observed)
            entries.append({"slot": slot, "constructed_key": key.this,
                            "key_position": self.evidence(key)["position"],
                            "inputs": [o.as_dict() for o in observed.inputs],
                            "value_kind": observed.kind, **self.evidence(value)})
        merged = combine(inputs)
        generator_id = f"{scope_ids[scope]}:explode"
        ports = [{"id": f"{generator_id}:{i}", "relation_alias": node.alias,
                  "column": name, "slot": i} for i, name in enumerate(names, 1)]
        self.generators.append({"id": generator_id, "scope": scope_ids[scope],
            "consumer_scope": scope_ids.get(scope.parent), "function": "explode",
            "mode": "OUTER" if node.args.get("outer") else "INNER", "row_effect": "EXPANSION",
            "input_semantics": "FIXED_MAP_CONSTRUCTION", "function_binding": "UNVERIFIED",
            "entries": entries, "structure_inputs": [o.as_dict() for o in merged.inputs],
            "outputs": ports, **self.evidence(gen)})
        # Construction keys are not source JSON keys. Values have finite visible
        # dependencies, but neither output is an exact/passthrough JSON carrier.
        self.unknown("GENERATOR_FUNCTION_BINDING_UNVERIFIED", gen, "LATERAL", merged.inputs)
        return {names[0].lower(): Value(kind="DERIVED", generator_ports=frozenset({ports[0]["id"]})),
                names[1].lower(): Value(merged.inputs, merged.slots, "DERIVED",
                                       generator_ports=merged.generator_ports | {ports[1]["id"]})}

    def lateral(self, scope, outputs, scope_ids):
        node = scope.expression
        gen = node.this
        if isinstance(node, exp.Lateral) and type(gen) is exp.Explode:
            return self.explode(scope, outputs, scope_ids)
        if (not isinstance(node, exp.Lateral) or not isinstance(gen, exp.Anonymous)
                or gen.name.lower() != "json_tuple"):
            self.unknown("UNSUPPORTED_GENERATOR", node, "LATERAL")
            if gen is not None:
                self.expression(gen, scope, outputs, "STRUCTURE", "LATERAL")
            return {}
        args = gen.expressions
        names = node.alias_column_names
        if args:
            base_node = args[0]
            while isinstance(base_node, exp.Paren):
                base_node = base_node.this
            base = self.expression(args[0], scope, outputs, "STRUCTURE", "LATERAL",
                                   record=not isinstance(base_node, exp.Column))
        else:
            base = Value()
        exact = base.exact
        if (self.tuple_overridden or not node.alias or len(args) < 2 or len(args) != len(names) + 1
                or len(set(n.lower() for n in names)) != len(names)
                or not all(isinstance(k, exp.Literal) and k.is_string for k in args[1:])):
            key_values = [self.expression(key, scope, outputs, "STRUCTURE", "LATERAL") for key in args[1:]]
            self.unknown("UNSUPPORTED_TUPLE_BINDING", gen, "LATERAL", combine([base, *key_values]).inputs)
            return {}
        result = {}
        generator_id = f"{scope_ids[scope]}:json_tuple"
        ports = []
        self.generators.append({"id": generator_id, "scope": scope_ids[scope],
            "consumer_scope": scope_ids.get(scope.parent), "function": "json_tuple",
            "mode": "OUTER" if node.args.get("outer") else "INNER", "row_effect": "UNVERIFIED",
            "input_semantics": "EXACT_CARRIER" if exact else "UNKNOWN", "function_binding": "UNVERIFIED",
            "structure_inputs": [origin.as_dict() for origin in base.inputs], "outputs": ports, **self.evidence(gen)})
        if exact is None:
            self.unknown("UNSUPPORTED_TUPLE_BINDING", gen, "LATERAL", base.inputs)
        hops = (("decode", "json_string"),) if base.kind == "ELEMENT_STRING" else (
            (("parse", "json"),) if base.kind == "EXTRACT" else ()
        )
        for slot, (key, alias) in enumerate(zip(args[1:], names), 1):
            port_id = f"{generator_id}:{slot}"
            ports.append({"id": port_id, "slot": slot, "relation_alias": node.alias, "column": alias,
                          "key": key.this, "key_position": self.evidence(key)["position"]})
            dependencies = base.generator_ports | {port_id}
            if exact is None:
                result[alias.lower()] = Value(base.inputs, base.slots, "UNKNOWN", generator_ports=dependencies)
                continue
            origin = Origin(exact.source, exact.column, exact.tokens + hops + (("key", key.this),))
            request_id = len(self.uses)
            self.use(origin, "VALUE", "LATERAL", "TUPLE_REQUEST", gen, slot=slot, alias=alias,
                     key_position=self.evidence(key)["position"])
            result[alias.lower()] = Value((origin,), base.slots | {request_id}, "EXTRACT", origin,
                                          dependencies, base.source_binding_status)
        return result

    def row_number_projection(self, item, scope, outputs, port):
        window = item.this if isinstance(item, exp.Alias) else None
        if (not isinstance(window, exp.Window) or type(window.this) is not exp.RowNumber
                or not self.is_unqualified_builtin(window.this, "row_number")
                or window.args.get("alias") or window.args.get("spec")
                or window.args.get("over") != "OVER"):
            return None
        partition = window.args.get("partition_by") or []
        order = window.args.get("order")
        if not partition or not isinstance(order, exp.Order) or not order.expressions:
            return None
        if any(not isinstance(sort, exp.Ordered) for sort in order.expressions):
            return None
        for key in (*partition, *(sort.this for sort in order.expressions)):
            if not (isinstance(key, exp.Column) and not key.is_star
                    or (type(key) in {exp.JSONExtract, exp.JSONExtractScalar}
                        and isinstance(key.this, exp.Column) and path_tokens(key.expression) is not None
                        and self.is_unqualified_builtin(key, "get_json_object"))):
                return None
        dependencies = []
        window_keys = []
        before = len(self.unknowns)
        for clause, expressions in (("WINDOW_PARTITION", partition), ("WINDOW_ORDER", order.expressions)):
            for key in expressions:
                operand = key.this if isinstance(key, exp.Ordered) else key
                value = self.expression(operand, scope, outputs, "RELATIONAL", clause)
                dependencies.append(value)
                window_keys.append({
                    "clause": clause, "inputs": [origin.as_dict() for origin in value.inputs],
                    "descending": bool(key.args.get("desc")) if isinstance(key, exp.Ordered) else None,
                    "binding_unknown": value.kind == "UNKNOWN",
                    "generator_ports": sorted(value.generator_ports), **self.evidence(operand),
                })
        unresolved = len(self.unknowns) != before or any(v.kind == "UNKNOWN" for v in dependencies)
        self.windows.append({
            "kind": "ROW_NUMBER", "port": port, "keys": window_keys,
            "binding_unknown": unresolved, "tie_break_verified": False, **self.evidence(window.this),
        })
        return combine(dependencies, "UNKNOWN" if unresolved else "DERIVED")

    def rank_filter(self, where, scope, outputs, scope_id):
        predicate = where.this
        if type(predicate) is not exp.EQ:
            return
        column, one = predicate.this, predicate.expression
        if isinstance(one, exp.Column):
            column, one = one, column
        if (not isinstance(column, exp.Column) or column.is_star or column.db or column.catalog
                or not isinstance(one, exp.Literal) or one.is_string or one.this != "1"):
            return
        candidates = self.column_candidates(column, scope, outputs)
        if len(candidates) != 1:
            return
        producer = self.relations(scope)[candidates[0]]
        if not isinstance(producer, Scope) or producer in self.open_scopes:
            return
        name = self._producer_name(scope, candidates[0], producer, column.name.lower())
        port = self.rank_slots.get(producer, {}).get(name)
        if port is not None:
            self.row_selections.append({
                "kind": "ROW_NUMBER_EQ_ONE", "role": "RELATIONAL", "clause": "WHERE",
                "scope": scope_id, "producer": port, **self.evidence(column),
                "predicate": predicate.sql(dialect=self.dialect),
            })

    def select_declared_ordered_star(self, scope, outputs, scope_id, root):
        """Register real projection slots under an explicit same-version order."""
        q, parent = scope.expression, scope.parent
        if (not self.collect_join_sites or scope.outer_columns
                or not 2 <= len(q.selects) <= 64
                or not only_projection_args(q, {"expressions", "from_"})
                or len(scope.selected_sources) != 1):
            return None
        if root:
            if not scope.is_root or len(self.scope_ids) != 1:
                return None
        else:
            if (len(self.scope_ids) != 2 or not scope.is_derived_table or parent not in self.scope_ids
                    or not parent.is_root or len(parent.selected_sources) != 1
                    or not only_projection_args(parent.expression, {"expressions", "from_"})
                    or any(i.is_star for i in parent.expression.selects)):
                return None
            outer_from = parent.expression.args.get("from_")
            ref = outer_from.this if type(outer_from) is exp.From else None
            selected_q, derived = next(iter(parent.selected_sources.values()))
            if (type(ref) is not exp.Subquery or ref.this is not q or ref.alias_column_names or not ref.alias
                    or not only_projection_args(ref, {"this", "alias"}) or selected_q is not q or derived is not scope):
                return None
        base_from = q.args.get("from_")
        table = base_from.this if type(base_from) is exp.From else None
        alias, (decl, resolved) = next(iter(scope.selected_sources.items()))
        if (type(table) is not exp.Table or table is not decl or table is not resolved
                or table.alias_column_names or not only_projection_args(table, {"this", "db", "catalog", "alias"})
                or not table.parts or not all(self.identifier_anchor(p, p.name) for p in table.parts)):
            return None
        source = ".".join(p.name for p in table.parts)
        receipt = self.ordered_star_receipts.get(source)
        declaration = self.declarations.get(source)
        if (not declaration or type(receipt) is not dict
                or set(receipt) != {"profile", "version", "column_count", "members"}
                or receipt["profile"] != "SPARK_VISIBLE_INPUT_ORDER"
                or receipt["version"] != declaration[1]["version"]):
            return None
        items = receipt["members"]
        count = receipt["column_count"]
        if type(items) is not list or type(count) is not int or not 1 <= count == len(items) <= 64:
            return None
        names = []
        for i, entry in enumerate(items, 1):
            if (type(entry) is not dict or set(entry) != {"name", "source_ordinal"}
                    or type(entry["source_ordinal"]) is not int or entry["source_ordinal"] != i
                    or not isinstance(entry["name"], str) or not re.fullmatch(r"[A-Za-z_]\w*", entry["name"], re.ASCII)):
                return None
            names.append(entry["name"])
        labels = {n.lower() for n in names}
        if len(labels) != len(names) or labels != declaration[0]:
            return None
        exact = set(names)
        plan = []
        saw_star = False
        for item in q.selects:
            if item.is_star:
                star = item if type(item) is exp.Star else item.this
                if (saw_star or type(star) is not exp.Star or not only_projection_args(star, set())
                        or (item is not star and (type(item) is not exp.Column or item.table != alias
                            or not only_projection_args(item, {"this", "table"})
                            or not self.identifier_anchor(item.args.get("table"), alias)))):
                    return None
                p = self.evidence(star)["position"]
                if not p or self.sql[p["start"]:p["end"]] != "*":
                    return None
                saw_star = True
                plan.extend((n, star, True) for n in names)
            else:
                raw = item.this if type(item) is exp.Alias else item
                label = item.alias_or_name
                column = raw
                if root and type(item) is exp.Alias and type(raw) in (exp.JSONExtract, exp.JSONExtractScalar):
                    if (not self.is_unqualified_builtin(raw, "get_json_object")
                            or not only_projection_args(raw, {"this", "expression"})
                            or path_tokens(raw.expression) is None
                            or not raw.expression.meta.get("json_path_position")):
                        return None
                    column = raw.this
                token = item.args.get("alias") if type(item) is exp.Alias else column.this
                if (type(column) is not exp.Column or not only_projection_args(column, {"this", "table"})
                        or (column.table != alias and not (root and not column.table))
                        or column.name not in exact or label.lower() in labels
                        or self.column_candidates(column, scope, outputs) != [alias]
                        or not self.identifier_anchor(column.this, column.name)
                        or (column.table and not self.identifier_anchor(column.args.get("table"), alias))
                        or not self.identifier_anchor(token, label)):
                    return None
                labels.add(label.lower())
                plan.append((label, item, False))
        if not saw_star:
            return None
        self.declared_columns(table)
        slots = {}
        ports = {} if root else self.ordered_derived_ports.setdefault(scope, {})
        for slot, (name, item, generated) in enumerate(plan, 1):
            if generated:
                origin = Origin(source, name)
                value = Value((origin,), kind="WHOLE_RAW", exact=origin)
            else:
                value = self.expression(item, scope, outputs, "VALUE", "SELECT")
            slots[name.lower()] = value
            ports[name.lower()] = {"statement": self.statement, "scope": scope_id, "slot": slot}
            self.mapping(scope_id, root, None, slot, name, item, value, projection_site=True)
            if root:
                self.active.update(value.slots)
            if generated:
                self.mappings[-1]["declared_star_member"] = {
                    "source": source, "version": receipt["version"], "catalog_verified": False}
        return slots

    def _renamed_star(self, scope, outputs, scope_id):
        """Only forward a plain single-source star with a witnessed positional layout."""
        query = scope.expression
        names = scope.outer_columns
        if (not names or len({n.lower() for n in names}) != len(names)
                or len(query.selects) != 1 or not query.selects[0].is_star
                or not only_projection_args(query, {"expressions", "from_"})
                or len(scope.selected_sources) != 1):
            return None
        item = query.selects[0]
        alias, (ref, source) = next(iter(scope.selected_sources.items()))
        star = item.this if isinstance(item, exp.Column) else item
        if (not isinstance(star, exp.Star) or any(star.args.values())
                or not isinstance(ref, exp.Table) or not only_projection_args(ref, {"this", "alias", "db", "catalog"})
                or (isinstance(item, exp.Column) and (item.table.lower() != alias.lower() or item.db or item.catalog))
                or (ref.alias_column_names and len(ref.alias_column_names) != len(names))):
            return None
        if isinstance(source, exp.Table):
            values = [Value((origin,), kind="WHOLE_RAW", exact=origin) for origin in self._declared_order(source)]
        elif isinstance(source.expression, exp.Select) and source not in self.open_scopes:
            items = source.expression.selects
            original = source.outer_columns or [p.alias_or_name for p in items]
            if (len(original) != len(items) or len(outputs.get(source, {})) != len(original)
                    or any(p.is_star or isinstance(p, exp.Aliases) for p in items)):
                return None
            values = [outputs[source].get(n.lower()) for n in original]
        else:
            return None
        if len(names) != len(values) or any(v is None for v in values):
            return None
        for slot, (name, value) in enumerate(zip(names, values), 1):
            self.mapping(scope_id, False, None, slot, name, star, value, projection_site=True)
        return {name.lower(): value for name, value in zip(names, values)}

    def select(self, scope, outputs, scope_id, root, target, *, anonymous_root_label=None):
        node = scope.expression
        if not root and scope.outer_columns:
            renamed = self._renamed_star(scope, outputs, scope_id)
            if renamed is not None:
                return renamed
        if (target is None and (not root or self.allow_root_ordered_star)
                and any(self.ordered_star_receipts.values()) and any(i.is_star for i in node.selects)):
            ordered = self.select_declared_ordered_star(scope, outputs, scope_id, root)
            if ordered is not None:
                return ordered
        slots = {}
        projections = {}
        ranks = {}
        aliases = scope.outer_columns
        if aliases and len(aliases) != len(node.selects):
            self.unknown("UNSUPPORTED_OUTPUT_BINDING", node)
            self.open_scopes.add(scope)
            return {}
        visible_names = aliases or [item.alias_or_name for item in node.selects]
        duplicate_names = set()
        seen_names = set()
        for visible in visible_names:
            folded_name = visible.lower()
            if folded_name in seen_names:
                duplicate_names.add(folded_name)
            seen_names.add(folded_name)
        # Check name collisions without expanding a star into logical slots.
        star_names = set()
        star_unverified = False
        for item in node.selects:
            if not item.is_star:
                continue
            sources = self.relations(scope)
            if isinstance(item, exp.Column) and not item.db and not item.catalog:
                candidates = [s for alias, s in sources.items() if alias.lower() == item.table.lower()]
                star = item.this
            else:
                candidates = list(sources.values()) if isinstance(item, exp.Star) else []
                star = item
            columns = None
            if (len(candidates) == 1 and isinstance(candidates[0], exp.Table)
                    and isinstance(candidates[0].this, exp.Identifier) and isinstance(star, exp.Star)
                    and not any(star.args.values())):
                columns = self.declared_columns(candidates[0])
            if columns is None:
                star_unverified = True
            else:
                star_names.update(columns)
        blocked = (seen_names if star_unverified else star_names) & (seen_names - {'*'})
        self.unresolved_star_outputs[scope] = blocked
        relay_candidate = (scope.is_cte and not aliases
                           and only_projection_args(node, {"expressions", "from_"})
                           and len(scope.selected_sources) == 1
                           and not any(item.is_star for item in node.selects))
        for index, item in enumerate(node.selects):
            port = {"statement": self.statement, "scope": scope_id, "slot": index + 1}
            rank = self.row_number_projection(item, scope, outputs, port)
            value = rank if rank is not None else self.expression(item, scope, outputs, "VALUE", "SELECT")
            name = aliases[index] if aliases else item.alias_or_name or anonymous_root_label
            if not name or item.is_star:
                if root:
                    self.has_unverified_root_projection = True
                if item.is_star:
                    self.open_scopes.add(scope)
                continue
            folded = name.lower()
            if folded in slots or folded in blocked:
                if folded in slots or folded in star_names:
                    self.unknown("AMBIGUOUS_OUTPUT", item, "SELECT")
                slots[folded] = Value(kind="UNKNOWN")
                projections[folded] = None
                ranks.pop(folded, None)
            else:
                slots[folded] = value
                projections[folded] = (item, value)
                if rank is not None:
                    ranks[folded] = port
            port_reads = []
            if root or (scope.is_cte and (
                value.kind == "WHOLE_RAW" or (self.coalesce_branch_evidence and value.kind == "EXTRACT")
            )):
                port_read = self.cte_port_read(item, scope, outputs, value)
                if port_read is not None:
                    port_reads.append(port_read)
            # A source-text label identifies an ordinal, not a proven CTE edge.
            # Keep that mapping and its uses even when the nested read is unresolved.
            if anonymous_root_label and any(isinstance(src, Scope) for src in self.relations(scope).values()) and not port_reads:
                self.has_unverified_root_projection = True
            port_model = None
            argument_count = None
            coalesce_args = self.coalesce_args(item) if root else None
            if coalesce_args is not None:
                count = len(coalesce_args)
                port_model = "COALESCE_2" if count == 2 else "COALESCE_N"
                argument_count = count if count > 2 else None
                port_reads = self.coalesce_port_reads(coalesce_args, scope, outputs) if count <= 8 else []
            terminal_binding = (self.terminal_column_binding(item, scope, outputs, value)
                                if folded not in duplicate_names and folded not in blocked else None)
            self.mapping(scope_id, root, target, index + 1, name, item, value,
                         port_reads, terminal_binding, port_model, argument_count, projection_site=True)
            if relay_candidate and folded not in duplicate_names and folded not in blocked:
                self.remember_union_relay(scope, item, port)
            if root:
                self.active.update(value.slots)
        for key, clause, role in (
            ("where", "WHERE", "CONDITION"), ("group", "GROUP_BY", "RELATIONAL"),
            ("having", "HAVING", "RELATIONAL"), ("order", "ORDER_BY", "RELATIONAL"),
            ("qualify", "QUALIFY", "RELATIONAL"),
        ):
            expr = node.args.get(key)
            if expr is None:
                continue
            if (key == "group" and only_projection_args(expr, {"expressions"})
                    and not any(isinstance(term, exp.Literal) for term in expr.expressions)):
                for term in expr.expressions:
                    collisions = [col for col in term.find_all(exp.Column) if not col.table and col.name.lower() in slots
                                  and col.find_ancestor(exp.Select) is node
                                  and not self.same_group_input(col, projections[col.name.lower()], scope, outputs)]
                    if collisions:
                        for column in collisions:
                            self.unknown("POSSIBLE_OUTPUT_ALIAS", column, clause)
                        # A declared derived input slot may still be observed
                        # conservatively even when output-alias precedence is
                        # unverified. Do not resolve this through a physical
                        # table of unknown schema or remove the alias gap.
                        if type(term) is exp.Column:
                            candidates = self.column_candidates(term, scope, outputs)
                            sources = self.relations(scope)
                            if (len(candidates) == 1 and isinstance(sources[candidates[0]], Scope)
                                    and term.name.lower() in outputs.get(sources[candidates[0]], {})):
                                start = len(self.uses)
                                self.active.update(self.expression(term, scope, outputs, role, clause).slots)
                                for use in self.uses[start:]:
                                    use["binding_status"] = "INPUT_OR_OUTPUT_ALIAS_UNVERIFIED"
                        else:
                            self.group_alias_gaps = {id(column) for column in collisions}
                            try:
                                self.active.update(self.expression(term, scope, outputs, role, clause).slots)
                            finally:
                                self.group_alias_gaps.clear()
                    else:
                        self.active.update(self.expression(term, scope, outputs, role, clause).slots)
                continue
            if (key in {"group", "order", "having", "qualify"}
                    and any(not c.table and c.name.lower() in slots
                            and (key != "group" or not self.same_group_input(
                                c, projections[c.name.lower()], scope, outputs))
                            for c in expr.find_all(exp.Column))):
                self.unknown("POSSIBLE_OUTPUT_ALIAS", expr, clause)
                continue
            if key in {"group", "order"} and any(
                isinstance(x.this if isinstance(x, exp.Ordered) else x, exp.Literal)
                for x in expr.expressions
            ):
                self.unknown("POSITIONAL_CLAUSE", expr, clause)
                continue
            self.active.update(self.expression(expr, scope, outputs, role, clause).slots)
            if key == "where":
                self.rank_filter(expr, scope, outputs, scope_id)
        for ordinal, join in enumerate(node.args.get("joins") or [], 1):
            if join.args.get("using") or join.args.get("method") == "NATURAL":
                self.unknown("UNSUPPORTED_JOIN_BINDING", join, "JOIN")
            if join.args.get("on") is not None:
                first_use = len(self.uses)
                self.active.update(self.expression(join.args["on"], scope, outputs,
                                                   "RELATIONAL", "JOIN").slots)
                if self.collect_join_sites:
                    self.bind_join_sites(scope, outputs, join, ordinal, self.uses[first_use:])
        if node.args.get("distinct") is not None:
            self.active.update(combine(slots.values()).slots)
        for key in ("connect", "match", "distribute", "sort", "cluster"):
            if node.args.get(key) is not None:
                self.unknown("UNSUPPORTED_RELATIONAL_CLAUSE", node.args[key], key.upper())
        self.rank_slots[scope] = ranks
        return slots

    def bind_join_sites(self, scope, outputs, join, ordinal, uses):
        """Attach consumers to two actual resolver uses; no value edges or row guarantees."""
        predicate = join.args.get("on")
        side, kind = join.side, join.kind
        if (self.unknowns or len(uses) != 2 or type(predicate) is not exp.EQ
                or (side, kind) not in {("", ""), ("", "INNER"), ("LEFT", ""), ("LEFT", "OUTER")}
                or not only_projection_args(join, {"this", "side", "kind", "on"})
                or not only_projection_args(predicate, {"this", "expression"})):
            return
        query = scope.expression
        from_clause = query.args.get("from_")
        if from_clause is None:
            return
        # All previous operands are on the accumulated left side. Never bind to
        # a later JOIN, or resolve a self-join by its base table name alone.
        visible = [from_clause.this, *(j.this for j in query.args["joins"][:ordinal])]
        if any(type(n) not in (exp.Table, exp.Subquery) or not n.alias or n.alias_column_names for n in visible):
            return
        instances = {n.alias.lower(): n for n in visible}
        if len(instances) != len(visible):
            return
        bound = []
        for col in (predicate.this, predicate.expression):
            if type(col) is not exp.Column or not col.table or col.db or col.catalog or col.is_star:
                return
            relation = instances.get(col.table.lower())
            aliases = self.column_candidates(col, scope, outputs)
            if relation is None or len(aliases) != 1:
                return
            source = self.relations(scope)[aliases[0]]
            column_pos = self.identifier_anchor(col.this, col.name)
            qualifier = self.identifier_anchor(col.args["table"], col.table)
            alias_pos = self.identifier_anchor(relation.args["alias"].this, relation.alias)
            if not (column_pos and qualifier and alias_pos):
                return
            matches = [u for u in uses if u["position"] == column_pos and u["statement"] == self.statement
                       and (u["role"], u["clause"], u["kind"]) == ("RELATIONAL", "JOIN", "WHOLE_RAW")
                       and u["path_tokens"] == []]
            if len(matches) != 1:
                return
            use, = matches
            if type(source) is exp.Table:
                if (source is not relation or use["source"] != ".".join(part.name for part in source.parts)
                        or use["column"] != col.name):
                    return
                binding = {"kind": "SQL_NAMED_RELATION_COLUMN"}
            elif (isinstance(source, Scope) and type(relation) is exp.Subquery
                  and relation.this is source.expression and type(source.expression) is exp.Select):
                slots = [(i, item) for i, item in enumerate(source.expression.selects, 1)
                         if item.alias_or_name.lower() == col.name.lower()]
                if len(slots) != 1 or any(item.is_star for item in source.expression.selects):
                    return
                slot, item = slots[0]
                if type(item.this if isinstance(item, exp.Alias) else item) is not exp.Column:
                    return
                terminal = outputs.get(source, {}).get(col.name.lower())
                if (terminal is None or terminal.kind != "WHOLE_RAW" or terminal.exact is None
                        or (terminal.exact.source, terminal.exact.column) != (use["source"], use["column"])):
                    return
                binding = {"kind": "DERIVED_COLUMN", "producer": {"statement": self.statement,
                           "scope": self.scope_ids[source], "slot": slot}}
            else:
                return
            bound.append((use, qualifier, {"alias": relation.alias, "alias_position": alias_pos,
                         "column": col.name, "binding": binding,
                         "join_side": "RIGHT" if relation is join.this else "LEFT"}))
        if {info["join_side"] for _, _, info in bound} != {"LEFT", "RIGHT"}:
            return
        consumer = {"kind": "JOIN", "statement": self.statement, "scope": self.scope_ids[scope],
                    "ordinal": ordinal, "join_type": side or "INNER",
                    "predicate_span": {"start": bound[0][1]["start"], "end": bound[1][0]["position"]["end"]},
                    "rowset_effect": "POSSIBLE", "rowset_verified": False, "pruning_authorized": False}
        for use, qualifier, info in bound:
            use.update(scope=self.scope_ids[scope], consumer=dict(consumer), relation_instance=info,
                       qualifier_position=qualifier)

    def cte_port_read(self, item, scope, outputs, value):
        # This evidence is adjacent to the real binding. Never reconstruct it
        # from equal origins in mappings.inputs (distinct slots can share one).
        if value.exact is None or value.kind not in {"WHOLE_RAW", "EXTRACT"}:
            return None
        node = item.this if isinstance(item, exp.Alias) else item
        while isinstance(node, exp.Paren):
            node = node.this
        tokens = ()
        kind = "PASSTHROUGH"
        json_path_position = None
        if type(node) in {exp.JSONExtractScalar, exp.JSONExtract}:
            if not self.is_unqualified_builtin(node, "get_json_object"):
                return None
            tokens = path_tokens(node.expression)
            if tokens is None:
                return None
            kind = "EXTRACT"
            json_path_position = node.expression.meta.get("json_path_position")
            node = node.this
            while isinstance(node, exp.Paren):
                node = node.this
        read = self.bound_cte_read(node, scope, outputs, kind, tokens)
        if read is not None and json_path_position is not None:
            read["json_path_position"] = dict(json_path_position)
        return read

    def coalesce_args(self, item):
        node = item.this if isinstance(item, exp.Alias) else item
        while isinstance(node, exp.Paren):
            node = node.this
        if (type(node) is not exp.Coalesce or not self.is_unqualified_builtin(node, "coalesce")
                or not only_projection_args(node, {"this", "expressions"})):
            return None
        args = (node.this, *node.expressions)
        if (len(args) < 2 or (len(args) > 2 and not self.allow_multi_coalesce)
                or any(not isinstance(arg, exp.Column) or arg.is_star for arg in args)):
            return None
        return args

    def coalesce_port_reads(self, args, scope, outputs):
        reads = []
        for slot, arg in enumerate(args, 1):
            read = self.bound_cte_read(arg, scope, outputs, "COALESCE_INPUT", ())
            if read is not None:
                reads.append({**read, "argument_slot": slot})
        return reads

    def bound_cte_read(self, node, scope, outputs, kind, tokens):
        if not isinstance(node, exp.Column) or node.is_star or node.db or node.catalog:
            return None
        candidates = self.column_candidates(node, scope, outputs)
        if len(candidates) != 1:
            return None
        producer = self.relations(scope)[candidates[0]]
        if (not isinstance(producer, Scope) or not producer.is_cte
                or producer in self.open_scopes or not isinstance(producer.expression, exp.Select)):
            return None
        producer_scope = self.scope_ids.get(producer)
        slots = self.cte_slots.get(producer, {})
        slot_info = slots.get(self._producer_name(scope, candidates[0], producer, node.name.lower()))
        position = self.evidence(node)["position"]
        if producer_scope is None or slot_info is None or position is None:
            return None
        slot, producer_kind = slot_info
        if kind != "COALESCE_INPUT" and producer_kind != "WHOLE_RAW":
            return None
        return {"producer": {"statement": self.statement, "scope": producer_scope, "slot": slot},
                "kind": kind, "position": position,
                "path_tokens": [{"kind": token_kind, "value": token_value}
                                for token_kind, token_value in tokens]}

    def mark_mixed_direct_extracts(self, scope, slots):
        """Locate each direct value read without treating a raw sibling as a read."""
        query = scope.expression
        table = query.args["from_"].this
        if (type(table) is not exp.Table or table.alias_column_names or self.unknowns or self.ignored_schemas
                or len(query.selects) != len(self.mappings) or len(slots) != len(self.mappings)
                or not any(row["kind"] == "WHOLE_RAW" for row in self.mappings)
                or any(row["kind"] not in {"WHOLE_RAW", "EXTRACT"} for row in self.mappings)):
            return
        ref, resolved = scope.selected_sources.get(table.alias_or_name, (None, None))
        if ref is not table or resolved is not table:
            return
        reads = {}
        for i, use in enumerate(self.uses):
            if use.get("position"):
                p = use["position"]
                reads.setdefault((use["statement"], p["start"], p["end"]), []).append((i, use))
        for item, row in zip(query.selects, self.mappings):
            if row["kind"] != "EXTRACT" or type(item) is not exp.Alias or not row["root"] or row["target"] is not None:
                continue
            call = item.this
            if type(call) not in (exp.JSONExtractScalar, exp.JSONExtract):
                continue
            col = call.this
            bound = self.direct_json_relations.get(id(col))
            if (type(col) is not exp.Column or col.db or col.catalog or not col.table
                    or bound is None or bound[0] is not scope or bound[1] is not table
                    or not self.is_unqualified_builtin(call, "get_json_object")):
                continue
            function = self.evidence(call)["position"]
            path = call.expression.meta.get("json_path_position")
            output = self.identifier_anchor(item.args["alias"], item.alias)
            tokens = path_tokens(call.expression)
            if not function or not path or not output or row["position"] != output or not tokens:
                continue
            matches = reads.get((self.statement, function["start"], function["end"]), ())
            if len(matches) != 1:
                continue
            i, use = matches[0]
            binding = use.get("named_source_binding") or {}
            column, qualifier = binding.get("column_position"), binding.get("qualifier_position")
            instance = binding.get("relation_instance")
            value = slots[row["output"].lower()]
            typed = [{"kind": k, "value": v} for k, v in tokens]
            if (not column or not qualifier or not instance or binding.get("kind") != "SQL_NAMED_RELATION_COLUMN"
                    or not function["end"] <= qualifier["start"] < column["start"] < path["start"] < output["start"]
                    or value.exact is None or value.exact.tokens != tokens or value.exact.column != col.name
                    or value.exact.source != ".".join(p.name for p in table.parts)
                    or use.get("binding_status") or use.get("path_derivation") or use.get("json_path_position") != path
                    or (use["kind"], use["role"], use["clause"], use["path_tokens"], use["source"], use["column"])
                        != ("EXTRACT", "VALUE", "SELECT", typed, value.exact.source, col.name)):
                continue
            row["observed_json_input_endpoint"] = {
                "version": "declared-json-input-endpoint:1", "semantics": "STATIC_ENDPOINT_ONLY",
                "schema_basis": "SQL_NAMED_RELATIONS", "input_binding": {"kind": "PHYSICAL_DIRECT"},
                "use_index": i, "source": use["source"], "column": use["column"], "path_tokens": typed,
                "function_position": function, "json_path_position": path, "column_position": column,
                "qualifier_position": qualifier, "terminal": {"column_position": column, "relation_instance": instance},
                "consumer": {**{k: row[k] for k in ("statement", "scope", "slot")}, "output_position": output},
                "value_equivalence_verified": False, "rowset_verified": False, "pruning_authorized": False,
            }

    def mark_direct_extracts(self, scope, slots, *, filter_site=None):
        """Publish slot witnesses together, only for a closed direct-base projection."""
        source = scope.expression.args["from_"].this
        if (type(source) is not exp.Table or source.alias_column_names
                or self.declarations or self.ignored_schemas or self.unknowns):
            return
        qualifier = source.alias_or_name
        if not qualifier or self.relations(scope).get(qualifier) is not source:
            return
        items = scope.expression.selects
        rows = self.mappings
        if len(items) != len(rows) or len(slots) != len(items):
            return
        witnesses = []
        for slot, (item, row) in enumerate(zip(items, rows), 1):
            if row["slot"] != slot or not row["root"]:
                return
            call = item.this if type(item) is exp.Alias else item
            if type(call) not in (exp.JSONExtractScalar, exp.JSONExtract):
                return
            col = call.this
            value = slots[row["output"].lower()]
            tokens = path_tokens(call.expression)
            if (not self.is_unqualified_builtin(call, "get_json_object") or type(col) is not exp.Column
                    or col.table.lower() != qualifier.lower() or col.db or col.catalog
                    or value.kind != "EXTRACT" or value.source_binding_status != "SQL_NAMED_RELATION_COLUMN"
                    or not tokens or any(kind != "key" for kind, _ in tokens) or value.exact is None
                    or (filter_site is None and len(tokens) != 1)
                    or value.exact.tokens != tokens or value.exact.column != col.name):
                return
            call_pos = self.evidence(call)["position"]
            col_pos = self.identifier_anchor(col.this, col.name)
            literal = call.expression.meta.get("json_path_position")  # verified literal in the original AST
            close = self.call_closer(call_pos["end"]) if call_pos else None
            if (not col_pos or not literal or not close or not
                    (0 <= call_pos["start"] < call_pos["end"] <= col_pos["start"] < col_pos["end"] <=
                     literal["start"] < literal["end"] <= close.start < len(self.sql))):
                return
            witnesses.append({"port": {k: row[k] for k in ("statement", "scope", "slot")},
                              "projection_count": len(items), "source": value.exact.source,
                              "column": col.name, "path_tokens": [{"kind": kind, "value": key} for kind, key in tokens],
                              "binding": value.source_binding_status, "position": call_pos, "column_position": col_pos})
            if not source.alias:
                reference = self.identifier_anchor(col.args.get("table"), qualifier)
                declaration = self.identifier_anchor(source.this, qualifier)
                if (not reference or not declaration or
                        value.exact.source != ".".join(part.name for part in source.parts)):
                    return
                witnesses[-1]["base_qualifier"] = {"name": qualifier, "reference_position": reference,
                                                   "table_name_position": declaration}
        for row, witness in zip(rows, witnesses):
            if filter_site is None:
                row["direct_extract_read"] = witness
            elif witness["column"].casefold() != filter_site["column"].casefold() and witness["source"] == filter_site["source"]:
                row["filtered_read_site"] = {"value": witness, "control": filter_site}

    def scalar_filter_site(self, query, scopes):
        """Describe a single bound column = literal; never infer control isolation from an empty use list."""
        if (self.dialect != "spark" or len(scopes) != 1 or len(query.selects) != 1
                or not query.args.get("where") or self.declarations or self.ignored_schemas
                or not self.projection_only(query, scopes, filter_clause=True)):
            return None
        predicate = query.args["where"].this
        if type(predicate) is not exp.EQ or not only_projection_args(predicate, {"this", "expression"}):
            return None
        col, literal = predicate.this, predicate.expression
        if (type(col) is not exp.Column or not col.table or col.db or col.catalog or col.is_star
                or type(literal) is not exp.Literal or not only_projection_args(literal, {"this", "is_string"})):
            return None
        scope = scopes[0]
        candidates = self.column_candidates(col, scope, {})
        if len(candidates) != 1:
            return None
        source = self.relations(scope)[candidates[0]]
        if type(source) is not exp.Table or not source.alias or source.alias_column_names:
            return None
        position = self.identifier_anchor(col.this, col.name)
        qualifier = self.identifier_anchor(col.args["table"], col.table)
        rhs = self.evidence(literal)["position"]
        alias = self.identifier_anchor(source.args["alias"].this, source.alias)
        if not all((position, qualifier, rhs, alias)) or not qualifier["end"] <= position["start"] < position["end"] <= rhs["start"]:
            return None
        return {"statement": self.statement, "scope": self.scope_ids[scope], "role": "CONDITION", "clause": "WHERE",
                "consumer": "ROW_FILTER", "operator": "EQ", "position": position,
                "predicate_span": {"start": qualifier["start"], "end": rhs["end"]}, "literal_position": rhs,
                "relation_alias": source.alias, "relation_alias_position": alias,
                "source": ".".join(part.name for part in source.parts), "column": col.name}


    def terminal_column_binding(self, item, scope, outputs, value):
        if (value.kind != "WHOLE_RAW" or value.exact is None
                or any(projection.is_star for projection in scope.expression.selects)):
            return None
        node = item.this if isinstance(item, exp.Alias) else item
        while isinstance(node, exp.Paren):
            node = node.this
        if not isinstance(node, exp.Column) or node.is_star or self.evidence(node)["position"] is None:
            return None
        candidates = self.column_candidates(node, scope, outputs)
        if len(candidates) != 1:
            return None
        producer = self.relations(scope)[candidates[0]]
        if (not isinstance(producer, exp.Table) or not isinstance(producer.this, exp.Identifier)
                or producer.alias_column_names):
            return None
        # A SQL relation token is an observed endpoint, not a catalog binding.
        return "SQL_NAMED_RELATION_COLUMN"

    def identifier_anchor(self, identifier, name):
        if isinstance(identifier, exp.Identifier) and identifier.name.lower() == name.lower():
            pos = self.evidence(identifier)['position']
            if pos and self.sql[pos['start']:pos['end']].lower() == name.lower():
                return pos

    def mapping_evidence(self, node, name, projection_site=False, anchor=None):
        evidence = self.evidence(node)
        # The consumer needs the constant occurrence, not the output label.
        if (projection_site and type(node) is exp.Alias and type(node.this) is exp.Null
                and type(node.parent) is exp.Select and type(node.parent.parent) is exp.Union
                and node.parent.parent.args.get("distinct") is False):
            pos = node.this.meta.get("null_token_position")
            evidence["position"] = pos if pos and self.sql[pos["start"]:pos["end"]].lower() == "null" else None
            return evidence
        # Alias nodes may have no span. Anchor an actual projection to its
        # outer call name only when the original source verifies that token.
        if (projection_site and evidence['position'] is None and isinstance(node, exp.Alias)
                and isinstance(node.this, exp.Anonymous)):
            position = self.evidence(node.this)['position']
            if position:
                token = self.sql[position['start']:position['end']]
                if re.fullmatch(r'[A-Za-z_][A-Za-z_0-9]*', token) and token.lower() == node.this.name.lower():
                    evidence['position'] = position
        if projection_site and isinstance(node, exp.Alias):
            anchor = node.args.get('alias')
        if evidence['position'] is None and anchor is not None:
            evidence['position'] = self.identifier_anchor(anchor, name)
        return evidence

    def mapping(self, scope_id, root, target, slot, name, node, value, port_reads=None,
                terminal_binding=None, port_model=None, argument_count=None, *, projection_site=False,
                anchor=None):
        evidence = self.mapping_evidence(node, name, projection_site, anchor)
        self.mappings.append({"scope": scope_id, "root": root, "target": target, "slot": slot,
                              "output": name, "kind": value.kind,
                              **({"port_reads": port_reads} if port_reads or port_model else {}),
                              **({"port_model": port_model} if port_model else {}),
                              **({"argument_count": argument_count} if argument_count is not None else {}),
                              **({"terminal_binding": terminal_binding} if terminal_binding else {}),
                              "generator_ports": sorted(value.generator_ports),
                              "inputs": [x.as_dict() for x in value.inputs], **evidence})

    def native_json_text_arm(self, arm, projection, value):
        call = projection.this if type(projection) is exp.Alias else projection
        if (type(call) not in (exp.JSONExtractScalar, exp.JSONExtract) or type(call.this) is not exp.Column
                or id(call.this) not in self.direct_json_relations
                or (not call.this.table and not self.unqualified_union_column(call.this, arm, projection))
                or value.kind != "EXTRACT" or value.exact is None
                or not self.is_unqualified_builtin(call, "get_json_object")):
            return False
        tokens = path_tokens(call.expression)
        return value.exact.tokens == tokens and original_simple_json_path(self.sql, call.expression, tokens)

    def physical_string_version(self, scope, column):
        """Use an exact typed declaration only on a direct physical table arm."""
        if (type(column.this) is not exp.Identifier or column.this.quoted
                or len(scope.selected_sources) != 1):
            return None
        relation, table = next(iter(scope.selected_sources.values()))
        if (type(table) is not exp.Table or relation is not table
                or not only_projection_args(table, {"this", "db", "catalog", "alias"})
                or len(table.parts) < 2
                or any(type(p) is not exp.Identifier or p.quoted or "." in p.name
                       or not self.identifier_anchor(p, p.name) for p in table.parts)):
            return None
        source = ".".join(p.name for p in table.parts)
        if column.name in self.string_columns.get(source, ()):
            return self.declarations[source][1]["version"]
        return None

    def positional_union_inputs(self, scope, outputs):
        node = scope.expression
        if (not isinstance(node, exp.Union) or node.args.get("distinct") is not False
                or scope.outer_columns
                or any(v for k, v in node.args.items() if k not in {"this", "expression", "distinct"})):
            return None
        def leaves(current):
            expression = current.expression
            if isinstance(expression, exp.Select):
                return [current]
            if (type(expression) is not exp.Union or expression.args.get("distinct") is not False
                    or current.outer_columns or any(v for k, v in expression.args.items()
                        if k not in {"this", "expression", "distinct"})):
                return None
            result = []
            for child in current.set_operation_scopes:
                items = leaves(child)
                if items is None:
                    return None
                result.extend(items)
            return result
        branches = leaves(scope)
        if not branches or len(branches) < 2:
            return None
        bound = []
        for branch in branches:
            if (not isinstance(branch.expression, exp.Select) or branch in self.open_scopes
                    or branch.outer_columns):
                return None
            items = branch.expression.selects
            names = [item.alias_or_name.lower() for item in items]
            values = outputs.get(branch, {})
            if (not names or any(not name or item.is_star for name, item in zip(names, items))
                    or len(set(names)) != len(names) or any(name not in values for name in names)):
                return None
            bound.append([(name, values[name]) for name in names])
        left = bound[0]
        if any(len(items) != len(left) for items in bound):
            return None
        merged = {}
        # For logical reads require complete, identical original output names
        # in every arm. Do not infer equivalence from a dialect's case folding
        # or from the first branch's aliases.
        def verified_names(arm):
            identifiers = [item.args.get("alias") if type(item) is exp.Alias
                           else item.this if type(item) is exp.Column else None
                           for item in arm.expression.selects]
            if any(type(identifier) is not exp.Identifier or identifier.quoted
                   or not self.identifier_anchor(identifier, identifier.name)
                   for identifier in identifiers):
                return None
            return tuple(identifier.name for identifier in identifiers)

        names = verified_names(branches[0])
        same_names = names is not None and all(verified_names(arm) == names for arm in branches[1:])
        complete_bindings = all(value.kind != "UNKNOWN" for row in bound for _, value in row)
        supported = {"WHOLE_RAW", "EXTRACT", "ELEMENT_STRING", "CONSTANT"}
        unverified_type = False
        for slot, (name, _) in enumerate(left, 1):
            # Do not combine unresolved slots or arbitrary computations that
            # may have only partial dependencies.
            # No single exact identity survives a set of branches. Keep separate
            # origins only when their JSON carrier type is independently proved.
            values = [items[slot - 1][1] for items in bound]
            projections = [arm.expression.selects[slot - 1] for arm in branches]
            kind = ("UNION_VALUE" if len(branches) > 2 else "DERIVED") if all(
                value.kind in supported for value in values) else "UNKNOWN"
            hops = None
            if (same_names and complete_bindings
                    and all(self.native_json_text_arm(arm, item, value)
                            for arm, item, value in zip(branches, projections, values, strict=True))):
                # Native GET_JSON_OBJECT returns STRING in Hive and Spark.
                hops = (("parse", "json"),)
            if same_names and complete_bindings and any(value.kind == "WHOLE_RAW" for value in values):
                bare = [item.this if type(item) is exp.Alias else item for item in projections]
                if all(
                    (type(item) is exp.Column and not item.is_star
                     and value.kind == "WHOLE_RAW"
                     and value.source_binding_status == "SQL_NAMED_RELATION_COLUMN"
                     and (item.table or self.unqualified_union_column(item, arm, projection)))
                    or (type(item) is exp.Null and value.kind == "CONSTANT")
                    for item, value, arm, projection in zip(bare, values, branches, projections, strict=True)
                ):
                    self.union_readable_slots.add((scope, slot))
                    if self.string_columns and all(value.kind == "WHOLE_RAW" for value in values):
                        versions = {self.physical_string_version(arm, item)
                                    for arm, item in zip(branches, bare, strict=True)}
                        if len(versions) == 1 and None not in versions:
                            hops = ()
            merged[name] = combine(values, kind)
            if hops is None:
                unverified_type = True
            else:
                merged[name] = replace(merged[name], union_json_hops=hops)
            # Slot identity follows the validated positional layout even when
            # the selected value or its common runtime type is unknown.
            item = branches[0].expression.selects[slot - 1]
            self.mapping(self.scope_ids[scope], False, None, slot, name, item, merged[name])
            self.mappings[-1]["union_branches"] = [
                {"branch_slot": i, "producer": {"statement": self.statement,
                 "scope": self.scope_ids[branch], "slot": slot},
                 "branch_kind": values[i - 1].kind,
                 "position": self.mapping_evidence(branch.expression.selects[slot - 1],
                     bound[i - 1][slot - 1][0], projection_site=True)["position"]}
                for i, branch in enumerate(branches, 1)]
        if unverified_type:
            self.unknown("UNION_ALL_TYPE_COERCION_UNVERIFIED", node)
        return merged

    def parse_slices(self, *, read_macros=False, reliable=False, cache=None, parts=None):
        if cache is None:
            cache = {}
        statements = []
        authentic_spark = (reliable and self.dialect == "spark"
                            and not any(tag in self.sql for tag in ("${", "{%", "{{")))
        if parts is None:
            parts = statement_parts(self.sql, self.dialect, reliable=reliable)
        for idx, (tokens, end, terminated) in enumerate(parts, 1):
            start = tokens[0].start
            if read_macros and macro_prefix(self.sql, tokens):
                macro = legacy_hive_macro(self.sql, tokens, end, terminated, idx, cache) if self.dialect == "hive" else None
                if macro is None:
                    macro = fixed_read_macro(self.sql, tokens, end, terminated, idx, cache, self.dialect)
                statements.append((idx, macro, tokens))
                continue
            node = parse_slice(self.sql, start, end, self.dialect, tokens[0].line, cache,
                               original_recovery_slice=authentic_spark)
            statements.append((idx, node, None))
        return statements

    def run(self):
        parsed = False
        recovered = 0
        statements = []
        try:
            has_macro_word = re.search(r"\bmacro\b", self.sql, re.IGNORECASE)
            spark_macro_parts = None
            # Statically read explicit warehouse macro DDL without asserting
            # that standard Spark can execute that statement.
            if (self.dialect == "spark" and has_macro_word
                    and not any(tag in self.sql for tag in ("${", "{%", "{{"))):
                try:
                    parts = list(statement_parts(self.sql, self.dialect, reliable=True))
                except SqlglotError:
                    parts = ()
                if any(macro_prefix(self.sql, tokens) for tokens, _, _ in parts):
                    spark_macro_parts = parts
            if spark_macro_parts is not None:
                statements = self.parse_slices(read_macros=True, reliable=True, parts=spark_macro_parts)
                parsed = not any(isinstance(node, StatementFailure) for _, node, _ in statements)
            elif self.dialect == "hive" and has_macro_word:
                cache = {}
                slices = self.parse_slices(read_macros=True, cache=cache)
                parsed = not any(isinstance(node, StatementFailure) for _, node, _ in slices)
                statements = slices if parsed else self.parse_slices(
                    read_macros=True, reliable=True, cache=cache
                )
            else:
                try:
                    statements = [(i, s, None)
                                  for i, s in enumerate(parse_with_json_path_positions(self.sql, self.dialect), 1)
                                  if s is not None]
                    parsed = True
                except SqlglotError:
                    statements = self.parse_slices(reliable=True)
            if not parsed:
                recovered = sum(node is not None and not isinstance(node, StatementFailure)
                                for _, node, _ in statements)
        except SqlglotError as err:
            self.unknowns.append({"code": "PARSE_ERROR", "statement": None, "position": None,
                                  "message": str(err)})
            statements = []
        # SQLGlot can represent a comment following a separator as a Semicolon.
        # A script containing only these markers has no executable statements.
        if parsed and statements and all(isinstance(node, exp.Semicolon) for _, node, _ in statements):
            statements = []
        # New N-ary evidence does not cross registration/declaration statements.
        # Keep the existing binary contract unchanged.
        if parsed and len(statements) == 1:
            _, only_statement, declaration = statements[0]
            self.allow_multi_coalesce = (
                declaration is None and isinstance(only_statement, exp.Query)
                and not any(w.args.get("udfs") for w in only_statement.find_all(exp.With))
            )
            # The single statement shape is only a prerequisite to correlate
            # original locations, never proof of the current registry state.
            self.allow_concat_literal_site = (
                (self.on_concat_literal_site is not None or self.verified_concat is not None)
                and self.dialect == "spark" and declaration is None
                and isinstance(only_statement, (exp.Query, exp.Create, exp.Insert))
                and not any(tag in self.sql for tag in ("${", "{%", "{{"))
                and not any(w.args.get("udfs") for w in only_statement.find_all(exp.With))
            )
        # A script prefix can change function registration. Do not infer a
        # builtin across any other statement or an inline UDF declaration.
        if parsed and self.dialect == "hive" and len(statements) == 1:
            _, only_statement, declaration = statements[0]
            if declaration is None and isinstance(only_statement, (exp.Query, exp.Insert)):
                self.allow_text_map_evidence = not any(
                    w.args.get("udfs") for w in only_statement.find_all(exp.With)
                )
        # Keep the original full list for feature-eligibility gates above.
        # Suppress only the verified auxiliary diagnostic; no new proof is
        # authorized by treating this script as a standalone statement.
        neutral = neutral_spark_prefix_ordinal(self.sql, self.dialect, statements) if parsed else None
        for index, statement, declaration_tokens in statements:
            if index == neutral:
                continue
            self.statement = index
            if self.on_statement is not None:
                self.on_statement(index, statement, parsed)
            if (isinstance(statement, exp.Create) and statement.args.get("kind") == "FUNCTION"
                    and isinstance(statement.this, exp.Table) and statement.this.name.lower() == "json_tuple"):
                self.tuple_overridden = True
            if (isinstance(statement, exp.Create) and statement.args.get("kind") == "FUNCTION"
                    and isinstance(statement.this, exp.Table)):
                function_name = statement.this.name.lower()
                self.macros.pop(function_name, None)
                self.seen_macros.add(function_name)
            if (isinstance(statement, exp.Create) and statement.args.get("kind") == "FUNCTION"
                    and isinstance(statement.this, exp.Table)
                    and statement.this.name.lower() == "get_json_object"):
                self.json_builtin_overridden = True
            if (isinstance(statement, exp.Create) and statement.args.get("kind") == "FUNCTION"
                    and isinstance(statement.this, exp.Table)
                    and statement.this.name.lower() in {"map", "explode"}):
                self.fixed_map_overridden = True
            if isinstance(statement, StatementFailure):
                self.unknowns.append({"code": "PARSE_ERROR", "statement": index,
                                      "position": statement.position, "message": statement.message})
                self.macros.clear()
                continue
            if declaration_tokens is not None:
                token = declaration_tokens[3] if len(declaration_tokens) > 3 else declaration_tokens[0]
                name = token.text.lower()
                if name == "json_tuple":
                    self.tuple_overridden = True
                if name == "get_json_object":
                    self.json_builtin_overridden = True
                if name in {"map", "explode"}:
                    self.fixed_map_overridden = True
                duplicate = name in self.seen_macros
                self.seen_macros.add(name)
                if duplicate or statement is None:
                    self.macros.pop(name, None)
                    self.unknowns.append({
                        "code": "MACRO_REDEFINITION" if duplicate else "UNSUPPORTED_MACRO_DEFINITION",
                        "statement": index, "clause": None, "inputs": [], "expression": token.text,
                        "position": {"start": token.start, "end": token.end + 1,
                                     "line": token.line, "column_end": token.col},
                    })
                else:
                    self.macros[name] = statement
                continue
            query = statement
            target = None
            if isinstance(statement, (exp.Insert, exp.Create)):
                target = statement.this.sql(dialect=self.dialect)
                query = statement.args.get("expression")
                # Hive WITH ... INSERT stores the WITH on the statement, not
                # its SELECT. Transfer the AST clause on a private query copy;
                # otherwise its CTE names are mistaken for physical relations.
                if isinstance(query, exp.Query) and statement.args.get("with_") is not None:
                    if query.args.get("with_") is not None:
                        self.unknown("CONFLICTING_QUERY_WITH", statement)
                        continue
                    query = query.copy()
                    query.set("with_", statement.args["with_"].copy())
            if not isinstance(query, exp.Query):
                if isinstance(statement, exp.Command) and str(statement.this).upper() == "DROP":
                    dropped = re.fullmatch(r"\s*TEMPORARY\s+MACRO\s+(?:IF\s+EXISTS\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*",
                                           str(statement.expression), re.IGNORECASE)
                    if dropped:
                        self.macros.pop(dropped[1].lower(), None)
                        continue
                self.unknown("UNSUPPORTED_STATEMENT", statement)
                if not (isinstance(statement, exp.Create) and statement.args.get("kind") in {"TABLE", "FUNCTION"}
                        and isinstance(statement.this, (exp.Table, exp.Schema))):
                    self.macros.clear()
                continue
            if query.args.get("with_") and query.args["with_"].args.get("recursive"):
                self.unknown("RECURSIVE_QUERY", query)
                continue
            try:
                self.allow_fixed_map_evidence = (parsed and self.dialect == "hive"
                                                 and not self.fixed_map_overridden)
                mapping_start = len(self.mappings)
                self.query(query, target, check_projection=(
                    parsed and len(statements) == 1 and type(statement) is exp.Select
                ))
                if self.on_query is not None:
                    by_id = {identity: scope for scope, identity in self.scope_ids.items()}
                    ports = {scope: [] for scope in self.scope_ids}
                    for mapping in self.mappings[mapping_start:]:
                        ports[by_id[mapping["scope"]]].append({key: mapping[key] for key in ("statement", "scope", "slot")})
                    self.on_query({"statement": index, "tree": statement, "query": query,
                                   "scope_ids": self.scope_ids.copy(), "ports": ports})
            except SqlglotError as err:
                self.unknown("SCOPE_ERROR", query)
                self.unknowns[-1]["message"] = str(err)
        if sum(tokens is None and index != neutral for index, _, tokens in statements) > 1:
            self.unknowns.append({"code": "CROSS_STATEMENT_BINDING_UNVERIFIED",
                                  "statement": None, "position": None})
        gaps = {u["statement"] for u in self.unknowns}
        for i, use in enumerate(self.uses):
            if use["kind"] == "TUPLE_REQUEST":
                use["active"] = True if i in self.active else (
                    None if None in gaps or use["statement"] in gaps else False
                )
        # Negative slot IDs cannot collide with the existing tuple request IDs.
        self.uses.extend(row for slot, row in self.macro_argument_reads.values() if slot in self.active)
        if parsed and not statements:
            analysis_status = "NO_ANALYZABLE_SQL"
        elif (not parsed or self.unknowns or self.has_unverified_root_projection
              or not any(mapping["root"] for mapping in self.mappings)
              or any(mapping["kind"] == "UNKNOWN" for mapping in self.mappings)):
            analysis_status = "ANALYSIS_INCOMPLETE"
        elif any(use["kind"] == "EXTRACT" or (use["kind"] == "TUPLE_REQUEST" and use["active"])
                 for use in self.uses):
            analysis_status = "JSON_USE_OBSERVED"
        elif self.no_json_projection:
            analysis_status = "NO_JSON_USE_IN_SCOPE"
        else:
            analysis_status = "ANALYSIS_INCOMPLETE"
        return {
            "uses": self.uses, "mappings": self.mappings, "unknowns": self.unknowns,
            **({"union_output_reads": self.union_output_reads} if self.union_output_reads else {}),
            "generators": self.generators,
            "opaque_call_arguments": self.opaque_call_arguments,
            "windows": self.windows, "row_selections": self.row_selections,
            "coverage": {"parsed": parsed, "partial": not parsed and recovered > 0,
                         "recovered": recovered, "complete": False,
                         "analysis_status": analysis_status,
                         **({"projection_slot_counts": self.projection_slot_counts}
                            if self.projection_slot_counts is not None else {}),
                         "locally_reviewable_projection_only": self.locally_reviewable_projection_only,
                         "fragment_supported": parsed and bool(self.mappings) and not self.unknowns,
                         "source_boundary": "SQL_NAMED_RELATIONS",
                         "catalog_verified": False, "engine_semantics_verified": False,
                         "source_schema_binding": {
                             "basis": "CALLER_DECLARATION",
                             "applied": self.applied_schemas,
                             "ignored": self.ignored_schemas,
                             "not_applied": sorted(self.declarations.keys() - self.applied_schemas.keys()),
                         },
                         "dialect": self.dialect, "sqlglot": sqlglot.__version__,
                         "sql_sha256": hashlib.sha256(self.sql.encode("utf-8")).hexdigest()},
        }

    def projection_only(self, query, scopes, *, allow_json=True, filter_clause=False):
        def identifier(node):
            return (type(node) is exp.Identifier and bool(node.name)
                    and only_projection_args(node, {"this", "quoted"}))

        def relation_alias(node):
            return (type(node) is exp.TableAlias and identifier(node.this)
                    and only_projection_args(node, {"this", "columns"})
                    and all(identifier(c) for c in node.columns))

        def qualifiers(node, parts):
            return all(node.args.get(k) is None or identifier(node.args[k]) for k in parts)

        def column(node):
            return (type(node) is exp.Column and identifier(node.this)
                    and qualifiers(node, ("table", "db", "catalog"))
                    and only_projection_args(node, {"this", "table", "db", "catalog"}))

        def projection_value(node):
            if type(node) is exp.Alias:
                if (not identifier(node.args.get("alias"))
                        or not only_projection_args(node, {"this", "alias"})):
                    return None
                return node.this
            return node

        def scalar_literal(node):
            if type(node) is exp.Literal:
                return only_projection_args(node, {"this", "is_string"})
            if type(node) in {exp.Boolean, exp.Null}:
                return only_projection_args(node, {"this"})
            return False

        def projection(node):
            node = projection_value(node)
            if column(node):
                return True
            if not allow_json:
                return scalar_literal(node)
            if (type(node) not in {exp.JSONExtractScalar, exp.JSONExtract}
                    or not column(node.this) or not self.is_unqualified_builtin(node, "get_json_object")
                    or not only_projection_args(node, {"this", "expression"})):
                return False
            path = node.expression
            return (path_tokens(path) is not None and only_projection_args(path, {"expressions"})
                    and all(only_projection_args(part, {"this"} if i else set())
                            for i, part in enumerate(path.expressions)))

        if not scopes or scopes[-1].expression is not query:
            return False
        scoped = {id(scope.expression) for scope in scopes}
        for scope in scopes:
            select = scope.expression
            if (type(select) is not exp.Select
                    or not only_projection_args(select, {"expressions", "from_", "where"} if filter_clause else {"expressions", "from_", "with_"})
                    or not select.expressions or not all(projection(e) for e in select.expressions)):
                return False
            with_clause = select.args.get("with_")
            if with_clause is not None and (
                type(with_clause) is not exp.With or not with_clause.expressions
                or not only_projection_args(with_clause, {"expressions"})
                or not all(type(cte) is exp.CTE and type(cte.this) is exp.Select
                           and id(cte.this) in scoped and relation_alias(cte.args.get("alias"))
                           and only_projection_args(cte, {"this", "alias"})
                           for cte in with_clause.expressions)
            ):
                return False
            from_clause = select.args.get("from_")
            if (not allow_json and from_clause is None
                    and all(scalar_literal(projection_value(e)) for e in select.expressions)):
                continue
            if (type(from_clause) is not exp.From or not only_projection_args(from_clause, {"this"})
                    or len(scope.selected_sources) != 1):
                return False
            source = from_clause.this
            if type(source) is exp.Table:
                alias = source.args.get("alias")
                if (not identifier(source.this) or not qualifiers(source, ("db", "catalog"))
                        or (alias is not None and not relation_alias(alias))
                        or not only_projection_args(source, {"this", "db", "catalog", "alias"})):
                    return False
            elif (type(source) is not exp.Subquery or type(source.this) is not exp.Select
                  or id(source.this) not in scoped or not relation_alias(source.args.get("alias"))
                  or not only_projection_args(source, {"this", "alias"})):
                return False
        return True

    def query(self, query, target, *, check_projection=False):
        self.collect_join_sites = check_projection and self.dialect == "spark"
        scopes = traverse_scope(query)
        self.macro_read_scopes = set()
        if self.dialect == "hive" and self.macros and scopes:
            pending = [scopes[-1]]
            while pending:
                scope = pending.pop()
                if scope in self.macro_read_scopes:
                    continue
                self.macro_read_scopes.add(scope)
                pending.extend(scope.subquery_scopes)
                pending.extend(scope.set_operation_scopes)
                pending.extend(source for _, source in scope.selected_sources.values() if isinstance(source, Scope))
        outputs = {}
        self.open_scopes = set()
        self.unresolved_star_outputs = {}
        if not scopes:
            self.unknown("NO_QUERY_SCOPE", query)
        scope_ids = {scope: f"{self.statement}:{idx}" for idx, scope in enumerate(scopes, 1)}
        self.scope_ids = scope_ids
        self.projection_occurrences = {}
        self.union_readable_slots = set()
        self.union_occurrence_producers = {}
        self.direct_json_relations = {}
        self.ordered_derived_ports = {}
        self.ordered_star_references = {}
        self.union_projection_aliases = {}
        self.union_relays = {}
        self.cte_slots = {}
        self.rank_slots = {}
        self.coalesce_branch_evidence = type(query) is exp.Select and any(
            self.coalesce_args(item) is not None for item in query.selects
        )
        # Branches have native scopes. Report branch facts without pretending
        # that set-level output coercion or a production target was analyzed.
        plain_union = (
            self.dialect == "hive" and target is None and isinstance(query, exp.Union)
            and query.args.get("distinct") is False
            and isinstance(query.this, exp.Select) and isinstance(query.expression, exp.Select)
            and not any(v for k, v in query.args.items() if k not in {"this", "expression", "distinct"})
        )
        # An unnamed leaf SELECT still has a positional output. Use its exact
        # original text only as a display label; do not invent an engine alias.
        filter_site = self.scalar_filter_site(query, scopes) if check_projection else None
        anonymous_label = None
        if (check_projection and self.dialect == "spark" and len(query.selects) == 1 and len(scopes) <= 2
                and not self.declarations and not self.ignored_schemas):
            item = query.selects[0]
            if (type(item) in (exp.JSONExtractScalar, exp.JSONExtract) and not item.alias_or_name
                    and type(item.this) is exp.Column and item.this.table
                    and (filter_site or self.projection_only(query, scopes))):
                tokens = path_tokens(item.expression)
                pos = self.evidence(item)["position"]
                close = self.call_closer(pos["end"]) if pos else None
                if (tokens and all(kind == "key" for kind, _ in tokens) and close
                        and (len(tokens) == 1 or filter_site)):
                    anonymous_label = self.sql[pos["start"]:close.end + 1]
        for scope, scope_id in scope_ids.items():
            self.current_scope_id = scope_id
            source = scope.expression
            root = source is query
            if isinstance(source, exp.Select):
                outputs[scope] = self.select(scope, outputs, scope_id, root, target if root else None,
                                             anonymous_root_label=anonymous_label if root else None)
                if scope.is_cte and scope not in self.open_scopes:
                    names = scope.outer_columns or [item.alias_or_name for item in source.selects]
                    self.cte_slots[scope] = {
                        name.lower(): (idx, outputs[scope][name.lower()].kind)
                        for idx, (name, item) in enumerate(zip(names, source.selects), 1)
                        if (name and not item.is_star
                            and outputs[scope].get(name.lower(), Value()).kind in {"WHOLE_RAW", "EXTRACT"})
                    }
            elif isinstance(source, exp.UDTF):
                outputs[scope] = self.lateral(scope, outputs, scope_ids)
                if self.generators and self.generators[-1]["scope"] == scope_id:
                    generator = self.generators[-1]
                    for port in generator["outputs"]:
                        self.generator_outputs[scope_id, port["column"].lower()] = {
                            "kind": "PROJECTION", "generator_id": generator["id"],
                            "relation_alias": port["relation_alias"], "column": port["column"],
                            "producer": {"statement": self.statement, "scope": scope_id, "slot": port["slot"]}}
                if not outputs[scope]:
                    self.open_scopes.add(scope)
                table_alias = source.args.get('alias')
                identifiers = table_alias.columns if isinstance(table_alias, exp.TableAlias) else []
                for slot, alias in enumerate(source.alias_column_names, 1):
                    if alias.lower() in outputs[scope]:
                        self.mapping(scope_id, False, None, slot, alias, source,
                                     outputs[scope][alias.lower()],
                                     anchor=identifiers[slot - 1] if slot <= len(identifiers) else None)
            else:
                merged = self.positional_union_inputs(scope, outputs) if not root else None
                if merged is not None:
                    outputs[scope] = merged
                    continue
                self.unknown("UNION_ALL_BRANCHES_ONLY" if root and plain_union and self.macros
                             else "UNSUPPORTED_SCOPE", source)
                self.open_scopes.add(scope)
        if check_projection:
            if self.dialect == "spark":
                self.locally_reviewable_projection_only = self.projection_only(query, scopes)
                if self.locally_reviewable_projection_only:
                    # Independent inventory: an unnamed projection may have no mapping.
                    self.projection_slot_counts = {scope_ids[s]: len(s.expression.selects) for s in scopes}
                if self.locally_reviewable_projection_only and len(scopes) == 1 and not query.args.get("with_"):
                    self.mark_direct_extracts(scopes[0], outputs[scopes[0]])
                    self.mark_mixed_direct_extracts(scopes[0], outputs[scopes[0]])
                elif filter_site:
                    self.mark_direct_extracts(scopes[0], outputs[scopes[0]], filter_site=filter_site)
            if not self.unknowns:
                self.no_json_projection = self.projection_only(query, scopes, allow_json=False)


def analyze_subfields(sql: str, dialect: str = "spark", source_schemas: Mapping | None = None, *,
                      observe_bound_query=None, observe_statement=None, allow_root_ordered_star=True,
                      observe_concat_literal_site=None, verified_concat: VerifiedConcatPath | None = None,
                      verified_hive_root: VerifiedHiveRootPath | None = None) -> dict:
    """Return SQL-level facts; complete caller declarations can rule out source columns."""
    if dialect not in {"spark", "hive"}:
        raise ValueError("dialect must be 'spark' or 'hive'")
    analysis = Analysis(sql, dialect, source_schemas, allow_root_ordered_star=allow_root_ordered_star)
    if observe_bound_query is not None:
        analysis.on_query = lambda event: observe_bound_query(analysis, event)
    if observe_statement is not None:
        analysis.on_statement = lambda *args: observe_statement(analysis, *args)
    analysis.on_concat_literal_site = observe_concat_literal_site
    if (dialect == "spark" and type(verified_concat) is VerifiedConcatPath
            and verified_concat.sql_sha256 == hashlib.sha256(sql.encode("utf-8")).hexdigest()):
        analysis.verified_concat = verified_concat
    if (dialect == "hive" and type(verified_hive_root) is VerifiedHiveRootPath
            and verified_hive_root.sql_sha256 == hashlib.sha256(sql.encode("utf-8")).hexdigest()):
        analysis.verified_hive_root = verified_hive_root
    return analysis.run()
