"""Strict statement intake for final-output subfield analysis.

Only this analyzer consumes the normalized AST; the existing source evidence
endpoint continues to parse original SQL using its own provenance rules.
"""

from bisect import bisect_right
from dataclasses import dataclass
import re

import sqlglot
from sqlglot import exp
from sqlglot.dialects import Dialect
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType


_WORD = r"[A-Za-z_][A-Za-z_0-9]*"
_DB_TEMPLATE = re.compile(r"""\$\{\s*db\s*\[\s*(['"])([A-Za-z_][A-Za-z_0-9]*)\1\s*\]\s*\}""")
_LEXICAL = re.compile(
    r"""(?P<quoted>'(?:''|\\.|[^'\\])*'|"(?:""|\\.|[^"\\])*"|`(?:``|[^`])*`)"""
    r"|(?P<comment>--[^\n]*|/\*.*?\*/)"
    r"|(?P<template>\$\{[^{}]*\}|\{\{.*?\}\}|\{%.*?%\}|\{\#.*?\#\})",
    re.DOTALL,
)
_MACRO = re.compile(
    rf"CREATE\s+TEMPORARY\s+MACRO\s+({_WORD})\s*\(([^()]*)\)\s*(.+)",
    re.I | re.S,
)
_FORMAL = re.compile(
    rf"({_WORD})\s+(?:string|boolean|tinyint|smallint|int|bigint|float|double)",
    re.I,
)
_SET = re.compile(r"SET\s+([\w.-]+)\s*=\s*[^;]+", re.I)
_TEMP_FUNCTION = re.compile(
    rf"CREATE\s+TEMPORARY\s+FUNCTION\s+({_WORD})\s+AS\s+'[^']+'"
    r"(?:\s+USING\s+(?:JAR|FILE|ARCHIVE)\s+'[^']+')?",
    re.I,
)
_ADD = re.compile(r"ADD\s+(?:JAR|FILE|ARCHIVE)\s+\S+", re.I)
_DROP_MACRO = re.compile(rf"DROP\s+TEMPORARY\s+MACRO\s+(?:IF\s+EXISTS\s+)?({_WORD})", re.I)
_QUALIFIED_IDENTIFIER = re.compile(rf"{_WORD}(?:\.{_WORD}){{1,2}}")


@dataclass(frozen=True)
class _Macro:
    parameters: tuple[str, ...]
    body: exp.Expression


def _normalize(sql: str, *, hive_like: bool) -> tuple[str, bool]:
    """Rewrite lexical template tokens without moving the original coordinates.

    Database lookups of the literal form db['name'] use their declared logical
    database name. Other unquoted templates can change the relation/query and
    are never used to prove a negative. Quoted values stay as authored.
    """
    complete = True

    def replace(match: re.Match) -> str:
        nonlocal complete
        source = match.group()
        if match.lastgroup != "template":
            return source
        database = _DB_TEMPLATE.fullmatch(source) if hive_like else None
        if not database and not source.startswith("{#"):
            complete = False
        # Keep CR/LF coordinates even for multiline parameter templates.
        blank = "".join(char if char in "\r\n" else " " for char in source)
        if database:
            lo, hi = database.span(2)
            return blank[:lo] + database[2] + blank[hi:]
        return blank

    return _LEXICAL.sub(replace, sql), complete


_EXPORTED_TASK = re.compile(
    r"--[ \t]+#{5,}[ \t]+任务[ \t]+([1-9][0-9]{0,2})/([1-9][0-9]{0,2})"
    r"[ \t]*\|[ \t]*dagId:[ \t]*([0-9]+)[ \t]+#{5,}[ \t\r]*"
)


def _export_task_starts(sql: str, dialect: Dialect) -> list[int]:
    if "dagId:" not in sql:
        return [0]
    markers = []
    for span in _LEXICAL.finditer(sql):
        if span.lastgroup != "comment" or (span.start() and sql[span.start() - 1] != "\n"):
            continue
        if match := _EXPORTED_TASK.fullmatch(span.group()):
            markers.append((span.start(), *map(int, match.groups())))
    if (not markers or len({dag_id for _, _, _, dag_id in markers}) != len(markers)
            or any(seq != i or total != len(markers)
                   for i, (_, seq, total, _) in enumerate(markers, 1))
            or dialect.tokenize(sql[:markers[0][0]])):
        return [0]
    return [item[0] for item in markers]


def _statement_slices(sql: str, dialect: Dialect):
    first = None
    for token in dialect.tokenize(sql):
        if token.token_type == TokenType.SEMICOLON:
            if first is not None:
                yield first, token.start
                first = None
        elif first is None:
            first = token.start
    if first is not None:
        yield first, len(sql)


_VIEW_DDL = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMPORARY\s+)?VIEW\b", re.I)
_PARTITIONED_ON = re.compile(r"\bPARTITIONED\s+ON\s*\(", re.I)


def _normalize_view_partitions(text: str, dialect: Dialect) -> str:
    """Hive metastore VIEW exports spell the column-only clause PARTITIONED ON."""
    if not _VIEW_DDL.match(text) or not _PARTITIONED_ON.search(text):
        return text
    tokens = dialect.tokenize(text)
    depth = 0
    for i, token in enumerate(tokens):
        kind = token.token_type
        if kind == TokenType.L_PAREN:
            depth += 1
        elif kind == TokenType.R_PAREN:
            depth -= 1
        if depth:
            continue
        if kind == TokenType.ALIAS:
            break
        if ((kind, token.text.upper()) != (TokenType.VAR, "PARTITIONED")
                or [t.token_type for t in tokens[i + 1:i + 3]]
                != [TokenType.ON, TokenType.L_PAREN]):
            continue
        # Accept only a non-empty comma-separated list of column identifiers.
        # Do not rewrite expressions or syntax in the SELECT body.
        j = i + 3
        while j < len(tokens) and tokens[j].token_type in (TokenType.VAR, TokenType.IDENTIFIER):
            j += 1
            if j >= len(tokens):
                break
            if tokens[j].token_type == TokenType.COMMA:
                j += 1
                continue
            if tokens[j].token_type == TokenType.R_PAREN:
                on = tokens[i + 1]
                return text[:on.start] + "BY" + text[on.end + 1:]
            break
        return text
    return text


def _parse_at(sql: str, start: int, end: int, dialect: Dialect, lines: list[int]):
    node = sqlglot.parse_one(_normalize_view_partitions(sql[start:end], dialect), read=dialect)
    for part in node.walk():
        meta = part.meta
        if "start" in meta and "end" in meta:
            meta["start"] += start
            meta["end"] += start
            meta["line"] = bisect_right(lines, meta["end"])
            meta["col"] = meta["end"] - lines[meta["line"] - 1] + 1
    return node


def _read_macro(sql: str, start: int, end: int, dialect: Dialect, lines: list[int], match: re.Match):
    parameters = tuple(_FORMAL.fullmatch(item.strip()) for item in match[2].split(",")) if match[2].strip() else ()
    if not all(parameters):
        return None
    formals = tuple(parameter[1].lower() for parameter in parameters)
    if len(formals) != len(set(formals)):
        return None
    body = _parse_at(sql, start + match.start(3), end, dialect, lines)
    if any(isinstance(part, (exp.Query, exp.UDTF, exp.Star, exp.Window, exp.AggFunc, exp.Command,
                             exp.Alias, exp.DDL, exp.DML))
           or (isinstance(part, exp.Column)
               and (part.table or part.is_star or part.name.lower() not in formals))
           for part in body.walk()):
        return None
    return _Macro(formals, body)


def _expand_macros(node, macros, dialect):
    complete = True
    # Bound recursive expansion as well as cyclic references. Unknown calls
    # remain ordinary opaque expressions; their arguments are not dropped.
    budget = 10_000

    def expand(tree, stack):
        def substitute(part):
            nonlocal complete, budget
            if not isinstance(part, exp.Anonymous) or isinstance(part.parent, exp.Dot):
                return part
            name = part.name.lower()
            if name not in macros:
                return part
            macro = macros[name]
            if (macro is None or name in stack or len(stack) >= 16 or budget <= 0
                    or len(macro.parameters) != len(part.expressions)):
                complete = False
                return part
            budget -= 1
            bindings = dict(zip(macro.parameters, (expand(arg.copy(), stack) for arg in part.expressions)))
            body = macro.body.transform(
                lambda child: bindings[child.name.lower()].copy() if isinstance(child, exp.Column) else child
            )
            for path_read in body.find_all(exp.JSONExtractScalar, exp.JSONExtract):
                path = path_read.expression
                if isinstance(path, exp.Literal) and path.is_string:
                    path_read.set("expression", dialect.to_json_path(path))
            return expand(body, (*stack, name))

        return tree.transform(substitute, copy=False)

    return expand(node, ()), complete


def _normalize_bigint_cast(node, macros, function_bindings):
    # Both engines register the unqualified BIGINT shorthand as a conversion.
    # A qualified or explicitly replaced function is not the builtin.
    if "bigint" in macros or "bigint" in function_bindings:
        return
    for call in reversed(list(node.find_all(exp.Anonymous))):
        if (isinstance(call.this, str) and call.name.lower() == "bigint"
                and len(call.expressions) == 1 and not isinstance(call.parent, exp.Dot)):
            cast = exp.Cast(this=call.expressions[0].copy(), to=exp.DataType.build("BIGINT"))
            cast.meta.update(call.meta)
            call.replace(cast)


def _mark_template_paths(node):
    complete = True
    for part in node.find_all(exp.JSONExtractScalar, exp.JSONExtract, exp.JSONValue):
        path = part.expression
        if path and any(marker in path.sql() for marker in ("${", "{{", "{%")):
            part.set("expression", exp.Placeholder())
            complete = False
    return complete


def _normalize_tables(node):
    for table in node.find_all(exp.Table):
        embedded = table.this
        if (table.db or table.catalog or not isinstance(embedded, exp.Identifier)
                or not embedded.quoted or not _QUALIFIED_IDENTIFIER.fullmatch(embedded.name)):
            continue
        # Hive metastore exports can backtick the whole catalog path.
        parts = embedded.name.split(".")
        for key, name in zip(("this", "db", "catalog"), reversed(parts)):
            component = exp.to_identifier(name, quoted=True)
            component.meta.update(embedded.meta)
            table.set(key, component)


def _read_external_macros(sql, reader, hive_like):
    if not sql or not sql.strip():
        return {}, True
    if not hive_like:
        return {}, False
    normalized, complete = _normalize(sql, hive_like=True)
    macros = {}
    try:
        lines = [0] + [match.end() for match in re.finditer("\n", sql)]
        for start, end in _statement_slices(normalized, reader):
            text = normalized[start:end].rstrip()
            match = _MACRO.fullmatch(text)
            if not match:
                complete = False
                continue
            name = match[1].lower()
            try:
                macros[name] = _read_macro(normalized, start, start + len(text), reader, lines, match)
            except SqlglotError:
                macros[name] = None
            if macros[name] is None:
                complete = False
            else:
                # The separate definitions have no coordinates in the ETL
                # source. Actual arguments retain their original positions.
                for part in macros[name].body.walk():
                    part.meta.clear()
    except (SqlglotError, RecursionError):
        complete = False
    return macros, complete


def parse_result_statements(
    sql: str, dialect: str, *, udf_sql: str | None = None
) -> tuple[list[exp.Expression], bool]:
    """Return analyzable output candidates in order, plus completeness.

    The caller decides whether an output candidate is transient or terminal.
    Unsupported active statements do not hide recoverable neighboring outputs,
    but they prevent the returned script from proving an absent output path.
    """
    hive_like = dialect.lower() in {"hive", "spark", "spark2", "databricks"}
    try:
        reader = Dialect.get_or_raise(dialect)
        normalized, complete = _normalize(sql, hive_like=hive_like)
        task_starts = _export_task_starts(normalized, reader)
    except (SqlglotError, ValueError):
        return [], False
    lines = [0] + [match.end() for match in re.finditer("\n", sql)]
    supplied_macros, external_complete = _read_external_macros(udf_sql, reader, hive_like)
    macros = dict(supplied_macros)
    function_bindings = {}
    complete &= external_complete
    results = []
    slices = []
    for task, (lo, hi) in enumerate(zip(task_starts, task_starts[1:] + [len(normalized)])):
        try:
            slices.extend((task, lo + start, lo + end)
                          for start, end in _statement_slices(normalized[lo:hi], reader))
        except (SqlglotError, ValueError):
            complete = False
    current_task = 0
    for task, start, end in slices:
        if task != current_task:
            macros = dict(supplied_macros)
            function_bindings.clear()
            current_task = task
        statement = normalized[start:end].rstrip()
        try:
            macro = _MACRO.fullmatch(statement) if hive_like else None
            if macro:
                name = macro[1].lower()
                macros[name] = _read_macro(normalized, start, start + len(statement), reader, lines, macro)
                complete = complete and macros[name] is not None
                continue
            drop = _DROP_MACRO.fullmatch(statement) if hive_like else None
            if drop:
                macros.pop(drop[1].lower(), None)
                continue
            registration = _TEMP_FUNCTION.fullmatch(statement) if hive_like else None
            if registration:
                name = registration[1].lower()
                # A separately supplied body describes this registered function.
                # An in-script macro is a different binding, and a change of
                # registered implementation makes a by-name body ambiguous.
                signatures = function_bindings.setdefault(name, set())
                signatures.add(statement)
                if name in supplied_macros and len(signatures) == 1:
                    macros[name] = supplied_macros[name]
                else:
                    macros.pop(name, None)
                continue
            setting = _SET.fullmatch(statement) if hive_like else None
            if setting and setting[1].lower().startswith(("hive.", "spark.", "dfs.", "mapred.", "mapreduce.")):
                continue
            if hive_like and _ADD.fullmatch(statement):
                continue
            node = _parse_at(normalized, start, end, reader, lines)
            if isinstance(node, exp.Query):
                supported = node.args.get("into") is None
            elif isinstance(node, exp.Insert):
                supported = isinstance(node.expression, exp.Query)
            elif isinstance(node, exp.Create) and node.kind.upper() in {"TABLE", "VIEW", "MATERIALIZED VIEW"}:
                if node.expression is None and node.kind.upper() == "TABLE":
                    continue  # Schema-only DDL does not consume data.
                supported = isinstance(node.expression, exp.Query)
            else:
                supported = False
            if supported:
                if hive_like:
                    _normalize_tables(node)
                    node, expanded = _expand_macros(node, macros, reader)
                    complete &= expanded
                    _normalize_bigint_cast(node, macros, function_bindings)
                complete &= _mark_template_paths(node)
                node.meta["pruning_export_task"] = task
                results.append(node)
            else:
                complete = False
        except (SqlglotError, RecursionError):
            complete = False
    return results, complete
