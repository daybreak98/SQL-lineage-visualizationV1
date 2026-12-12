"""Replay an Agent's SQL probes with the packaged engine, linked to the frozen task."""
from collections import defaultdict
from hashlib import sha256
import re

from app.services.subfield_result_parser import _LEXICAL
from compare_agent import INVALID_PATHS, UNRESOLVED_BINDINGS, missing_consumers, unique_gaps
from scan_sql import scan
from sqlglot import Dialect, exp, parse
from sqlglot.errors import SqlglotError


def covers(span, site):
    position = site.get("call_span") or site
    start, end = position.get("start"), position.get("end")
    return type(start) is int and type(end) is int and span[0] <= start < end <= span[1]


def source_span(sql, probe, item):
    """Find the exact replay surrounding this particular original occurrence."""
    anchor = item.get("verified_start")
    if anchor is None:
        return None
    start = sql.rfind(probe, max(0, anchor + len(item["snippet"]) - len(probe)), anchor + len(probe))
    if start >= 0 and start <= anchor and anchor + len(item["snippet"]) <= start + len(probe):
        return start, start + len(probe)
    return None


def enclosing_query(sql, tokens, item):
    """Keep the outer consumer when an Agent selects a SELECT nested in a CTE or subquery."""
    anchor = item.get("verified_start")
    if anchor is None:
        return item["snippet"]
    root, depth = None, 0
    for i, token in enumerate(tokens):
        kind = token.token_type.name
        if kind=="VAR" and token.text.upper() in ("WITH","SELECT","INSERT","CREATE"):
            kind=token.text.upper()
        if token.start >= anchor:
            if root is not None and depth>0 and kind in ("SELECT","WITH"):
                end = next((t.start for t in tokens[i:] if t.token_type.name=="SEMICOLON"), len(sql))
                return sql[root:end].strip()
            break
        if kind=="SEMICOLON":
            root, depth = None, 0
        elif kind=="L_PAREN":
            depth += 1
        elif kind=="R_PAREN":
            depth = max(0,depth-1)
        elif root is None and not depth and kind in ("WITH","SELECT","INSERT","CREATE"):
            root = token.start
    return item["snippet"]


def expression_replay(sql, probe, item, col, sites, dialect):
    """Check that the source-backed function replacement is the sole change to the task."""
    start, snippet = item.get("verified_start"), item["snippet"]
    if start is None:
        return False
    end = start + len(snippet)
    if not any(s.get("column")==col and s.get("kind")=="opaque"
               and (p := s.get("call_span") or s).get("start")==start and p.get("end")==end
               for s in sites):
        return False
    if not probe.startswith(sql[:start]) or not probe.endswith(sql[end:]):
        return False
    replacement = probe[start:len(probe)-(len(sql)-end)]
    # Identical suffix bytes may now be inside a comment or a quoted string.
    # The original tokens outside the replacement must survive at the same
    # positions relative to the prefix and suffix.
    reader = Dialect.get_or_raise(dialect)
    def outside_tokens(text, stop):
        result = []
        for token in reader.tokenize(text):
            if start <= token.start and token.end < stop:
                continue
            if token.start < stop and token.end >= start:
                return None
            offset = 0 if token.end < start else end - stop
            result.append((token.token_type, token.text, token.start + offset, token.end + offset))
        return result
    try:
        trees = parse("SELECT " + replacement, read=dialect)
        original = outside_tokens(sql, end)
        if original is None or original != outside_tokens(probe, start + len(replacement)):
            return False
    except (SqlglotError, ValueError, RecursionError):
        return False
    return (len(trees)==1 and type(trees[0]) is exp.Select and len(trees[0].expressions)==1
            and all(k=="expressions" or not v for k,v in trees[0].args.items()))


def remaining_sql(sql, spans):
    """Locate unreviewed SQL or control flow outside verbatim replays for an absence claim."""
    rest = list(sql)
    for lo, hi in spans:
        rest[lo:hi] = " " * (hi - lo)
    rest = "".join(rest)
    # A template control in a SQL comment may still include or remove statements.
    if re.search(r"\{%|[<\[]/?[#@]|\$\{|#\{|\{\{", rest):
        return True
    rest = _LEXICAL.sub(lambda m: " " if m.lastgroup == "comment" else m.group(), rest)
    # Outside the probes, permit only separators and whitespace. SQL statements, dangling
    # clauses and unknown executable wrappers all require an explicit scope check.
    return bool(rest.strip(" \t\r\n;"))


def context_spans(claim, sql):
    """Allow source-backed single export markers as surrounding transport material."""
    spans = []
    for item in claim["evidence"]:
        if not item.get("context_only"):
            continue
        start, text = item.get("verified_start"), item["snippet"]
        if start is None or not isinstance(item.get("source"), str) or not item["source"].strip():
            raise ValueError("context_only 须引用唯一的原文位置和同版导出格式来源")
        # An envelope delimiter or label can be certified separately by the Agent. Never
        # discard SQL clauses, executable template blocks, literals, function calls or includes.
        if (not re.fullmatch(r"[^\w\s'\x22`{}();.]*[\w-]*[^\w\s'\x22`{}();.]*", text.strip())
                or re.search(r"\b(select|from|where|join|union|with|include|import|call|exec|set|use|insert|create|if|else)\b", text, re.I)
                or re.search(r"[<\[]/?[#@]", text)):
            raise ValueError("context_only 仅接收已核实的单个导出标记，SQL 和控制结构请纳入复核")
        # Several individually plausible labels must not erase an executable
        # clause, e.g. ORDER / BY / j / LIMIT / 2. Keep doubtful text in scope.
        end = start + len(text)
        line_end = sql.find("\n", end)
        line = sql[sql.rfind("\n", 0, start) + 1:line_end if line_end >= 0 else len(sql)]
        if line.strip() != text.strip() and not re.fullmatch(r"@[\w-]+@", text.strip()):
            continue
        if re.fullmatch(r"order|by|sort|distribute|cluster|limit|offset|having|qualify|group|"
                        r"window|lateral|view|cross|and|or|on|except|intersect|minus|when|then",
                        text.strip(), re.I):
            continue
        spans.append((start, end))
    return spans


def verify_probes(assessment, sql, table, dialect, schemas, original_sites, invoke, save, base):
    grouped = defaultdict(list)
    tokens = None
    for ci, claim in enumerate(assessment["claims"]):
        for ei, item in enumerate(claim["evidence"]):
            if "probe_sql" in item:
                probe = item["probe_sql"]
                if probe is not True and (not isinstance(probe, str) or not probe.strip()):
                    raise ValueError("probe_sql 须为可执行的局部 SQL 文本，或 true 以复用原文片段")
                # A verbatim inner SELECT needs the same outer consumer whether
                # provided as text or via the shorthand probe_sql=true.
                span = source_span(sql, probe, item) if probe is not True else None
                if probe is True or span:
                    if tokens is None:
                        try:
                            tokens = Dialect.get_or_raise(dialect).tokenize(sql)
                        except (SqlglotError, ValueError):
                            tokens = []
                    selected = dict(item, verified_start=span[0], snippet=probe) if span else item
                    probe = enclosing_query(sql, tokens, selected)
                grouped[probe].append((ci, ei, claim, item))
    if not grouped:
        return {}
    records = []
    by_key = defaultdict(list)
    recovered_sites = defaultdict(list)
    lexical = [(m.start(), m.end()) for m in _LEXICAL.finditer(sql)]
    for n, (probe, requests) in enumerate(grouped.items(), 1):
        name = f"local-{n:03d}"
        sql_file, path_map = name + ".sql", name + "-paths.json"
        (base / sql_file).write_bytes(probe.encode())
        paths = defaultdict(list)
        for _, _, claim, _ in requests:
            if claim["path"] not in paths[claim["column"]]:
                paths[claim["column"]].append(claim["path"])
        save(base / path_map, paths)
        result = invoke(name, ["--path-map", path_map], sql_file)
        local = scan(probe, dialect, table, schemas, review_columns=set(paths))
        anchors = local["source_anchors"]
        for ci, ei, claim, item in requests:
            col, path = claim["column"], claim["path"]
            raw = result.get(col, {}).get("entries", [])
            index = next((i for i, row in enumerate(raw) if row["path"] == path), None)
            status = raw[index]["status"] if index is not None else None
            verifier = item.get("verifier","engine")
            if verifier not in ("engine","sqlglot"):
                raise ValueError("局部 verifier 应为 engine 或 sqlglot")
            span = source_span(sql, probe, item)
            if span and any(lo < span[0] < hi for lo, hi in lexical):
                span = None
            anchor = item.get("verified_start")
            original = (anchor, anchor + len(item["snippet"])) if anchor is not None else None
            bound = any(s["kind"] == "column_token" and s["column"] == col for s in anchors)
            bound |= any(p.get("source", "").casefold() == table.casefold() and p.get("column") == col
                         for p in local["occurrences"] if p.get("source"))
            declared = (schemas or {}).get(table, {})
            bound |= declared.get("complete") is True and col in declared.get("columns", ())
            on_table = any(s["kind"] == "table_input" for s in anchors)
            # For a reconstruction require both the original binding and
            # preservation of the task around the call, even for a KEEP.
            original_binding = original and any(s.get("column") == col and covers(original, s)
                                                for s in original_sites)
            replayed = bool(not span and original_binding and
                            expression_replay(sql, probe, item, col, original_sites, dialect))
            linked = bool(on_table and bound and (span or replayed))
            # A damaged export wrapper can hide the task's original bindings.
            # Map only verbatim SQLGlot tokens back to their original offsets.
            # Reconstructed expressions must use the original call's anchors.
            if verifier == "sqlglot" and linked and span and status == "UNKNOWN":
                offset = span[0]
                prefix_lines = sql.count("\n", 0, offset)
                recovered_sites[col, path].extend(
                    dict(s, start=s["start"] + offset, end=s["end"] + offset, line=s["line"] + prefix_lines)
                    for s in anchors if (s.get("column") or "").casefold() == col.casefold())
                for fact in result.get(col, {}).get("column_evidence", []):
                    if fact.get("kind") in {"WHOLE_OUTPUT", "WHOLE_VALUE_READ"} and fact["status"] == "KEEP":
                        recovered_sites[col, path].append({"column": col, "kind": "whole_usage",
                                                          "line": (fact.get("line") or 1) + prefix_lines})
            claim_ref = claim.get("claim_ref") or f"assessment-frozen.json#/claims/{ci}"
            record = {"column":col, "path":path, "line":item["line"], "linked":linked,
                      "original_span":span, "full_expression_replay":replayed, "verifier":verifier,
                      "sqlglot_source_sites":[s for s in anchors if s["column"] in (None,col)],
                      "engine_status":status, "run":name + ".json",
                      "engine_gaps":raw[index].get("gaps", []) if index is not None else [],
                      "index":index, "sql_file":sql_file, "sql_sha256":sha256(probe.encode()).hexdigest(),
                      "basis":item.get("basis"), "source":item.get("source"),
                      "claim_index":ci,
                      "evidence_index":ei,
                      "claim_ref":f"{claim_ref}/evidence/{ei}"}
            by_key[col, path].append(len(records))
            records.append(record)
    decisions = {}
    for (col, path), indices in by_key.items():
        parts = [records[i] for i in indices]
        proven = [part for part in parts if part["linked"] and part["source"]]
        def supports(part, decision):
            return (part["engine_status"]==decision or
                    (part["verifier"]=="sqlglot" and part["engine_status"]=="UNKNOWN"
                     and any(s["column"]==col for s in part["sqlglot_source_sites"])))
        claim = assessment["claims"][parts[0]["claim_index"]]
        context = context_spans(claim, sql)
        def complete_scope(parts):
            spans = [p["original_span"] for p in parts if p["original_span"]]
            return any(p["full_expression_replay"] for p in parts) or (
                bool(spans) and not remaining_sql(sql, spans + context))
        keep = next((p for p in proven if supports(p,"KEEP") and (
            p["basis"]=="output_or_control" or (p["basis"]=="all_consumers" and p["engine_status"]=="KEEP"
                                                and complete_scope([p])))), None)
        prune = [p for p in proven if supports(p,"PRUNE") and (p["basis"]=="all_consumers" or
                 (p["basis"]=="output_or_control" and p["engine_status"]=="PRUNE" and complete_scope([p])))]
        covered = complete_scope(prune)
        missing = []
        # A citation explicitly limited to one argument is not a contract
        # for every other argument of the same rewritten call.
        scoped = [claim["evidence"][p["evidence_index"]] for p in prune if p["full_expression_replay"]]
        if covered and scoped and all("consumer_start" in item for item in scoped):
            calls = [s for s in original_sites if s.get("column") == col and
                     any(covers((e["verified_start"], e["verified_start"] + len(e["snippet"])), s)
                         for e in scoped)]
            missing = missing_consumers(col, calls, scoped)
            covered = not missing
        if covered and any(p["engine_status"] != "PRUNE" for p in prune):
            # Full SQL text coverage alone proves nothing about how opaque
            # calls use j. Require one verified contract per unresolved read.
            proof = [claim["evidence"][p["evidence_index"]] for p in prune if p["engine_status"] != "PRUNE"]
            excluded = [p["original_span"] for p in prune if p["engine_status"] == "PRUNE" and p["original_span"]]
            sites = [s for s in (*original_sites, *recovered_sites[col, path])
                     if not any(covers(span, s) for span in excluded)]
            missing = missing_consumers(col, sites, proof)
            if any(INVALID_PATHS.intersection(p["engine_gaps"]) for p in prune):
                missing.append({"kind": "invalid_candidate_path"})
            if any(UNRESOLVED_BINDINGS.intersection(p["engine_gaps"]) for p in prune):
                missing.append({"kind": "source_binding_unresolved"})
            missing = unique_gaps(missing)
            covered = not missing
        if keep:
            status, support = "KEEP", keep
        elif covered and len(prune) == len(parts):
            status, support = "PRUNE", prune[0]
        else:
            status, support = "UNKNOWN", None
        binding_only = (any(p["engine_status"]!="PRUNE" for p in prune) if status=="PRUNE" else
                        bool(keep and keep["engine_status"]!="KEEP"))
        refs = [f"local-probes.json#/{i}" for i in indices]
        decisions[col, path] = {"status":status, "refs":refs, "binding_only":binding_only,
                                "consumer_gaps":missing,
                                "full_replay":bool(support and support["full_expression_replay"] and not binding_only),
                                "source":support["source"] if support else None,
                                "decision_ref":support["claim_ref"] if support else None}
        for p in parts:
            p["all_consumers_covered"] = covered
            if missing:
                p["consumer_gaps"] = missing
    save(base / "local-probes.json", records)
    return decisions
