"""Original SQL lexical template observation; does not replace or parse SQL."""
import re

from sqlglot.dialects import Dialect
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType as T

_IF = re.compile(r"{%[ \t]+if[ \t]+[A-Za-z_][A-Za-z_0-9]*[ \t]+%}")
_ELSE = re.compile(r"{%[ \t]+else[ \t]+%}")
_END = re.compile(r"{%[ \t]+endif[ \t]+%}")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_PATH = re.compile(r"\$(?:\.[A-Za-z_][A-Za-z_0-9]*|\[[0-9]+\])+", re.ASCII)
MAX_SCAN_CHARS = 16 * 1024
MAX_READS_PER_BRANCH = 16


def _pos(token):
    return {"start": token.start, "end": token.end + 1, "line": token.line,
            "column_end": token.col}


def _lexical_reads(sql, tokens):
    reads = []
    want = (T.VAR, T.L_PAREN, T.VAR, T.DOT, T.VAR, T.COMMA, T.STRING, T.R_PAREN)
    for i in range(len(tokens) - 7):
        if i and tokens[i - 1].token_type is T.DOT:
            continue
        call, lp, qual, dot, column, comma, literal, rp = tokens[i:i+8]
        if call.text.lower() != "get_json_object" or tuple(t.token_type for t in
                (call, lp, qual, dot, column, comma, literal, rp)) != want:
            continue
        text = lambda t: sql[t.start:t.end+1]
        if (text(call).lower() != "get_json_object" or not _IDENT.fullmatch(text(qual))
                or not _IDENT.fullmatch(text(column)) or len(literal.text) > 256
                or text(literal) != "'" + literal.text + "'" or not _PATH.fullmatch(literal.text)):
            continue
        if len(reads) == MAX_READS_PER_BRANCH:
            return reads, True
        reads.append({"path": literal.text, "qualifier_token": text(qual), "column_token": text(column),
                      "position": _pos(call), "json_path_position": _pos(literal)})
    return reads, False


def observe_unrendered_template(sql, dialect, *, include_token_bounds=False):
    """Report lexical candidates for an exact, full-script IF/ELSE. No AST facts."""
    if len(sql) > MAX_SCAN_CHARS or "{%" not in sql:
        return None
    try:
        tokens = Dialect.get_or_raise(dialect).tokenize(sql)
    except SqlglotError:
        return None  # Untrusted coordinates: keep the ordinary parse diagnostic.
    starts = [i for i,t in enumerate(tokens) if t.token_type is T.BLOCK_START and
              sql[t.start:t.end+1] == "{%"]
    if not starts:
        return None  # In a SQL string or comment, not a template token.
    observations = {"version": 1, "status": "RENDER_REQUIRED", "condition_evaluated": False,
                    "scope": "LEXICAL_ONLY", "binding_verified": False, "pruning_authorized": False,
                    "control_tags": [_pos(tokens[i]) for i in starts[:16]], "branches": []}
    # Only one block covering the entire input; no nested tags, interpolation,
    # whitespace trimming, expressions in the condition, or guessed endings.
    if len(starts) != 3 or starts[0] != 0 or "{{" in sql or "{#" in sql:
        return observations
    ends = []
    for i, pattern in zip(starts, (_IF, _ELSE, _END)):
        end = i + (3 if i == 0 else 2)
        if (end >= len(tokens) or tokens[end].token_type is not T.BLOCK_END
                or not pattern.fullmatch(sql[tokens[i].start:tokens[end].end+1])):
            return observations
        ends.append(end)
    if ends[-1] != len(tokens) - 1:
        return observations
    for label, lo, hi in zip(("IF","ELSE"), ends[:2], starts[1:]):
        branch = tokens[lo+1:hi]
        if not branch or branch[0].token_type is not T.SELECT:
            observations["branches"] = []
            return observations
        reads, capped = _lexical_reads(sql, branch)
        observations["branches"].append({"branch": label, "start": tokens[lo].end+1,
                                         "end": tokens[hi].start, "lexical_reads": reads,
                                         "read_limit_reached": capped})
        if include_token_bounds:
            observations["branches"][-1]["sql_token_span"] = [branch[0].start, branch[-1].end + 1]
    return observations
