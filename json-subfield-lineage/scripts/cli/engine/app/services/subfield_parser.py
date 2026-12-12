"""Per-parse source provenance for the supported SQLGlot JSON path builder."""
from __future__ import annotations

import re

import sqlglot
from sqlglot import exp
from sqlglot.dialects import Dialect
from sqlglot.tokens import TokenType


def _null_position_parser(parser_type):
    original = parser_type.PRIMARY_PARSERS[TokenType.NULL]

    def positioned_null(parser, token):
        node = original(parser, token)
        if token.token_type == TokenType.NULL and type(node) is exp.Null:
            # Private span: unrelated NULL facts retain their previous evidence.
            node.meta["null_token_position"] = {"start": token.start, "end": token.end + 1,
                                                "line": token.line, "column_end": token.col}
        return node

    class NullPositionParser(parser_type):
        PRIMARY_PARSERS = {**parser_type.PRIMARY_PARSERS, TokenType.NULL: positioned_null}

    return NullPositionParser


# Original text and parse shape are both required. Scope is exactly the
# Spark execution knob followed by one ordinary SELECT or analyzed INSERT.
_SHUFFLE_PREFIX = re.compile(
    r"\A[ \t\r\n]*(?i:SET)[ \t]+spark\.sql\.shuffle\.partitions[ \t]*=[ \t]*"
    r"[1-9][0-9]{0,8}[ \t]*;(?=[ \t\r\n]*(?i:SELECT|INSERT)\b)",
    re.ASCII,
)


def neutral_spark_prefix_ordinal(sql, dialect_name, statements):
    """Return only the ordinal of a proven neutral auxiliary command."""
    if (dialect_name != "spark" or len(statements) != 2
            or statements[0][0] != 1 or statements[1][0] != 2
            or statements[0][2] is not None or statements[1][2] is not None
            or type(statements[0][1]) is not exp.Set):
        return None
    body = statements[1][1]
    if type(body) is exp.Select:
        if body.args.get("into") is not None or any(w.args.get("udfs") for w in body.find_all(exp.With)):
            return None
    elif type(body) is not exp.Insert or not isinstance(body.args.get("expression"), exp.Query):
        return None
    prefix = _SHUFFLE_PREFIX.match(sql)
    # Spark substitution can occur inside quoted input, before ordinary parsing.
    if prefix and "${" not in sql[prefix.end():]:
        return 1


def _json_path_builder(original_builder, tokens, source_length):
    from app.services.subfield_template_relations import symbolic_path_literal
    strings = {(t.start, t.end): t for t in tokens if t.token_type == TokenType.STRING}

    def build(args, dialect):
        literal = args[1] if len(args) > 1 else None
        result = original_builder(args, dialect=dialect)
        if type(literal) is exp.Literal and literal.is_string and symbolic_path_literal(literal.this):
            result.set("expression", exp.Placeholder())
            return result
        if (type(literal) is exp.Literal and literal.is_string
                and type(result.expression) is exp.JSONPath):
            start, end = literal.meta.get("start"), literal.meta.get("end")
            if (type(start) is int and type(end) is int and 0 <= start <= end < source_length):
                token = strings.get((start, end))
                if token is not None and token.text == literal.this:
                    # A private metadata key does not change ordinary evidence
                    # positions or claim positions for individual JSONPath keys.
                    result.expression.meta["json_path_position"] = {
                        "start": start, "end": end + 1,
                        "line": token.line, "column_end": token.col,
                    }
        return result

    return build


def parse_one_slice(sql, dialect_name, *, original_recovery_slice=False):
    if sqlglot.__version__ != "30.31.0" or dialect_name not in {"hive", "spark"}:
        return sqlglot.parse_one(sql, read=dialect_name)
    dialect = Dialect.get_or_raise(dialect_name)
    parser_type = dialect.parser_class
    null_parser = _null_position_parser(parser_type)
    original = parser_type.FUNCTIONS.get("GET_JSON_OBJECT")
    if not original_recovery_slice or not callable(original):
        dialect.parser_class = null_parser
        return sqlglot.parse_one(sql, read=dialect)

    tokens = dialect.tokenize(sql)

    class PositionedSliceParser(null_parser):
        FUNCTIONS = {**parser_type.FUNCTIONS, "GET_JSON_OBJECT": _json_path_builder(original, tokens, len(sql))}

    # Existing slice parse, not a second AST parse or a search for a display path.
    result = PositionedSliceParser(dialect=dialect).parse(tokens, sql)
    if not result or result[0] is None:
        raise sqlglot.errors.ParseError(f"No expression was parsed from '{sql}'")
    return exp.Block(expressions=result) if len(result) > 1 else result[0]


def parse_with_json_path_positions(sql, dialect_name):
    """Parse once, preserving verified original path literals before conversion.

    Plain original Spark recovery slices also use the literal builder;
    macro and interpolated/mapped scripts keep their separate rules.
    """
    if sqlglot.__version__ != "30.31.0" or dialect_name not in {"hive", "spark"}:
        return sqlglot.parse(sql, read=dialect_name)
    dialect = Dialect.get_or_raise(dialect_name)
    parser_type = dialect.parser_class
    original_builder = parser_type.FUNCTIONS.get("GET_JSON_OBJECT")
    if not callable(original_builder):
        return dialect.parse(sql)
    tokens = dialect.tokenize(sql)
    def positioned_boolean(kind, value):
        original = parser_type.PRIMARY_PARSERS[kind]

        def parse(parser, token):
            node = original(parser, token)
            if token.token_type is kind and type(node) is exp.Boolean and node.this is value:
                # Private span; do not change legacy evidence or rendered facts.
                node.meta["boolean_token_position"] = {"start": token.start, "end": token.end + 1,
                                                       "line": token.line, "column_end": token.col}
            return node

        return parse

    null_parser = _null_position_parser(parser_type)

    class PositionedParser(null_parser):
        FUNCTIONS = {**parser_type.FUNCTIONS, "GET_JSON_OBJECT": _json_path_builder(original_builder, tokens, len(sql))}
        PRIMARY_PARSERS = {**null_parser.PRIMARY_PARSERS,
                           TokenType.TRUE: positioned_boolean(TokenType.TRUE, True),
                           TokenType.FALSE: positioned_boolean(TokenType.FALSE, False)}

    return PositionedParser(dialect=dialect).parse(tokens, sql)
