"""Recognize a bounded unresolved namespace on a SQL read relation."""
from __future__ import annotations

import re

from sqlglot import exp


DYNAMIC_NAMESPACE = "pruning_dynamic_source_namespace"
_MARKERS = (chr(36) + "{", "#{", "{{", "{%", "{#", "<#", "</#", "<@", "</@", "[#", "[/#", "[@", "[/@", "[=")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)
_VALUE_SUBSTITUTION = re.compile(r"""(?:[$#]\{[^{}'";\r\n]+\}|\{\{[^{}'";\r\n]+\}\})""")


def symbolic_path_literal(value):
    """A quoted SQL value with substitutions, with no executable template directives."""
    rest = _VALUE_SUBSTITUTION.sub("", value)
    return rest != value and not any(marker in rest for marker in _MARKERS)


_FIELD = r"[A-Za-z_][A-Za-z0-9_]*"
_TEMPLATE_PART = re.compile(
    r"[A-Za-z0-9_]*(?:\$\{\s*" + _FIELD + r"\s*\}|\{\{\s*" + _FIELD
    + r"\s*\}\})[A-Za-z0-9_]*", re.ASCII,
)


def mark_table_templates(statement):
    """Return False if an unresolved Table is outside the scoped proof.

    A quoted, simple placeholder inside the namespace can select another
    table, but it is not an unknown query fragment. Its fixed unquoted table
    name still excludes differently named physical tables.
    """
    complete = True
    for table in statement.find_all(exp.Table):
        parts = table.parts
        if not any(isinstance(p, exp.Identifier) and any(m in p.name for m in _MARKERS)
                   for p in parts):
            continue
        if (not isinstance(table.parent, (exp.From, exp.Join)) or table.parent.this is not table
                or not 2 <= len(parts) <= 3 or not all(isinstance(p, exp.Identifier) for p in parts)
                or parts[-1].quoted or not _IDENTIFIER.fullmatch(parts[-1].name)
                or any(value for key, value in table.args.items()
                       if key not in {"this", "db", "catalog", "alias"})
                or (table.args.get("alias") is not None and (
                    not _IDENTIFIER.fullmatch(table.alias) or table.alias_column_names))):
            complete = False
            continue

        modeled = []
        for p in parts:
            if _IDENTIFIER.fullmatch(p.name):
                modeled.append(p.name.casefold())
            elif p.quoted and _TEMPLATE_PART.fullmatch(p.name):
                modeled.append(None)
            else:
                complete = False
                break
        else:
            table.meta[DYNAMIC_NAMESPACE] = tuple(modeled)
    return complete


def possibly_names_source(parts, target):
    # A omitted catalog/database means the current session namespace,
    # not that the named physical table can be ruled out.
    return all(a is None or a == b
               for a, b in zip(reversed(parts), reversed(target.split("."))))
