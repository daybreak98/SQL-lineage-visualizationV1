"""Request-local bridge for independently observed, approved function calls."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re
import time
from typing import Callable

from sqlglot import exp

from app.services.subfield_function_contract import (
    ConcatArgument, Invocation, ReceiptContext, ReceiptRegistry, UdfRule,
    evaluate_concat_path, evaluate_udf_output_path, verify_receipt,
)

MAX_BYTES = 4096
OUTPUT_BUILTIN = "builtin:get_json_object:v1"
CONCAT_BUILTIN = "builtin:concat:v1"
HIVE_DOTTED_ROOT_BUILD = "apache-hive:3.1.3"


@dataclass(frozen=True)
class ManagedRun:
    """Minted by authenticated server middleware, never request data."""
    task_id: str
    run_id: str
    session_id: str


@dataclass(frozen=True)
class BoundArgument:
    span: tuple[int, int]
    type_name: str
    implicit_conversion: bool


@dataclass(frozen=True)
class ObservedCall:
    invocation: Invocation
    arguments: tuple[BoundArgument, ...]
    return_type: str


@dataclass(frozen=True)
class LiveObservation:
    task: ManagedRun
    sql_sha256: str
    dialect: str
    collector_id: str
    engine_id: str
    engine_build: str
    session_generation: str
    calls: tuple[ObservedCall, ...]


@dataclass(frozen=True)
class Approval:
    task_id: str
    session_id: str
    collector_id: str
    engine_build: str
    receipt_id: str
    output_reader_receipt_id: str


@dataclass(frozen=True)
class FunctionAuthority:
    """Server-only pins and callback supplied by an independent session owner.

    with_current(run, sql_digest, dialect, decide) must hold a current,
    request-bound analyzed lease while calling decide exactly once, and return
    True only if still active/current at commit. It receives no SQL to execute.
    """
    approvals: tuple[Approval, ...]
    registry: ReceiptRegistry
    rules: tuple[UdfRule, ...]
    with_current: Callable


def consume_current(authority, managed, digest, dialect, consumer):
    """Evaluate only under the owner's current lease; no replay fallback."""
    called, resolved = 0, None

    def decide(live):
        nonlocal called, resolved
        called += 1
        if (called != 1 or type(live) is not LiveObservation or live.task != managed
                or live.sql_sha256 != digest or live.dialect != dialect or len(live.calls) > 32):
            return False
        resolved = consumer(live)
        return resolved is not None

    try:
        accepted = authority.with_current(managed, digest, dialect, decide)
    except Exception:
        return None  # Optional proof never changes old behavior on provider failure.
    return resolved if accepted is True and called == 1 else None


def verify_live_call(authority, approval, managed, live, ctx, observed, receipt_id, site):
    """Exact-call join shared by A08 and future A09 consumers.

    Must run inside the session owner's synchronous current lease.
    """
    if (type(live) is not LiveObservation or live.task != managed or type(observed) is not ObservedCall
            or approval.task_id != live.task.task_id or approval.session_id != live.task.session_id
            or (approval.collector_id, approval.engine_build) != (live.collector_id, live.engine_build)
            or (live.engine_id, live.session_generation, live.dialect) !=
               (ctx.engine_id, ctx.session_generation, ctx.dialect)
            or live.sql_sha256 != sha256(ctx.sql.encode("utf-8")).hexdigest()
            or receipt_id not in (approval.receipt_id, approval.output_reader_receipt_id)):
        return False
    sites = [v for v in live.calls if type(v) is ObservedCall and
             (v.invocation.statement_index, v.invocation.call_start, v.invocation.call_end) == site]
    if len(sites) != 1 or sites[0] is not observed:
        return False
    inv = observed.invocation
    if (type(inv) is not Invocation or site != (inv.statement_index, inv.call_start, inv.call_end)
            or not all((inv.implementation_id, inv.implementation_version, inv.overload_signature))
            or inv.argument_count != len(observed.arguments) or len(observed.arguments) > 16):
        return False
    prev = inv.call_start
    for argument in observed.arguments:
        if type(argument) is not BoundArgument or not argument.type_name:
            return False
        start, end = argument.span
        if not prev <= start < end < inv.call_end:
            return False
        prev = end
    return verify_receipt(authority.registry.lookup(receipt_id), expected_id=receipt_id,
                          ctx=ctx, invocation=inv).status == "VERIFIED"


def begin(request, body):
    """Accept a handle, not a config, observation, session ID, or rule."""
    handle = body.function_binding_receipt_id
    if (request is None or body.dialect not in {"spark", "hive"} or body.protected_outputs is not None
            or body.candidate_keys is not None or body.include_two_step_evidence
            or body.template_render_context is not None or len(body.sql) > 32768
            or type(handle) is not str or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", handle)):
        return None
    authority = getattr(request.app.state, "subfield_function_authority", None)
    managed = getattr(request.state, "subfield_managed_function_run", None)
    if (type(authority) is not FunctionAuthority or type(managed) is not ManagedRun
            or not all((managed.task_id, managed.run_id, managed.session_id))):
        return None
    choices = [p for p in authority.approvals if p.receipt_id == handle
               and (p.task_id, p.session_id) == (managed.task_id, managed.session_id)]
    if len(choices) != 1:
        return None
    pin, = choices
    pinned = authority.registry.lookup(handle)
    outer = authority.registry.lookup(pin.output_reader_receipt_id)
    digest = sha256(body.sql.encode("utf-8")).hexdigest()
    hive_reader = body.dialect == "hive"
    if (not pin.collector_id or not pin.engine_build or pinned is None or outer is None
            or (hive_reader and (pin.engine_build != HIVE_DOTTED_ROOT_BUILD
                                 or pinned.implementation_id != OUTPUT_BUILTIN
                                 or pin.receipt_id != pin.output_reader_receipt_id))
            or (not hive_reader and pin.receipt_id == pin.output_reader_receipt_id)
            or pinned.sql_sha256 != digest or outer.sql_sha256 != digest
            or pinned.dialect != body.dialect or outer.dialect != body.dialect
            or min(pinned.expires_at, outer.expires_at) <= time.time()):
        return None
    return Capture(authority, pin, managed, digest, body.sql, body.dialect)


def _span(position):
    return (position["start"], position["end"]) if position else None


def _full_call(a, node):
    pos = a.evidence(node)["position"]
    end = a.call_closer(pos["end"]) if pos else None
    return (pos["start"], end.end + 1) if end else None


class Capture:
    def __init__(self, authority, pin, managed, digest, sql, dialect):
        self.authority, self.pin, self.managed = authority, pin, managed
        self.digest, self.sql, self.dialect = digest, sql, dialect
        self.site, self.events = None, 0
        self.concat_site = None
        self.concat_count = 0
        pinned = authority.registry.lookup(pin.receipt_id)
        self.is_concat = pinned is not None and pinned.implementation_id == CONCAT_BUILTIN
        self.is_hive_root_array = dialect == "hive"

    def observe_concat(self, site):
        if self.is_concat:
            self.concat_count += 1
            self.concat_site = site if self.concat_count == 1 else None

    def observe(self, a, event):
        try:
            self._observe(a, event)
        except (KeyError, TypeError, ValueError, AttributeError):
            self.site = None

    def _observe(self, a, event):
        self.events += 1
        if self.events != 1:
            self.site = None
            return
        from app.services.subfield import path_tokens

        root = event["query"]
        if (event["statement"] != 1 or event["tree"] is not root or type(root) is not exp.Select
                or len(event["scope_ids"]) != 1 or len(root.selects) > 64):
            return
        scope, = event["scope_ids"]
        if scope.expression is not root or scope in a.open_scopes:
            return
        receipt = self.authority.registry.lookup(self.pin.receipt_id)
        outer_receipt = self.authority.registry.lookup(self.pin.output_reader_receipt_id)
        want = receipt.call_start, receipt.call_end
        candidates = []
        for slot, item in enumerate(root.selects, 1):
            outer = item.this if type(item) is exp.Alias else item
            if type(outer) not in (exp.JSONExtract, exp.JSONExtractScalar) or type(outer.this) is not exp.Anonymous:
                continue
            inner = outer.this
            if (len(inner.expressions) != 1 or type(inner.expressions[0]) is not exp.Column
                    or _full_call(a, inner) != want or not a.is_unqualified_builtin(outer, "get_json_object")):
                continue
            outer_span = _full_call(a, outer)
            path_pos = outer.expression.meta.get("json_path_position") if outer.expression else None
            tokens = path_tokens(outer.expression)
            if (outer_span != (outer_receipt.call_start, outer_receipt.call_end)
                    or not path_pos or not tokens):
                continue
            rows = [r for r in a.opaque_call_arguments
                    if (r["statement"], r["scope"], r["clause"], r["argument_slot"], r["role"]) ==
                       (1, event["scope_ids"][scope], "SELECT", 1, "VALUE")
                    and _span(r["call_span"]) == want
                    and r["source_binding_status"] == "SQL_NAMED_RELATION_COLUMN"
                    and not r["source"]["path_tokens"]]
            if len(rows) != 1:
                continue
            row, = rows
            port = [p for p in event["ports"][scope] if p["slot"] == slot]
            if len(port) == 1:
                candidates.append((row, tuple(tokens), path_pos, outer_span, port[0]))
        if len(candidates) == 1:
            self.site = candidates[0]

    def result(self, facts, *, replay_verified_path=None):
        site = (self.authority.registry.lookup(self.pin.receipt_id) if self.is_hive_root_array
                else self.concat_site if self.is_concat else self.site)
        if (site is None or facts["coverage"].get("parsed") is not True
                or facts["coverage"].get("partial") or facts["coverage"].get("sql_sha256") != self.digest
                or any(x["statement"] != 1 for x in facts["mappings"])
                or any(x["statement"] is None for x in facts["unknowns"])):
            return None
        consumer = self._project_concat if self.is_concat else self._project
        if self.is_hive_root_array:
            if replay_verified_path is None or any(tag in self.sql for tag in ("${", "{%", "{{")):
                return None

            def consumer(live):
                verified = self._verify_hive_dotted_root(live, site)
                if verified is None:
                    return None
                start, end = verified.path_span
                return replay_verified_path(verified), {
                    "engine_build": live.engine_build,
                    "json_path_position": {"start": start, "end": end},
                    "pruning_authorized": False,
                }

        elif self.is_concat and replay_verified_path is not None:
            from app.services.subfield import VerifiedConcatPath

            def consumer(live):
                block = self._project_concat(live)
                if block is None:
                    return None
                verified = VerifiedConcatPath(self.digest, self.concat_site,
                                             tuple((p["kind"], p["value"]) for p in block["path_typed"]))
                return replay_verified_path(verified), block

        return consume_current(self.authority, self.managed, self.digest, self.dialect, consumer)

    def _verify_hive_dotted_root(self, live, receipt):
        from app.services.subfield import VerifiedHiveRootPath
        from app.services.subfield_hive_path import written_path

        key = (receipt.statement_index, receipt.call_start, receipt.call_end)
        ctx = ReceiptContext(self.sql, self.dialect, live.engine_id, live.session_generation, int(time.time()))
        observed = next((call for call in live.calls if type(call) is ObservedCall
                         and (call.invocation.statement_index, call.invocation.call_start,
                              call.invocation.call_end) == key), None)
        if (not verify_live_call(self.authority, self.pin, self.managed, live, ctx,
                                 observed, receipt.receipt_id, key)
                or observed.invocation.implementation_id != OUTPUT_BUILTIN
                or observed.invocation.resolved_builtin_id != OUTPUT_BUILTIN
                or observed.return_type != "string" or len(observed.arguments) != 2
                or any(a.type_name != "string" or a.implicit_conversion is not False for a in observed.arguments)):
            return None
        start, end = observed.arguments[1].span
        raw = self.sql[start:end]
        if not re.fullmatch(r"'\$\.\[[0-9]{1,9}\](?:\.[A-Za-z_][A-Za-z0-9_]*|\[[0-9]{1,9}\])*'", raw):
            return None
        selectors, exact = written_path(raw)
        if exact:
            return VerifiedHiveRootPath(self.digest, key[0], key[1:], (start, end), selectors)
        return None

    def _project_concat(self, live):
        site = self.concat_site
        inner_key = (site.statement, *site.concat_span)
        outer_key = (site.statement, *site.extractor_span)
        ctx = ReceiptContext(self.sql, self.dialect, live.engine_id, live.session_generation, int(time.time()))

        def at(key):
            rows = [v for v in live.calls if type(v) is ObservedCall and
                    (v.invocation.statement_index, v.invocation.call_start, v.invocation.call_end) == key]
            return rows[0] if len(rows) == 1 else None

        inner, outer = at(inner_key), at(outer_key)
        if (not verify_live_call(self.authority, self.pin, self.managed, live, ctx, inner, self.pin.receipt_id, inner_key)
                or not verify_live_call(self.authority, self.pin, self.managed, live, ctx, outer,
                                        self.pin.output_reader_receipt_id, outer_key)
                or outer.invocation.implementation_id != OUTPUT_BUILTIN
                or outer.invocation.resolved_builtin_id != OUTPUT_BUILTIN
                or inner.return_type != "string" or outer.return_type != "string"
                or len(outer.arguments) != 2 or outer.arguments[1].span != site.concat_span
                or any(a.type_name != "string" or a.implicit_conversion is not False
                       for a in (*inner.arguments, *outer.arguments))
                or tuple(a.span for a in inner.arguments) != tuple(a.span for a in site.arguments)):
            return None
        proof = evaluate_concat_path(registry=self.authority.registry, receipt_id=self.pin.receipt_id,
                                     ctx=ctx, invocation=inner.invocation,
                                     arguments=tuple(ConcatArgument(a.value, True, *a.span) for a in site.arguments))
        if proof.status != "STRUCTURAL_ASSUMPTION" or not proof.output_segments:
            return None

        def span(pair):
            return {"start": pair[0], "end": pair[1]}

        body = {"version": "builtin-concat-path-evidence:1", "semantics": proof.status,
                "statement": site.statement, "path": proof.output_path,
                "path_typed": [{"kind": k, "value": v} for k, v in proof.output_segments],
                "concat_call_span": span(site.concat_span), "reader_span": span(site.extractor_span),
                "argument_spans": [span(arg) for arg in proof.argument_spans],
                "rowset_verified": False, "pruning_authorized": False}
        return body if len(json.dumps(body, ensure_ascii=True, separators=(",", ":"))) <= MAX_BYTES else None

    def _project(self, live):
        row, tokens, path_pos, outer_span, port = self.site
        inner_span = _span(row["call_span"])
        ctx = ReceiptContext(self.sql, self.dialect, live.engine_id, live.session_generation, int(time.time()))

        def at(span):
            hits = [v for v in live.calls if type(v) is ObservedCall and
                    (v.invocation.statement_index, v.invocation.call_start, v.invocation.call_end) == (1, *span)]
            return hits[0] if len(hits) == 1 else None

        inner, reader = at(inner_span), at(outer_span)
        if (not verify_live_call(self.authority, self.pin, self.managed, live, ctx, inner, self.pin.receipt_id, (1, *inner_span))
                or not verify_live_call(self.authority, self.pin, self.managed, live, ctx, reader,
                                        self.pin.output_reader_receipt_id, (1, *outer_span))
                or reader.invocation.resolved_builtin_id != OUTPUT_BUILTIN
                or reader.invocation.implementation_id != OUTPUT_BUILTIN
                or inner.return_type != "string" or reader.return_type != "string"):
            return None
        if (len(inner.arguments) != 1 or len(reader.arguments) != 2
                or inner.arguments[0].span != _span(row["argument_position"])
                or tuple(x.span for x in reader.arguments) != (inner_span, _span(path_pos))
                or any(x.type_name != "string" or x.implicit_conversion is not False
                       for x in (*inner.arguments, *reader.arguments))):
            return None
        start, end = _span(path_pos)
        literal = self.sql[start:end]
        if not re.fullmatch(r"'[^'\\\r\n]+'", literal):
            return None
        proof = evaluate_udf_output_path(registry=self.authority.registry, receipt_id=self.pin.receipt_id,
                                         ctx=ctx, invocation=inner.invocation, output_path=literal[1:-1],
                                         rules=self.authority.rules)
        if (proof.status != "STRUCTURAL_ASSUMPTION" or proof.output_segments != tokens
                or proof.argument_index != 0):
            return None
        body = {
            "version": "udf-output-path-evidence:1", "semantics": proof.status,
            "consumer": port, "call_span": row["call_span"], "reader_span": {"start": outer_span[0], "end": outer_span[1]},
            "output_path_position": path_pos, "argument_position": row["argument_position"], "argument_slot": 1,
            "output_path_tokens": [{"kind": k, "value": v} for k, v in proof.output_segments],
            "argument_path_tokens": [{"kind": k, "value": v} for k, v in proof.source_segments],
            "argument_source": row["source"], "value_equivalence_verified": False,
            "rowset_verified": False, "pruning_authorized": False,
        }
        return body if len(json.dumps(body, ensure_ascii=True, separators=(",", ":"))) <= MAX_BYTES else None
