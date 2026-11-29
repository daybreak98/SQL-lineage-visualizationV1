"""Pure fail-closed preflight for A-08/A-09. Never executes or loads functions."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import re
from typing import Optional, Sequence


@dataclass(frozen=True)
class BindingReceipt:
    receipt_id: str
    sql_sha256: str
    dialect: str
    engine_id: str
    session_generation: str
    expires_at: int
    statement_index: int
    call_start: int
    call_end: int
    implementation_id: str
    implementation_version: str
    overload_signature: str


@dataclass(frozen=True)
class ReceiptRegistry:
    """Server-injected trust root. Never construct this from request data."""
    entries: tuple[BindingReceipt, ...]

    def lookup(self, receipt_id: Optional[str]) -> Optional[BindingReceipt]:
        found = [r for r in self.entries if receipt_id and r.receipt_id == receipt_id]
        return found[0] if len(found) == 1 else None


@dataclass(frozen=True)
class UdfRule:
    implementation_id: str
    implementation_version: str
    overload_signature: str
    argument_index: int
    argument_type: str
    output_type: str
    output_path: str
    argument_path: str


@dataclass(frozen=True)
class Invocation:
    statement_index: int
    call_start: int
    call_end: int
    implementation_id: str
    implementation_version: str
    overload_signature: str
    resolved_builtin_id: Optional[str] = None
    argument_count: int = 0


@dataclass(frozen=True)
class ReceiptContext:
    sql: str
    dialect: str
    engine_id: str
    session_generation: str
    now: int


@dataclass(frozen=True)
class Decision:
    status: str
    reason: str
    source_path: Optional[str] = None
    output_path: Optional[str] = None
    value: Optional[str] = None
    argument_spans: tuple[tuple[int, int], ...] = ()
    _call_binding: Optional[str] = None
    argument_index: Optional[int] = None
    source_segments: tuple[tuple[str, str | int], ...] = ()
    output_segments: tuple[tuple[str, str | int], ...] = ()


@dataclass(frozen=True)
class ConcatArgument:
    value: Optional[str]
    is_string_literal: bool
    start: int
    end: int
    has_implicit_conversion: bool = False


_MAX_PATH_LENGTH = 512
_MAX_ARRAY_INDEX = 2**31 - 1
def _call_binding(ctx: ReceiptContext, invocation: Invocation) -> str:
    parts = (sha256(ctx.sql.encode("utf-8")).hexdigest(), ctx.dialect, ctx.engine_id,
             ctx.session_generation, str(invocation.statement_index), str(invocation.call_start),
             str(invocation.call_end), invocation.implementation_id,
             invocation.implementation_version, invocation.overload_signature,
             str(invocation.argument_count))
    return sha256("\0".join(parts).encode("utf-8")).hexdigest()


def _invocation_binding(invocation: Invocation) -> str:
    parts = (str(invocation.statement_index), str(invocation.call_start), str(invocation.call_end),
             invocation.implementation_id, invocation.implementation_version,
             invocation.overload_signature, str(invocation.argument_count))
    return sha256("\0".join(parts).encode("utf-8")).hexdigest()


def _is_path(value: str) -> bool:
    return _typed_path(value) is not None


def _typed_path(value: str) -> Optional[tuple[tuple[str, str | int], ...]]:
    if len(value) > _MAX_PATH_LENGTH or not value.startswith("$"):
        return None
    # Tokenize each component so property names and array indices remain distinct.
    token = re.compile(r"\.[A-Za-z_][A-Za-z0-9_]*|\[(0|[1-9][0-9]{0,9})\]")
    segments: list[tuple[str, str | int]] = []
    pos = 1
    while pos < len(value):
        m = token.match(value, pos)
        if not m:
            return None
        if value[pos] == ".":
            segments.append(("key", value[pos + 1:m.end()]))
        else:
            n = int(m.group(1))
            if n > _MAX_ARRAY_INDEX:
                return None
            segments.append(("index", n))
        pos = m.end()
    return tuple(segments)


def verify_receipt(receipt: Optional[BindingReceipt], *, expected_id: Optional[str],
                   ctx: ReceiptContext, invocation: Invocation) -> Decision:
    """Check evidence against externally fixed server trust root and exact observed call."""
    if receipt is None or not expected_id:
        return Decision("OPAQUE", "no server-trusted receipt")
    if receipt.receipt_id != expected_id:
        return Decision("OPAQUE", "receipt is not in server trust root")
    if receipt.sql_sha256 != sha256(ctx.sql.encode("utf-8")).hexdigest():
        return Decision("OPAQUE", "SQL snapshot mismatch")
    if (receipt.dialect, receipt.engine_id, receipt.session_generation) != (
            ctx.dialect, ctx.engine_id, ctx.session_generation):
        return Decision("OPAQUE", "dialect, engine, or session generation mismatch")
    if ctx.now >= receipt.expires_at:
        return Decision("OPAQUE", "receipt expired")
    if (invocation.statement_index < 0 or invocation.call_start < 0
            or invocation.call_end <= invocation.call_start or invocation.call_end > len(ctx.sql)):
        return Decision("OPAQUE", "call source span is outside SQL snapshot")
    if (receipt.statement_index, receipt.call_start, receipt.call_end) != (
            invocation.statement_index, invocation.call_start, invocation.call_end):
        return Decision("OPAQUE", "call statement or source span mismatch")
    if (receipt.implementation_id, receipt.implementation_version,
            receipt.overload_signature) != (invocation.implementation_id,
            invocation.implementation_version, invocation.overload_signature):
        return Decision("OPAQUE", "implementation version or overload mismatch")
    return Decision("VERIFIED", "receipt matches observed call",
                    _call_binding=_call_binding(ctx, invocation))


def evaluate_udf_output_path(*, registry: ReceiptRegistry, receipt_id: Optional[str],
                             ctx: ReceiptContext, invocation: Invocation, output_path: str,
                             rules: Sequence[UdfRule]) -> Decision:
    """A-08: require a fresh, call-bound receipt and an exact immutable typed-path rule."""
    receipt = registry.lookup(receipt_id)
    proof = verify_receipt(receipt, expected_id=receipt_id, ctx=ctx,
                           invocation=invocation)
    if proof.status != "VERIFIED":
        return Decision("OPAQUE", proof.reason)
    if proof._call_binding != _call_binding(ctx, invocation):
        return Decision("OPAQUE", "receipt decision does not belong to this call/context")
    if not _is_path(output_path):
        return Decision("OPAQUE", "output is not a supported typed path")
    matches = [r for r in rules if (
        r.implementation_id == invocation.implementation_id
        and r.implementation_version == invocation.implementation_version
        and r.overload_signature == invocation.overload_signature
        and r.output_path == output_path and _is_path(r.argument_path)
        and 0 <= r.argument_index < invocation.argument_count and r.argument_type.lower() == "string"
        and r.output_type.lower() == "string")]
    if len(matches) != 1:
        return Decision("OPAQUE", "no unique allowlisted typed-path rule")
    rule = matches[0]
    source_segments = _typed_path(rule.argument_path)
    output_segments = _typed_path(output_path)
    return Decision("STRUCTURAL_ASSUMPTION", "verified immutable mapping; no value or row semantics inferred",
                    source_path=rule.argument_path, output_path=output_path,
                    argument_index=rule.argument_index, source_segments=source_segments or (),
                    output_segments=output_segments or ())


def _ordinary_sql_string(source: str, value: str) -> bool:
    # Only plain single-quoted characters: doubled quote and backslash escapes are rejected.
    m = re.fullmatch(r"'([^'\\\r\n]*)'", source)
    return bool(m and m.group(1) == value and len(value) <= _MAX_PATH_LENGTH)


def evaluate_concat_path(*, registry: ReceiptRegistry, receipt_id: Optional[str],
                         ctx: ReceiptContext, invocation: Invocation,
                         arguments: Sequence[ConcatArgument],
                         expected_builtin_id: str = "builtin:concat:v1") -> Decision:
    """A-09: require a call receipt and observed builtin identity before narrow literal fold."""
    receipt = registry.lookup(receipt_id)
    proof = verify_receipt(receipt, expected_id=receipt_id, ctx=ctx,
                           invocation=invocation)
    if proof.status != "VERIFIED":
        return Decision("OPAQUE", proof.reason)
    if proof._call_binding != _call_binding(ctx, invocation):
        return Decision("OPAQUE", "receipt decision does not belong to this call/context")
    if invocation.resolved_builtin_id != expected_builtin_id or invocation.implementation_id != expected_builtin_id:
        return Decision("OPAQUE", "CONCAT identity is unverified or shadowed")
    if not arguments or len(arguments) != invocation.argument_count:
        return Decision("OPAQUE", "CONCAT has no arguments")
    if any((not a.is_string_literal or a.value is None or a.has_implicit_conversion
            or a.start < 0 or a.end <= a.start or a.end > len(ctx.sql)
            or a.start < invocation.call_start or a.end > invocation.call_end
            or not _ordinary_sql_string(ctx.sql[a.start:a.end], a.value)) for a in arguments):
        return Decision("OPAQUE", "arguments are not source-verified plain non-NULL string literals")
    if any(left.end > right.start for left, right in zip(arguments, arguments[1:])):
        return Decision("OPAQUE", "argument source spans are not increasing and disjoint")
    folded = "".join(a.value for a in arguments if a.value is not None)
    if not _is_path(folded):
        return Decision("OPAQUE", "folded string is not a supported typed path")
    return Decision("STRUCTURAL_ASSUMPTION", "verified builtin constant fold; result has no fabricated source span",
                    output_path=folded, value=folded,
                    argument_spans=tuple((a.start, a.end) for a in arguments),
                    output_segments=_typed_path(folded) or ())
