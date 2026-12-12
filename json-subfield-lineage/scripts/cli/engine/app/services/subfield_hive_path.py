"""The proven subset of Apache Hive GET_JSON_OBJECT's written paths."""
from __future__ import annotations

import re

from sqlglot import exp


HIVE_LITERAL_GAP = "hive_json_path"
# Keep only the portion of one SQL literal that we can decode without
# assuming SQLGlot's generic JSONPath grammar or the rest of Hive's escapes.
_LITERAL_PREFIX = re.compile(r"""(?:[^'\\\r\n]|\\['"])*""")
_QUOTE_ESCAPE = re.compile(r"""\\(['"])""")
_KEY = re.compile(r"\.([A-Za-z0-9_:\- ]+)")
_SUBSCRIPT = re.compile(r"\[([0-9]{1,9}|\*)\]")


def written_path(raw):
    """Return (proven original selectors, is_exact) from a single SQL token."""
    if re.fullmatch(r'"\$[.\[\]a-zA-Z0-9_*\-]*"', raw):
        raw = "'" + raw[1:-1] + "'"
    if not raw.startswith("'$") or not raw.endswith("'"):
        return (), False
    body = raw[1:-1]
    decoded = _LITERAL_PREFIX.match(body)
    text = _QUOTE_ESCAPE.sub(r"\1", decoded[0])
    complete = decoded.end() == len(body)

    # Hive also accepts $.[0]. Its first segment starts from the root
    # array; subsequent dots still delimit named keys.
    pos = 2 if text.startswith("$.[") else 1
    selectors = []
    while pos < len(text):
        if key := _KEY.match(text, pos):
            tail = key.end()
            # Unknown escapes may extend this key. Native Hive also
            # includes ASCII whitespace in the key, not in the suffix.
            if (tail == len(text) and not complete
                    or tail < len(text) and text[tail] in "\t\f\v"):
                break
            selectors.append(("key", key[1]))
            pos = tail
        elif subscript := _SUBSCRIPT.match(text, pos):
            selector = subscript[1]
            selectors.append(("any_element", None) if selector == "*" else ("index", int(selector)))
            pos = subscript.end()
        else:
            # For example bracket-quoted keys or punctuation after the
            # actual key may be ignored by Hive. Do not guess the suffix.
            break
    return tuple(selectors), complete and pos == len(text)


def as_json_path(selectors):
    parts = [exp.JSONPathRoot()]
    for kind, value in selectors:
        if kind == "key":
            parts.append(exp.JSONPathKey(this=value))
        else:
            parts.append(exp.JSONPathSubscript(this=exp.JSONPathWildcard() if kind == "any_element" else value))
    return exp.JSONPath(expressions=parts)
