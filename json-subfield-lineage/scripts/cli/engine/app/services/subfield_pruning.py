"""Decide JSON deletion against the final result, not against all SQL mentions."""
from __future__ import annotations

from bisect import bisect_left
from collections.abc import Mapping
import json
import hashlib
import re

from app.services.subfield_hive_path import HIVE_LITERAL_GAP, written_path as hive_written_path
from app.services.subfield_result_demands import (
    CONDITIONAL_VIEW_GAP, JSON_REPARSE, JSON_TUPLE_ESCAPE_GAP, SPARK_QUOTED_VALUE_GAP,
    TEMP_VIEW_REBIND_GAP, collect_result_demands,
)
from app.services.subfield_result_parser import parse_result_statements
from app.services.subfield_spark_path import SPARK_LITERAL_GAP


_MEMBER = re.compile(r"\.([^\W]+)")
_INDEX = re.compile(r"\[(0|[1-9]\d*)\]")
_EXTENDED_INDEX = re.compile(r"(\.)?\[(-?(?:0|[1-9]\d*))\]")
_SINGLE_QUOTED = re.compile(r"\['((?:[^'\\]|\\['\\])*)'\]")
_OPAQUE_PATH_LITERAL = re.compile(r"\s*,\s*'(?P<path>\$[^'\\\r\n]+)'\s*\)")
_DECODER = json.JSONDecoder()
_REPARSE_PATH_MARKER = "::json"


def _decode_components(path, *, diagnose=False, selectors=False):
    if not isinstance(path, str) or not path.startswith("$") or not 1 < len(path) <= 1024:
        return None
    i, tokens = 1, []
    while i < len(path):
        if m := _MEMBER.match(path, i):
            tokens.append(("key", m[1]))
            i = m.end()
        elif m := _INDEX.match(path, i):
            tokens.append(("index", int(m[1])))
            i = m.end()
        elif selectors and path.startswith("[*]", i):
            tokens.append(("any_element", None))
            i += 3
        elif diagnose and (m := _EXTENDED_INDEX.match(path, i)):
            kind = "negative_index" if m[2].startswith("-") else "dotted_index"
            tokens.append((kind, m[2]))
            i = m.end()
        elif m := _SINGLE_QUOTED.match(path, i):
            tokens.append(("key", re.sub(r"\\(['\\])", r"\1", m[1])))
            i = m.end()
        elif path.startswith(_REPARSE_PATH_MARKER, i):
            tokens.append(JSON_REPARSE)
            i += len(_REPARSE_PATH_MARKER)
        elif path.startswith(("::split(", "::split_sql("), i):
            written = path.startswith("::split_sql(", i)
            try:
                separator, end = _DECODER.raw_decode(path, i + len("::split_sql(" if written else "::split("))
            except ValueError:
                return None
            index = _INDEX.match(path, end + 1)
            if (not isinstance(separator, str) or path[end:end + 1] != ")" or not index
                    or not path.startswith("::json", index.end())):
                return None
            tokens.append(("split_sql" if written else "split_part", (separator, int(index[1]))))
            i = index.end()
        elif path.startswith('["', i):
            try:
                key, end = _DECODER.raw_decode(path, i + 1)
            except ValueError:
                return None
            if path[end:end + 1] != "]":
                return None
            tokens.append(("key", key))
            i = end + 1
        else:
            return None
    # A parser hop itself is not a deletable member or array slot.
    return tuple(tokens) if tokens[-1] != JSON_REPARSE else None


def decode_candidate(path):
    """Return canonical typed JSONPath components; quoted dots are not separators."""
    return _decode_components(path)


def decode_selector(path):
    """Allow wildcards in read evidence, never as candidate deletion keys."""
    return _decode_components(path, selectors=True)


def array_prefix(tokens):
    """Return the concrete path up to the first wildcard, or None for an ordinary lookup."""
    for i, (kind, _) in enumerate(tokens):
        if kind == "any_element":
            # $.a::json[*] still identifies the $.a input, not a parser step.
            while i and tokens[i - 1][0] not in {"key", "index"}:
                i -= 1
            return tokens[:i]
    return None


def opaque_path_sites(sql, dialect, facts):
    """Collect written json_path arguments bound to a source column, without assuming function behavior."""
    coverage = facts.get("coverage", {})
    if (coverage.get("parsed") is not True or coverage.get("dialect") != dialect
            or coverage.get("sql_sha256") != hashlib.sha256(sql.encode("utf-8")).hexdigest()):
        return []
    sites = []
    for argument in facts.get("opaque_call_arguments", []):
        source = argument["source"]
        callee = argument["callee"]
        if (callee.rsplit(".", 1)[-1] != "json_path" or argument["argument_slot"] != 1
                or argument["source_binding_status"] != "SQL_NAMED_RELATION_COLUMN" or source["path"] != "$"):
            continue
        call = argument["call_span"]
        field = argument["argument_position"]
        match = _OPAQUE_PATH_LITERAL.fullmatch(sql, field["end"], call["end"])
        if not match or _decode_components(match["path"], diagnose=True) is None:
            continue
        sites.append({"source": source["source"], "column": source["column"], "path": match["path"],
                      "function": callee, "statement": argument["statement"], "scope": argument["scope"],
                      "role": argument["clause"], "line": call["line"], "start": call["start"], "end": call["end"],
                      "function_start": argument["leaf_position"]["start"],
                      "literal_start": match.start("path") - 1, "literal_end": match.end("path") + 1,
                      "sql": sql[call["start"]:call["end"]], "raw_column": sql[field["start"]:field["end"]]})
    return sites


def _candidate_tokens(path, hive):
    if hive and isinstance(path, str) and path.startswith("$.[") and len(path) <= 1024:
        # The Hive literal reader already verifies a *leading* dot followed by
        # a nonnegative subscript. Preserve the submitted text on the result.
        parts, exact = hive_written_path("'" + path + "'")
        canonical = decode_candidate("$" + path[2:])
        if exact and canonical == parts:
            return canonical
    return decode_candidate(path)


def _invalid_path_reason(path):
    parts = _decode_components(path, diagnose=True) or ()
    if any(kind == "negative_index" for kind, _ in parts):
        return ("该路径含负数数组下标。请提供执行引擎对该取键函数的负下标语义及实际数组形态，"
                "或按业务确认的非负位置单独评审。", "NEGATIVE_ARRAY_INDEX_UNVERIFIED")
    if any(kind == "dotted_index" for kind, _ in parts):
        return ("当前方言未验证该位置的点号加方括号写法。请保留原 SQL，"
                "核实意图后将规范的非负数组位置作为单独候选。", "DOTTED_ARRAY_INDEX_UNVERIFIED")
    return "无法识别这条 JSON 路径，请使用具体的键名或数组下标。", "INVALID_CANDIDATE_PATH"


def render_path(tokens):
    pieces = ["$"]
    for kind, value in tokens:
        if kind == "key":
            if re.fullmatch(r"[^\W]+", value):
                pieces.append("." + value)
            else:
                pieces.append("[" + json.dumps(value, ensure_ascii=False) + "]")
        elif kind == "index":
            pieces.append(f"[{value}]")
        elif kind in {"split_part","split_sql"}:
            separator, index = value
            operation="split_sql" if kind=="split_sql" else "split"
            pieces.append(f"::{operation}({json.dumps(separator, ensure_ascii=False)})[{index}]")
        elif kind == "dynamic_split":
            pieces.append("::split(?)")
        elif kind == "any_element":
            pieces.append("[*]")
        elif (kind, value) == JSON_REPARSE:
            pieces.append(_REPARSE_PATH_MARKER)
        else:
            return None
    return "".join(pieces)


def _component_matches(a, b):
    return a == b or {a[0], b[0]} == {"index", "any_element"}


def _interferes(candidate, observed):
    """Do paths overlap or can deleting an array entry shift the read index?"""
    for i, (left, right) in enumerate(zip(candidate, observed)):
        if _component_matches(left, right):
            continue
        return (i + 1 == len(candidate) and left[0] == right[0] == "index"
                and left[1] < right[1])
    return True


def _without_reparse(path):
    return tuple(component for component in path if component != JSON_REPARSE)


def _crosses_reparse_boundary(candidate, observed):
    # A different representation can still access the same property. Compare
    # the selectors (including index shift), not just the shared carrier.
    for left, right in zip(candidate, observed):
        if not _component_matches(left, right):
            if {left[0],right[0]} & {"split_part","split_sql","dynamic_split"}:
                # Distinct decoders or a physical child may overlap in the same carrier.
                return True
            return (JSON_REPARSE in (left, right)
                    and _interferes(_without_reparse(candidate), _without_reparse(observed)))
    return False


def _overlaps_hive_member_projection(candidate, carrier, *, reparsed_first_kind=None, wildcard_result_gap=False):
    wildcard = flattened = False
    for i, (physical, selector) in enumerate(zip(candidate, carrier)):
        if _component_matches(physical, selector):
            if selector[0] == "any_element":
                wildcard = True
            elif selector[0] == "key" and wildcard:
                flattened = True
            elif selector[0] == "index" and flattened:
                # The combined list has now supplied a single item. An
                # ordinary fixed index below it belongs to that item again.
                wildcard = flattened = False
            continue
        implicit_member = i > 0 and physical[0] == "index" and selector[0] == "key"
        # After a wildcard and named projection Hive appends singleton
        # values and flattens list values. Its next output index can select
        # either a different physical index or an original scalar/object.
        # A second wildcard also ranges over the projected list. A terminal
        # selector can return a complete encoded value before any decoding.
        encoded_value = ((wildcard_result_gap or i + 1 == len(carrier))
                         and physical[0] in {"parse", "split_part", "split_sql"})
        reindexed = (flattened and selector[0] in {"index", "any_element"}
                     and (physical[0] in {"key", "index"} or encoded_value))
        if not (implicit_member or reindexed):
            return False
        # Hive can project this member out of each object in an array,
        # omitting missing values and flattening lists. A downstream index
        # in the reparsed result is not an index of the original members.
        carrier_suffix = carrier[i:]
        if (reparsed_first_kind == "key"
                and not any(kind in {"index", "any_element"} for kind, _ in carrier_suffix)):
            # Without an intervening array selection the implicit projection
            # is still an array; the outer named-root lookup cannot read it.
            return False
        original_keys = (value for kind, value in candidate[i:] if kind == "key")
        projected_keys = (value for kind, value in carrier_suffix if kind == "key")
        return all(a == b for a, b in zip(original_keys, projected_keys))
    return False


def _reparse_segments(path):
    start = 0
    for end, component in enumerate(path):
        if component != JSON_REPARSE:
            continue
        following_kind = path[end + 1][0] if end + 1 < len(path) else None
        yield path[start:end], following_kind
        start = end + 1
    yield path[start:], None


def _overlaps_hive_projection(candidate, read):
    observed = read["path"]
    wildcard_result_gap = read.get("reason") in {"wildcard_result_shape", HIVE_LITERAL_GAP}
    if JSON_REPARSE not in observed:
        return read.get("hive_member_lookup", False) and _overlaps_hive_member_projection(
            candidate, observed, wildcard_result_gap=wildcard_result_gap,
        )
    candidate_boundaries = (i for i, component in enumerate(candidate) if component == JSON_REPARSE)
    physical_start = 0
    physical_end = next(candidate_boundaries, len(candidate))
    for carrier, next_kind in _reparse_segments(observed):
        physical = candidate[physical_start:physical_end]
        # Preserve a candidate decoder immediately after the final input.
        # The selected singleton may itself be the string being decoded.
        terminal_gap = wildcard_result_gap and next_kind is None
        projection_input = ((*physical, JSON_REPARSE)
                            if next_kind is None and physical_end < len(candidate) else physical)
        if _overlaps_hive_member_projection(projection_input, carrier, reparsed_first_kind=next_kind,
                                            wildcard_result_gap=terminal_gap):
            return True
        # Advance only across identical selectors in this representation.
        # An explicit candidate parse must align; an ordinary candidate may
        # continue into the same native object after Hive serializes its value.
        if next_kind is None or physical[:len(carrier)] != carrier:
            break
        physical_start += len(carrier)
        if physical_start == physical_end:
            if physical_end == len(candidate):
                break
            physical_start += 1
            physical_end = next(candidate_boundaries, len(candidate))
        elif not physical_start:
            # Do not skip an initial parse without a matched physical prefix.
            break
    return False


def _same_name(left, right):
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    left = left.replace(chr(96), "").replace('"', "")
    right = right.replace(chr(96), "").replace('"', "")
    return left.casefold() == right.casefold()


def _known_paths(inventories, source, column):
    for table, cols in inventories.items():
        if _same_name(table, source):
            for name, paths in cols.items():
                if _same_name(name, column):
                    yield from paths


def _has_inventory(inventories, source, column):
    return any(_same_name(table, source) and any(_same_name(name, column) for name in cols)
               for table, cols in inventories.items())


_INCOMPLETE_REASON = "没有完整追清最终结果的来源，不能确认可剪。"


_GAP_FROM_EVIDENCE = {
    "dynamic_json_key": "DYNAMIC_PATH",
    "opaque_star_argument": "OPAQUE_STAR_ARGUMENT",
    "wildcard_result_shape": "JSON_SHAPE_UNVERIFIED",
    "json_text_coercion": "JSON_SHAPE_UNVERIFIED",
    "json_conversion": "JSON_SHAPE_UNVERIFIED",
    "unresolved_source_namespace": "SOURCE_BINDING_UNRESOLVED",
    "unqualified_source": "SOURCE_BINDING_UNRESOLVED",
    "unverified_table_column_order": "SOURCE_BINDING_UNRESOLVED",
    "unresolved_result_column": "SOURCE_BINDING_UNRESOLVED",
    "source_not_bound_in_result": "SOURCE_BINDING_UNRESOLVED",
    "ambiguous_relation_scope": "SOURCE_BINDING_UNRESOLVED",
    "unbound_output_slot": "OUTPUT_SLOT_UNRESOLVED",
    "unsupported_output_statement": "OUTPUT_STATEMENT_UNSUPPORTED",
    "unbound_generator_argument_query": "SUBQUERY_SOURCE_UNRESOLVED",
    CONDITIONAL_VIEW_GAP: "ACTIVE_VIEW_DEFINITION_UNVERIFIED",
    TEMP_VIEW_REBIND_GAP: "TEMP_VIEW_BINDING_UNVERIFIED",
    SPARK_QUOTED_VALUE_GAP: "SESSION_SETTING_UNVERIFIED",
    JSON_TUPLE_ESCAPE_GAP: "PATH_LITERAL_UNVERIFIED",
    HIVE_LITERAL_GAP: "PATH_LITERAL_UNVERIFIED",
    SPARK_LITERAL_GAP: "PATH_LITERAL_UNVERIFIED",
}


def _evidence_gap_codes(gaps, opaque):
    codes = {_GAP_FROM_EVIDENCE[reason] for row in gaps
             if (reason := row.get("reason")) in _GAP_FROM_EVIDENCE}
    if any(row["path"] in opaque for row in gaps):
        codes.add("WHOLE_UDF_UNRESOLVED")
    return sorted(codes) if codes else ["SQL_VALUE_DEPENDENCY_UNVERIFIED"]


def _index_by_root_key(demands):
    """Index only disjoint named roots. Whole values and arrays need a full scan."""
    index = {}
    for lane in ("reads", "gaps"):
        for row in demands[lane]:
            path = row["path"]
            if not path or path[0][0] != "key":
                return None
            if path[0] not in index:
                index[path[0]] = {"reads": [], "gaps": []}
            index[path[0]][lane].append(row)
    return index


def _candidate_decision(path, demands, parsed, *, hive=False, incomplete_reason=_INCOMPLETE_REASON,
                        has_unresolved_settings=False, udf_reads=(), root_index=None):
    candidate = _candidate_tokens(path, hive)
    if candidate is None:
        reason, gap = _invalid_path_reason(path)
        return "UNKNOWN", reason, [], [gap]
    if root_index is not None and candidate[0][0] == "key":
        demands = {**demands, **root_index.get(candidate[0], {"reads": (), "gaps": ()})}
    presence = [r for r in demands["reads"] if candidate and r.get("root_null_test")]
    reads = [r for r in demands["reads"] if _interferes(candidate, r["path"])
             and not (candidate and r.get("root_null_test"))]
    if reads:
        reason = ("最终结果或决定结果的条件读取了整段 JSON，不能只保留其中几个键。"
                  if any(not r["path"] for r in reads)
                  else "这个路径会影响最终返回的值，或影响哪些记录进入最终结果。")
        return "KEEP", reason, reads, []
    # A declaration supports its exact path and parents, not siblings or an
    # inference of completeness. Existing opaque gaps remain for all other paths.
    provided = [r for r in udf_reads if r["path"][:len(candidate)] == candidate]
    if provided:
        return "KEEP", "按用户提供的 UDF 字段说明保留；未核验线上函数实现。", provided, []
    if JSON_REPARSE not in candidate:
        # Preserve historical KEEP for an ordinary path that matches the
        # reparsed read if its carrier is a native object, without publishing
        # that flattened spelling as the engine's read or an automatic item.
        overlaps = [r for r in demands["reads"] if JSON_REPARSE in r["path"]
                    and _interferes(candidate, _without_reparse(r["path"]))]
        if overlaps:
            return "KEEP", "普通路径可能对应再次解析后读取的成员，不能确认可剪。", overlaps, []
    uncertain_shape = [r for r in demands["reads"] if _crosses_reparse_boundary(candidate, r["path"])]
    if uncertain_shape:
        return "UNKNOWN", "无法确认普通对象路径与再次解析路径是否指向同一成员。", uncertain_shape, ["JSON_SHAPE_UNVERIFIED"]
    gaps = [r for r in demands["gaps"] if _interferes(candidate, r["path"])
            or _crosses_reparse_boundary(candidate, r["path"])]
    if gaps:
        # A merely overlapping path (parent, shifted index or an uncertain
        # reparse) does not establish the candidate's actual argument site.
        opaque = demands.get("opaque_inputs", {})
        codes = _evidence_gap_codes(gaps, opaque)
        site = opaque.get(candidate)
        if site is not None and any(r["path"] == candidate for r in gaps):
            name, line, argument = site
            reason = (f"在原 SQL 第 {line} 行，{name} 的第 {argument} 个实参能追到这条 JSON 路径；"
                      "缺少同版本函数怎样使用该参数的说明，不能确认可剪。")
            return "UNKNOWN", reason, gaps, codes
        if any(gap.get("reason") == CONDITIONAL_VIEW_GAP for gap in gaps):
            return "UNKNOWN", "这条 SQL 可能沿用已有视图；不知道当时生效的视图定义，不能确认可剪。", gaps, codes
        if any(gap.get("reason") == TEMP_VIEW_REBIND_GAP for gap in gaps):
            return "UNKNOWN", "Spark 临时视图的读取时机或名称大小写可能让它读取不同的定义，不能确认可剪。", gaps, codes
        if any(gap.get("reason") == SPARK_QUOTED_VALUE_GAP for gap in gaps):
            return "UNKNOWN", "Spark 的双引号可能引用列，而非普通字符串；未确认会话设置，不能确认可剪。", gaps, codes
        if any(gap.get("reason") == JSON_TUPLE_ESCAPE_GAP for gap in gaps):
            return "UNKNOWN", "Spark 可能保留或去掉键名里的反斜杠，两种键名都不能确认可剪。", gaps, codes
        for code, engine in ((HIVE_LITERAL_GAP, "Hive"), (SPARK_LITERAL_GAP, "Spark")):
            if any(gap.get("reason") == code for gap in gaps):
                return "UNKNOWN", f"{engine} 路径有一部分无法精确定位；这段 JSON 仍可能影响结果，不能确认可剪。", gaps, codes
        return "UNKNOWN", "这个路径可能被尚未解析清楚的 SQL 或函数使用，不能确认可剪。", gaps, codes
    if hive:
        projected = [r for r in (*demands["reads"], *demands["gaps"])
                     if _overlaps_hive_projection(candidate, r)]
        if projected:
            return "UNKNOWN", "该路径可能为 Hive 数组的隐式成员投影提供值，无法确认可剪。", projected, ["JSON_SHAPE_UNVERIFIED"]
    if not parsed or not demands["complete"]:
        missing = "SESSION_SETTING_UNVERIFIED" if has_unresolved_settings else "ANALYSIS_INCOMPLETE"
        return "UNKNOWN", incomplete_reason, [], [missing]
    if presence:
        return "PRUNE", "SQL 会检查这列是否为 NULL，但不用这个键。只删键并保留外层 JSON，不影响结果。", presence, []
    return "PRUNE", "沿最终结果往回追，没有发现该路径会影响返回值或返回的记录。", [], []


def _detail(record):
    return {"path": render_path(record["path"]), "line": record.get("line"),
            "reason": record.get("reason")}


def _column_evidence(demands, source, column, facts, single_root):
    """Summarize whole-value consumption without creating a fictitious key."""
    rows = []
    raw_outputs = []
    if single_root and facts:
        for mapping in facts.get("mappings", []):
            inputs = mapping.get("inputs", [])
            if (mapping.get("root") and mapping.get("kind") == "WHOLE_RAW" and len(inputs) == 1
                    and inputs[0].get("path") == "$" and _same_name(inputs[0].get("source"), source)
                    and _same_name(inputs[0].get("column"), column)):
                raw_outputs.append(mapping)
    for read in demands["reads"]:
        if read["path"]:
            continue
        line = read.get("line")
        passes = [m for m in raw_outputs if line is not None
                  and (m.get("position") or {}).get("line") == line]
        if read.get("root_null_test"):
            rows.append(dict(_detail(read), kind="ROOT_NULL_TEST", status=None))
        elif read["reason"] == "final_projection" and passes:
            for m in passes:
                rows.append(dict(_detail(read), kind="WHOLE_OUTPUT", status="KEEP",
                                 statement=m.get("statement"), slot=m.get("slot"),
                                 position=m.get("position")))
        else:
            rows.append(dict(_detail(read), kind="WHOLE_VALUE_READ", status="KEEP"))
    for gap in demands["gaps"]:
        if not gap["path"]:
            rows.append(dict(_detail(gap), kind="ROOT_GAP", status="UNKNOWN"))
    # Positive, localized function-argument facts can exist even when the
    # result query doesn't demand the corresponding expression.
    for arg in facts.get("opaque_call_arguments", []):
        src = arg.get("source") or {}
        if (arg.get("source_binding_status") == "SQL_NAMED_RELATION_COLUMN"
                and src.get("path") == "$" and _same_name(src.get("source"), source)
                and _same_name(src.get("column"), column)):
            pos = arg.get("argument_position") or {}
            rows.append({"kind": "OPAQUE_ARGUMENT", "status": None, "path": "$",
                         "reason": "sql_local_function_argument", "line": pos.get("line"),
                         "statement": arg.get("statement"), "argument": arg.get("argument_slot"),
                         "function": arg.get("callee"), "position": pos})
    return rows


# Use the existing PruningTarget request envelope for added automatic paths.
# Do not truncate paths that the old default collector already returned.
_MAX_AUTO_PRUNING_PATHS = 5_000


def _supplemental_tokens(demands, uses, selector_inputs, source, column):
    # Preserve reparse and split carriers first, even at the discovery limit.
    for read in demands["reads"]:
        path = read["path"]
        for index, part in enumerate(path):
            if not index or (part != JSON_REPARSE and part[0] not in {"split_part","split_sql","dynamic_split"}):
                continue
            yield path[:index]
    for read in demands["reads"]:
        if prefix := array_prefix(read["path"]):
            yield prefix
    for rows, field in ((uses, "path"), (selector_inputs, "selector_path")):
        for use in rows:
            selector = use.get(field)
            if (isinstance(selector, str) and "[*]" in selector
                    and not use.get("binding_status") and not use.get("macro")
                    and _same_name(use.get("source"), source) and _same_name(use.get("column"), column)
                    and (prefix := array_prefix(decode_selector(selector) or ()))):
                yield prefix
    # Bound arguments remain gaps. Neither a wrapper nor a reparsed array
    # establishes what a function consumes from its input.
    for gap in demands["gaps"]:
        path = gap["path"]
        if path not in demands["opaque_paths"]:
            continue
        for i, (kind, _) in enumerate(path):
            if kind in {"parse", "split_part", "split_sql", "dynamic_split"}:
                yield path[:i]
                break
        prefix = array_prefix(path)
        yield path if prefix is None else prefix

    # A partial literal or dynamic selector still identifies its concrete
    # input. Restore only the known prefixes, preserving the original gap.
    for gap in demands["gaps"]:
        if gap.get("reason") not in {HIVE_LITERAL_GAP, SPARK_LITERAL_GAP, "dynamic_json_key"}:
            continue
        path = gap["path"]
        for i, part in enumerate(path):
            if i and (part == JSON_REPARSE or part[0] in {"split_part", "split_sql", "dynamic_split"}):
                yield path[:i]
        prefix = array_prefix(path)
        concrete = path if prefix is None else prefix
        if concrete:
            yield concrete


def _key_inventory(schemas, inventories, source, column, hive=False):
    declarations = [paths for table, columns in inventories.items()
                    if _same_name(table, source) and isinstance(columns, Mapping)
                    for name, paths in columns.items() if _same_name(name, column)]
    paths = [path for items in declarations if isinstance(items, (list, tuple))
             for path in items if isinstance(path, str)]
    if not declarations:
        return paths, None, "未提供这个 JSON 列的键目录", False
    same_table = [spec for name, spec in schemas.items() if _same_name(name, source)]
    if len(declarations) != 1 or len(same_table) != 1:
        return paths, None, "无法唯一核对这个 JSON 列的键目录及其来源", True
    spec = same_table[0]
    if not isinstance(spec, Mapping) or spec.get("complete") is not True:
        return paths, None, "这个 JSON 列的键目录未声明完整", True
    if not all(isinstance(spec.get(field), str) and spec[field].strip() for field in ("version", "evidence")):
        return paths, None, "这个 JSON 列的键目录缺少版本或来源", True
    columns = spec.get("columns")
    if not isinstance(columns, (list, tuple)) or not any(_same_name(name, column) for name in columns):
        return paths, None, "完整列目录没有列出待查的 JSON 列", True
    catalog = declarations[0]
    typed = [_candidate_tokens(path, hive) for path in paths]
    if not isinstance(catalog, (list, tuple)) or len(paths) != len(catalog) or any(p is None for p in typed):
        return paths, None, "这个 JSON 列的键目录含无法识别的路径", True
    return paths, sorted(set(typed)), None, True


def _catalog_contains(catalog, candidate):
    # A listed subfield is also evidence of its typed parent. In a sorted
    # catalog, these descendants are adjacent; no need to expand every prefix.
    first = bisect_left(catalog, candidate)
    return first < len(catalog) and catalog[first][:len(candidate)] == candidate


def assess_pruning(sql, dialect, targets, schemas: Mapping, inventories: Mapping, uses, *, udf_sql=None,
                    require_complete_key_inventory=False, udf_field_usage=(), source_facts=None,
                    written_path_sites=()):
    unresolved_settings = []
    parsed_statements, complete = parse_result_statements(
        sql, dialect, udf_sql=udf_sql, unresolved_settings=unresolved_settings,
    )
    incomplete_reason = _INCOMPLETE_REASON
    if unresolved_settings:
        locations = "；".join(f"第 {line} 行 {key}" for line, key in unresolved_settings)
        incomplete_reason = f"没有完整追清最终结果的来源。其中，以下 SET 配置对剪枝的影响无法核实：{locations}。不能确认可剪。"
    rows, summaries = [], []
    hive = dialect.lower() == "hive"
    facts = source_facts or {}
    coverage = facts.get("coverage", {})
    if (coverage.get("parsed") is not True or coverage.get("dialect") != dialect
            or coverage.get("sql_sha256") != hashlib.sha256(sql.encode("utf-8")).hexdigest()):
        facts = {}
    udf_paths = {}
    for item in udf_field_usage:
        if paths := [tokens for path in item["paths"] if (tokens := decode_candidate(path)) is not None]:
            identity = item["name"].strip().casefold(), item["field"].strip().casefold()
            udf_paths.setdefault(identity, {}).update(dict.fromkeys(paths))
    for target in targets:
        source, column = target["source"], target["column"]
        written_paths = {}
        for site in written_path_sites:
            if _same_name(site["source"], source) and _same_name(site["column"], column):
                written_paths.setdefault(site["path"], []).append(site)
        demands = collect_result_demands(parsed_statements, source, column, source_schemas=schemas,
                                         script_complete=complete, spark=dialect.lower() == "spark",
                                         udf_fields=udf_paths)
        first_sites = {}
        for function, field, line, _ in demands["udf_field_sites"]:
            identity = function, field
            first_sites[identity] = min(line, first_sites.get(identity, line))
        first_lines = {}
        for identity, line in first_sites.items():
            for path in udf_paths[identity]:
                first_lines[path] = min(line, first_lines.get(path, line))
        udf_reads = [{"path": path, "line": line, "reason": "user_udf_field_usage"}
                     for path, line in sorted(first_lines.items(), key=lambda item: (item[1], item[0]))]
        candidates = target.get("paths")
        explicit = candidates is not None
        # The supplied path scope and verified full inventory are independent.
        _, catalog, missing_inventory, _ = _key_inventory(schemas, inventories, source, column, hive=hive)
        inventory_complete = catalog is not None
        has_candidate_list = explicit or _has_inventory(inventories, source, column)
        if candidates is None:
            observed_paths = [*demands["reads"], *(gap for gap in demands["gaps"]
                                                   if gap.get("reason") in {
                                                       HIVE_LITERAL_GAP, SPARK_LITERAL_GAP, JSON_TUPLE_ESCAPE_GAP,
                                                   })]
            candidates = [
                *_known_paths(inventories, source, column),
                *written_paths,
                *(render_path(row["path"]) for row in udf_reads),
                *(u["path"] for u in uses
                  if _same_name(u.get("source"), source) and _same_name(u.get("column"), column)
                  and isinstance(u.get("path"), str) and (typed := decode_candidate(u["path"]))
                  and JSON_REPARSE not in typed),
                *(path for read in observed_paths if read["path"]
                  and (path := render_path(read["path"])) is not None
                  and decode_candidate(path) is not None),
            ]
        candidates = list(dict.fromkeys(candidates))
        omitted_carriers = False
        if not has_candidate_list:
            seen = set(candidates)
            for tokens in _supplemental_tokens(demands, uses, facts.get("selector_inputs", ()), source, column):
                path = render_path(tokens)
                if not path or decode_candidate(path) != tokens:
                    continue
                if path not in seen:
                    if len(candidates) >= _MAX_AUTO_PRUNING_PATHS:
                        omitted_carriers = True
                        break
                    seen.add(path)
                    candidates.append(path)
        scope = ("EXPLICIT_PATHS" if explicit else
                 "COMPLETE_KEY_INVENTORY" if inventory_complete else "OBSERVED_PATHS")
        if explicit:
            note = "只判断点名路径，不代表整列键都已检查。"
        else:
            note = None if inventory_complete else f"{missing_inventory}；只列能找到的键，不能代替整列检查。"
        if omitted_carriers:
            note = (note or "") + f" 已达到 {_MAX_AUTO_PRUNING_PATHS} 个候选的补充上限，部分额外候选未列出。"
        summaries.append({"source": source, "column": column, "candidate_count": len(candidates),
                          "inventory_complete": inventory_complete, "explicit_paths": explicit,
                          "column_evidence": _column_evidence(demands, source, column, facts,
                                                              complete and len(parsed_statements) == 1),
                          "candidate_coverage": {"reparse_carrier_limit": _MAX_AUTO_PRUNING_PATHS,
                                                 "omitted_reparse_carriers": omitted_carriers},
                          "decision_scope": scope, "note": note})
        root_index = _index_by_root_key(demands) if len(candidates) > 1 else None
        for path in candidates:
            status, reason, evidence, gaps = _candidate_decision(
                path, demands, complete, hive=hive, incomplete_reason=incomplete_reason,
                has_unresolved_settings=bool(unresolved_settings), udf_reads=udf_reads, root_index=root_index,
            )
            requires_catalog = require_complete_key_inventory or not explicit
            if status == "PRUNE" and requires_catalog:
                if not inventory_complete:
                    status, reason = "UNKNOWN", f"{missing_inventory}，不能确认可剪。"
                    gaps.append("NO_KEY_INVENTORY")
                elif not (typed := _candidate_tokens(path, hive)) or not _catalog_contains(catalog, typed):
                    status, reason = "UNKNOWN", "这个路径不在已核对的键目录中，不能确认可剪。"
                    gaps.append("PATH_NOT_IN_KEY_INVENTORY")
            sites = written_paths.get(path)
            if sites and status == "UNKNOWN":
                gaps.append("JSON_PATH_FUNCTION_UNVERIFIED")
            # Keep both spellings for the narrow Hive root-array alias.
            alias = hive and isinstance(path, str) and path.startswith("$.[") and _candidate_tokens(path, True) is not None
            rows.append({"source": source, "column": column, "path": path, "status": status,
                         **({"normalized_path": "$" + path[2:]} if alias else {}),
                         **({"written_path_uses": sites} if sites else {}),
                         "reason": reason, "evidence": [_detail(r) for r in evidence[:5]],
                         **({"gaps": gaps} if gaps else {})})
    return {"entries": rows, "targets": summaries}
