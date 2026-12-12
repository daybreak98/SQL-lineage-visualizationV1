"""Local reachability proofs for literal-tagged positional UNION ALL rows."""
from __future__ import annotations

import re

from sqlglot import exp


# Bare ASCII alphanumerics avoid punctuation, padding and Unicode
# equivalences being mistaken for distinct tags under a collation.
_TAG = re.compile(r"[A-Za-z0-9]+", re.ASCII)
_SIMPLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*", re.ASCII)


def simple_name(name):
    return bool(_SIMPLE_NAME.fullmatch(name))


def plain(node):
    while isinstance(node, (exp.Paren, exp.Alias)):
        node = node.this
    return node


def literal_tag(node):
    node = plain(node)
    return (node.this.casefold() if isinstance(node, exp.Literal)
            and node.is_string and node.meta.get("pruning_plain_text_literal")
            and _TAG.fullmatch(node.this) else None)


def conjunction(node):
    """Flatten AND, but never pull a predicate out of an OR or function."""
    node = plain(node)
    if isinstance(node, exp.And):
        yield from conjunction(node.this)
        yield from conjunction(node.expression)
    else:
        yield node


def literal_guard(node):
    node = plain(node)
    if not isinstance(node, exp.EQ):
        return None
    a, b = plain(node.this), plain(node.expression)
    if isinstance(b, exp.Column):
        a, b = b, a
    val = literal_tag(b)
    if (val is None or not isinstance(a, exp.Column) or len(a.parts) != 2
            or not simple_name(a.table) or not simple_name(a.name)):
        return None
    return a.table, a.name, val


def guards_in(node):
    return tuple(guard for term in conjunction(node) if (guard := literal_guard(term)) is not None)


def carries_guards(node):
    """Only comparisons whose guarded side can be a plain JSON string slot."""
    if isinstance(node, exp.Not):
        return isinstance(plain(node.this), exp.Is) and carries_guards(plain(node.this))
    if isinstance(node, exp.Is):
        return isinstance(plain(node.this), exp.Column) and isinstance(plain(node.expression), exp.Null)
    if isinstance(node, (exp.EQ, exp.NEQ)):
        a, b = plain(node.this), plain(node.expression)
        if isinstance(b, exp.Column):
            a, b = b, a
        return isinstance(a, exp.Column) and isinstance(b, exp.Literal) and b.is_string
    return False


def _branches(scope):
    query = scope.expression
    if isinstance(query, exp.Select):
        return (scope,)
    if (not isinstance(query, exp.Union) or query.args.get("distinct") is not False
            or any(query.args.get(k) for k in ("by_name", "kind", "side", "on", "order", "sort",
                                               "limit", "offset", "distribute", "cluster"))):
        return ()
    children = getattr(scope, "set_operation_scopes", getattr(scope, "union_scopes", ()))
    if len(children) != 2:
        return ()
    a, b = (_branches(child) for child in children)
    return (*a, *b) if a and b else ()


def known_scalar_projection(projection):
    # Equal AST list lengths are not equal SQL arities: e.g. inline()
    # can emit two slots. Admit only known single-output expressions here.
    expr = plain(projection)
    return not expr.is_star and type(expr) in (
        exp.Column, exp.Literal, exp.Null, exp.Boolean, exp.JSONExtractScalar,
    )


def guarded_union_slots(scope, value_name, constraints):
    """Resolve guard and value on the same row, never across relation aliases.

    Return the output slot and the excluded leaves only when every branch
    projects a plain text literal in the guard slot. This rules out common
    type coercion of a known literal by an unmodeled sibling branch.
    """
    if not isinstance(scope.expression, exp.Union):
        return None
    leaves = _branches(scope)
    if len(leaves) < 2:
        return None
    projections = [leaf.expression.selects for leaf in leaves]
    size = len(projections[0])
    if any(len(p) != size or not all(known_scalar_projection(e) for e in p) for p in projections):
        return None
    output_names = scope.outer_columns or [p.alias_or_name for p in projections[0]]
    if (len(output_names) != size or not all(simple_name(n) for n in output_names)
            or len({n.casefold() for n in output_names}) != size or value_name not in output_names):
        return None
    excluded = set()
    for key, expected in constraints:
        if output_names.count(key) != 1:
            continue
        slot = output_names.index(key)
        values = [literal_tag(items[slot]) for items in projections]
        if None not in values:
            excluded.update(id(leaf) for leaf, value in zip(leaves, values) if value != expected)
    if not excluded:
        return None
    return output_names.index(value_name), leaves, excluded
