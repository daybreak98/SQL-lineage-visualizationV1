"""Literal paths supported by Spark's get_json_object, not general JSONPath."""
from __future__ import annotations

import re


SPARK_LITERAL_GAP = "spark_json_path"
_MODE_STABLE_PREFIX = re.compile(r"[^'\\\r\n]*")
_DECODED_PREFIX = re.compile(r"""(?:[^'\\\r\n]|\\['"])*""")
_PRESERVED_PREFIX = re.compile(r"(?:[^'\\\r\n]|\\[^\r\n])*")
_QUOTE_ESCAPE = re.compile(r"""\\(['"])""")
_SPACE = re.compile(r"[ \t\f\v]*")
_DOT_NAME = re.compile(r"[^.\[]+")
# '?' in quoted names was rejected in older Spark versions.
_QUOTED_NAME = re.compile(r"[^'?]+")
_INDEX = re.compile(r"\[(?:[ \t\f\v]*([0-9]{1,18})|(\*))\]")


def literal_text(raw, *, keep_sql_escapes=None):
    """Return the known text prefix from one original SQL string token."""
    if len(raw) < 2 or not raw.startswith("'") or not raw.endswith("'"):
        return "", False
    body = raw[1:-1]
    if keep_sql_escapes is None:
        # A running Spark session can interpret the same backslash token
        # differently. Stop before it; the scanner also drops any name
        # that hasn't ended before the stop.
        literal = _MODE_STABLE_PREFIX.match(body)
    elif keep_sql_escapes:
        literal = _PRESERVED_PREFIX.match(body)
    else:
        literal = _DECODED_PREFIX.match(body)
    text = _QUOTE_ESCAPE.sub(r"\1", literal[0]) if keep_sql_escapes is False else literal[0]
    return text, literal.end() == len(body)


def written_path(raw, *, keep_sql_escapes=None):
    if not raw.startswith("'$"):
        return (), False
    text, complete = literal_text(raw, keep_sql_escapes=keep_sql_escapes)
    pos = 1
    selectors = []
    while pos < len(text):
        # Object wildcards do not prove a named input key.
        if text.startswith((".*", "['*']"), pos):
            break
        if text[pos] == ".":
            name = _DOT_NAME.match(text, _SPACE.match(text, pos + 1).end())
            if not name or (name.end() == len(text) and not complete):
                break
            selectors.append(("key", name[0]))
            pos = name.end()
        elif text.startswith("['", pos):
            name = _QUOTED_NAME.match(text, _SPACE.match(text, pos + 2).end())
            if not name or not text.startswith("']", name.end()):
                break
            selectors.append(("key", name[0]))
            pos = name.end() + 2
        elif index := _INDEX.match(text, pos):
            selectors.append(("any_element", None) if index[2] else ("index", int(index[1])))
            pos = index.end()
        else:
            break
    return tuple(selectors), complete and pos == len(text)
