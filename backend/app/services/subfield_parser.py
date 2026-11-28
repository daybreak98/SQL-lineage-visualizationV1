"""Per-parse source provenance for the supported SQLGlot JSON path builder."""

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


def parse_one_slice(sql, dialect_name):
    if sqlglot.__version__ != "30.31.0" or dialect_name not in {"hive", "spark"}:
        return sqlglot.parse_one(sql, read=dialect_name)
    dialect = Dialect.get_or_raise(dialect_name)
    dialect.parser_class = _null_position_parser(dialect.parser_class)
    return sqlglot.parse_one(sql, read=dialect)


def parse_with_json_path_positions(sql, dialect_name):
    """Parse once, preserving verified original path literals before conversion.

    Only whole-input parsing uses this helper. Recovery and macro slices keep
    their JSON path behavior; parse_at rebases their NULL token independently.
    """
    if sqlglot.__version__ != "30.31.0" or dialect_name not in {"hive", "spark"}:
        return sqlglot.parse(sql, read=dialect_name)
    dialect = Dialect.get_or_raise(dialect_name)
    parser_type = dialect.parser_class
    original_builder = parser_type.FUNCTIONS.get("GET_JSON_OBJECT")
    if not callable(original_builder):
        return dialect.parse(sql)
    tokens = dialect.tokenize(sql)
    strings = {(t.start, t.end): t for t in tokens if t.token_type == TokenType.STRING}

    def build(args, dialect):
        literal = args[1] if len(args) > 1 else None
        result = original_builder(args, dialect=dialect)
        if (type(literal) is exp.Literal and literal.is_string
                and type(result.expression) is exp.JSONPath):
            start, end = literal.meta.get("start"), literal.meta.get("end")
            if (type(start) is int and type(end) is int and 0 <= start <= end < len(sql)):
                token = strings.get((start, end))
                if token is not None and token.text == literal.this:
                    # A private metadata key does not change ordinary evidence
                    # positions or claim positions for individual JSONPath keys.
                    result.expression.meta["json_path_position"] = {
                        "start": start, "end": end + 1,
                        "line": token.line, "column_end": token.col,
                    }
        return result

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
        FUNCTIONS = {**parser_type.FUNCTIONS, "GET_JSON_OBJECT": build}
        PRIMARY_PARSERS = {**null_parser.PRIMARY_PARSERS,
                           TokenType.TRUE: positioned_boolean(TokenType.TRUE, True),
                           TokenType.FALSE: positioned_boolean(TokenType.FALSE, False)}

    return PositionedParser(dialect=dialect).parse(tokens, sql)
