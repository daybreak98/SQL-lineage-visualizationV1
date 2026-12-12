"""Compare previously frozen Agent pruning predictions against in-scope CLI decisions."""
import hashlib
import json
import re
from bisect import bisect_left
from pathlib import Path

STATUSES = {"KEEP", "PRUNE", "UNKNOWN"}
DECISIVE = {"KEEP", "PRUNE"}
SCOPE = "ALL_TASK_OUTPUTS"
EXPLICIT_RUN = re.compile(r"explicit-\d+\.json\Z")
DIGEST = re.compile(r"[0-9a-fA-F]{64}\Z")
WHOLE_READS = {"whole_output", "whole_with_default", "whole_usage"}
INVALID_PATHS = {"NEGATIVE_ARRAY_INDEX_UNVERIFIED", "DOTTED_ARRAY_INDEX_UNVERIFIED",
                 "INVALID_CANDIDATE_PATH"}
UNRESOLVED_BINDINGS = {"SOURCE_BINDING_UNRESOLVED", "OUTPUT_SLOT_UNRESOLVED",
                       "OUTPUT_STATEMENT_UNSUPPORTED", "SUBQUERY_SOURCE_UNRESOLVED",
                       "OPAQUE_STAR_ARGUMENT"}


def _unique_fields(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("预判文件存在重复字段：" + key)
        result[key] = value
    return result


def _text(record, key):
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError("预判字段须为非空文本：" + key)
    return value


def load_assessment(path, table, dialect, sql_sha256, *, task_ref=None, column=None,
                    sql_text=None, context_sha256=None):
    """Read and validate the snapshot before observing the engine baseline.

    The orchestrator owns the task identity, context and artifact snapshot. A
    source snippet verifies its own location only. It does not prove a
    semantic prediction or guarantee who authored it.
    """
    if path is None:
        return None
    data = Path(path).read_bytes()
    record = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique_fields)
    if not isinstance(record, dict):
        raise ValueError("预判文件应为 JSON 对象")
    actual_hash = _text(record, "sql_sha256").lower()
    if not DIGEST.fullmatch(actual_hash) or actual_hash != sql_sha256.lower():
        raise ValueError("预判的分析 SQL SHA-256 与本次运行不一致")
    identity = _text(record, "task_ref")
    if task_ref is not None and identity != task_ref:
        raise ValueError("预判引用的任务版本或输入来源与本次运行不一致")
    # Compare exact SQL-named identities. Avoid silent case rewriting under
    # dialects/session settings with case-sensitive namespaces.
    if record.get("table") != table or record.get("dialect") != dialect or record.get("scope") != SCOPE:
        raise ValueError("预判源表、方言或保护产出范围与本次运行不一致")
    declared_context = record.get("context_sha256")
    if declared_context is not None or context_sha256 is not None:
        if (not isinstance(declared_context, str) or not DIGEST.fullmatch(declared_context)
                or not isinstance(context_sha256, str)
                or declared_context.lower() != context_sha256.lower()):
            raise ValueError("预判中的宏、表结构等上下文指纹与本次运行不一致")

    claims = record.get("claims")
    if not isinstance(claims, list):
        raise ValueError("预判文件须提供 claims 数组")
    lines = sql_text.splitlines(keepends=True) if sql_text is not None else None
    line_offsets = [0]
    if lines is not None:
        for line in lines:
            line_offsets.append(line_offsets[-1] + len(line))
    seen = set()
    for claim in claims:
        if not isinstance(claim, dict) or claim.get("prediction") not in STATUSES:
            raise ValueError("每条预判须提供 KEEP、PRUNE 或 UNKNOWN")
        for field in ("phase","claim_ref","initial_prediction","initial_claim_ref"):
            claim.pop(field,None)
        if claim.get("claim_type", "pruning_status") != "pruning_status":
            raise ValueError("本对比只核验任务内逐键剪枝判断。原文读点请记作 evidence")
        col, path_name = _text(claim, "column"), _text(claim, "path")
        if (column is not None and column != col) or not path_name.startswith("$"):
            raise ValueError("预判列超出请求范围，或键路径未以 $ 开头")
        if (col, path_name) in seen:
            raise ValueError("同一列和路径出现多条预判：" + col + " " + path_name)
        seen.add((col, path_name))
        _text(claim, "reason")
        evidence = claim.get("evidence")
        if not isinstance(evidence, list) or not evidence:
            raise ValueError("每条预判须提供分析 SQL 的行号和原文片段")
        for site in evidence:
            if not isinstance(site, dict):
                raise ValueError("预判证据应为包含 line 和 snippet 的对象")
            line_no = site.get("line")
            if type(line_no) is not int or line_no < 1:
                raise ValueError("预判证据的 line 应为从 1 开始的行号")
            snippet = _text(site, "snippet")
            if "basis" in site:
                if site["basis"] not in {"output_or_control", "all_consumers"}:
                    raise ValueError("evidence.basis 须为 output_or_control 或 all_consumers")
                _text(site, "source")
            if lines is not None:
                if line_no > len(lines):
                    raise ValueError("预判证据行号超出分析 SQL")
                start = line_offsets[line_no - 1]
                # Include enough trailing text for multiline snippets. The
                # beginning of the match must still be on the specified line.
                end = min(len(sql_text), line_offsets[line_no] + len(snippet) - 1)
                where = sql_text.find(snippet, start, end)
                if where < start or where >= line_offsets[line_no]:
                    raise ValueError("预判引用的文本未出现在分析 SQL 指定行：" + str(line_no))
                site.pop("verified_start",None)
                offset=site.get("start")
                if offset is not None:
                    if (type(offset) is not int or not start <= offset < line_offsets[line_no]
                            or not sql_text.startswith(snippet,offset)):
                        raise ValueError("预判引用的字符偏移与原文片段不符")
                    site["verified_start"]=offset
                elif sql_text.find(snippet,where+1,end)<0:
                    site["verified_start"]=where
    return {**record, "assessment_sha256": hashlib.sha256(data).hexdigest()}


def merge_follow_up(initial, follow):
    """Retain original predictions when the Agent investigates a newly observed discrepancy."""
    combined = {(c["column"],c["path"]):{**c,"claim_ref":f"assessment-frozen.json#/claims/{i}","phase":"BLIND"}
                for i,c in enumerate(initial["claims"])}
    for i,claim in enumerate(follow["claims"]):
        key = claim["column"],claim["path"]
        old = combined.get(key, {})
        combined[key] = {**claim,"phase":"FOLLOW_UP","claim_ref":f"follow-up.json#/claims/{i}",
                         "initial_prediction":old.get("prediction"),"initial_claim_ref":old.get("claim_ref")}
    return {**initial, "claims":list(combined.values()),"follow_up_sha256":follow["assessment_sha256"]}


def _baseline_status(value):
    # The normal CLI wrapper tracks (raw engine entry, result file, index).
    row = value[0] if isinstance(value, (list, tuple)) else value
    status = row.get("status") if isinstance(row, dict) else row
    if status not in STATUSES:
        raise ValueError("基线条目的引擎状态无效")
    return status


def plan_diff(assessment, baseline, *, column=None, gated_baseline=None):
    """Return differences grouped by source column for explicit engine replay."""
    if assessment is None:
        return {"assessment_provided": False, "rows": [], "by_column": {}}
    claims = {(c["column"], c["path"]): c for c in assessment["claims"]}
    claim_index = {key:i for i,key in enumerate(claims)}
    gated_baseline = gated_baseline or {}
    keys = dict.fromkeys([*claims, *baseline])
    rows, by_column = [], {}
    for col, path in keys:
        if column is not None and col != column:
            continue
        key = (col, path)
        claim = claims.get(key)
        prediction = claim["prediction"] if claim else None
        observed = _baseline_status(baseline[key]) if key in baseline else None
        gated = gated_baseline.get(key, observed)
        if claim is None:
            difference = "ENGINE_ONLY"
        elif observed is None:
            difference = "AGENT_ONLY"
        elif prediction == observed and gated != observed:
            difference = "GATED_BASELINE"
        elif prediction == observed:
            difference = "AGREEMENT"
        else:
            difference = "STATUS_CONFLICT"
        if difference != "AGREEMENT":
            by_column.setdefault(col, []).append(path)
        rows.append({"column": col, "path": path, "agent_status": prediction,
                     "claim_index":claim_index.get(key),
                     **({k:claim[k] for k in ("phase","claim_ref","initial_prediction","initial_claim_ref")
                         if k in claim} if claim else {}),
                     "baseline_status": observed, "baseline_effective_status": gated, "difference": difference,
                     "reason": claim["reason"] if claim else None,
                     "evidence": claim["evidence"] if claim else []})
    return {"assessment_provided": True, "assessment_sha256": assessment.get("assessment_sha256"),
            **({"follow_up_sha256":assessment["follow_up_sha256"]} if "follow_up_sha256" in assessment else {}),
            "rows": rows, "by_column": by_column}


def _covers(item, site):
    start = item.get("verified_start")
    span = site.get("call_span") or site
    return (start is not None and type(span.get("start")) is int and type(span.get("end")) is int
            and start <= span["start"] < span["end"] <= start + len(item["snippet"])
            and (site.get("kind") != "column_token" or item["snippet"].strip() != site["sql"]))


def unique_gaps(gaps):
    """Coalesce repeated reports of the same blocker, preserving source order."""
    return list({tuple(sorted(gap.items())): gap for gap in gaps}.values())


def missing_consumers(column, sites, evidence):
    """Require separately sourced exclusions at each original consumer.

    Opaque facts and column tokens share the original argument offset. Retain
    the more specific call span for matching, but keep separate argument IDs
    even for repeated calls on the same line. A replay's SQL text is not a
    consumer-specific citation. Use the verified snippet for that purpose.
    """
    consumers, inputs, occurrences, gaps = {}, {}, {}, []
    for site in sites:
        kind = site.get("kind")
        key = site.get("start"), site.get("end")
        if kind == "table_input":
            inputs[key] = site
        if site.get("column") != column:
            if ((site.get("column") or "").casefold() == column.casefold()
                    and kind in WHOLE_READS | {"opaque", "column_token"}):
                gaps.append({"kind": "column_case_unresolved", "column": site["column"],
                             "start": site.get("start"), "line": site.get("line")})
            continue
        if kind in WHOLE_READS:
            gaps.append({"kind": kind, "line": site.get("line")})
        elif kind == "opaque":
            consumers[key] = site
        elif kind == "column_token":
            consumers.setdefault(key, site)
        elif site.get("path"):
            occurrences[key] = site
    # Many extraction records refer to the same token. Retain any bound call
    # that has no corresponding token (e.g. ownership recovered by the engine).
    tokens = sorted(consumers)
    for (start, end), site in occurrences.items():
        i = bisect_left(tokens, (start,))
        if i == len(tokens) or tokens[i][1] > end:
            consumers[start, end] = site
    required = consumers or inputs
    if not required:
        return gaps or [{"kind": "no_bound_consumer"}]
    covered = set()
    positions = sorted(required)
    for item in evidence:
        # An optional argument offset disambiguates f(t.j,t.j). The snippet
        # still has to cover the call in the original SQL.
        start = item.get("verified_start")
        if start is None:
            continue
        first = bisect_left(positions, (start,))
        end = bisect_left(positions, (start + len(item["snippet"]),))
        hits = [pos for pos in positions[first:end] if _covers(item, required[pos])
                and ("consumer_start" not in item or (type(item["consumer_start"]) is int
                                                      and item["consumer_start"] == pos[0]))]
        if len(hits) == 1:
            covered.add(hits[0])
    for pos, site in required.items():
        if pos not in covered:
            gaps.append({k: site[k] for k in ("kind", "function", "line", "start", "end", "scope")
                         if k in site})
    return gaps


def checked_claim(row, entry, context, checks, sites, *, separate_material=False, gaps=None):
    """Match an independently reviewed final decision to this source, input and SQL anchor."""
    prediction = row["agent_status"]
    if prediction not in DECISIVE or not entry.get("allow_agent_review"):
        return None
    key = row["column"], row["path"]
    local_sites = [site for site in sites if site.get("column")==key[0] and
                   (site.get("kind") in {"opaque","column_token"} or site.get("path")==key[1])]
    relations = [site for site in sites if site.get("kind")=="table_input"]
    covers_all_inputs = (prediction=="PRUNE" and not local_sites and bool(relations)
                         and all(any(_covers(e,r) for e in row["evidence"]) for r in relations))
    def anchored(item):
        return (any(_covers(item, site) for site in local_sites)
                or (covers_all_inputs and any(_covers(item, r) for r in relations)))
    citations = [(i, item) for i, item in enumerate(row["evidence"])
                 if (not separate_material or "probe_sql" not in item) and anchored(item)]
    anchors = {item["line"] for _, item in citations}
    if not anchors:
        return None
    matches = [(f"checks.json#/{i}", check) for i, check in enumerate(checks) if check.get("bucket") == "已取得"
               and check.get("context_sha256") == context
               and (check.get("column"), check.get("path")) == key
               and check.get("basis") in {"output_or_control", "all_consumers"}
               and check.get("decision") in DECISIVE and type(check.get("line")) is int
               and check["line"] in anchors]
    proof = []
    if prediction == "PRUNE":
        # A line-only check can select one unique citation, never all calls
        # on that line. For ambiguous lines align checks.start to evidence.start.
        aligned_matches = []
        for ref, check in matches:
            if check["basis"] != "all_consumers":
                continue
            aligned = [e for _, e in citations if e["line"] == check["line"]
                       and ("start" not in check or (type(check["start"]) is int
                                                     and check["start"] == e["verified_start"]))]
            if len(aligned) == 1:
                proof.append(aligned[0])
                aligned_matches.append((ref, check))
        matches = aligned_matches
    for i,site in citations:
        if site.get("basis"):
            ref = row.get("claim_ref") or f"assessment-frozen.json#/claims/{row['claim_index']}"
            matches.append((f"{ref}/evidence/{i}",
                            {"decision":prediction,"basis":site["basis"],"finding":row["reason"],
                             "source":site["source"]}))
            if site["basis"] == "all_consumers":
                proof.append(site)
    required = "output_or_control" if prediction == "KEEP" else "all_consumers"
    if prediction == "PRUNE":
        missing = missing_consumers(key[0], sites, proof)
        if missing:
            if gaps is not None:
                gaps.extend(missing)
            return None
    if {check["decision"] for _, check in matches} != {prediction}:
        return None
    return next(((ref,check) for ref,check in matches if check["basis"] == required), None)


def resolve_comparisons(diff, final_entries, *, context=None, checks=(), sites=(), probes=None,
                        allow_local_recovery=False):
    """Verify predictions only against the checker's final, gated decisions.

    The engine record must point back into the current run. A difference
    requires a new explicit request. Repeating one engine's answer on one
    unchanged input does not create an independent evidence source.
    """
    by_key = {}
    for entry in final_entries:
        key = (entry["column"], entry["path"])
        if key in by_key:
            raise ValueError("存在重复的最终引擎条目：" + str(key))
        by_key[key] = entry
    results = []
    for row in diff["rows"]:
        entry = by_key.get((row["column"], row["path"]), {})
        run, index = entry.get("run"), entry.get("index")
        has_record = isinstance(run, str) and bool(run) and type(index) is int and index >= 0
        explicit = has_record and bool(EXPLICIT_RUN.fullmatch(run))
        verified_run = has_record and (row["difference"] == "AGREEMENT" or explicit)
        raw = entry.get("engine_status")
        gated = entry.get("status")
        engine_conflict = (explicit and row["baseline_status"] in DECISIVE and raw in DECISIVE
                           and row["baseline_status"] != raw)
        decision = gated if verified_run and gated in DECISIVE and gated == raw and not engine_conflict else "UNKNOWN"
        prediction = row["agent_status"]
        independent = None
        probe = (probes or {}).get((row["column"], row["path"]))
        consumer_gaps = list(probe.get("consumer_gaps", ())) if probe else []
        # Local substitutions and self-attested exclusions must preserve a
        # definite original KEEP or a proven whole-column dependency.
        prune_candidate = (prediction == "PRUNE" or (probe and probe["status"] == "PRUNE"))
        if prune_candidate and decision != "PRUNE":
            if not has_record and not allow_local_recovery:
                consumer_gaps.append({"kind": "engine_record_missing"})
            if "KEEP" in (raw, row["baseline_status"]):
                consumer_gaps.append({"kind": "engine_keep"})
            if INVALID_PATHS.intersection(entry.get("gaps", ())):
                consumer_gaps.append({"kind": "invalid_candidate_path"})
            if UNRESOLVED_BINDINGS.intersection(entry.get("gaps", ())):
                consumer_gaps.append({"kind": "source_binding_unresolved"})
            consumer_gaps.extend({"kind": s["kind"], "line": s.get("line")} for s in sites
                                 if s.get("column") == row["column"] and s.get("kind") in WHOLE_READS)
            if any(check.get("bucket") == "已取得" and check.get("context_sha256") == context
                   and (check.get("column"), check.get("path")) == (row["column"], row["path"])
                   and check.get("decision") == "KEEP" for check in checks):
                consumer_gaps.append({"kind": "conflicting_keep"})
        local_source = None
        if engine_conflict:
            verdict, outcome = "UNRESOLVED", "基线与同输入显式复核给出相反的确定结论，需要核对运行和依赖证据"
        elif prediction is None:
            verdict, outcome = "NO_AGENT_CLAIM", "Agent 未提出该项。保留引擎复核结果"
        elif (probe and probe["status"] in DECISIVE
              and (probe["status"] != "PRUNE" or not consumer_gaps)
              and (not probe["binding_only"] or probe["status"]==prediction)
              and (probe["full_replay"] and decision!=probe["status"] or
                   decision=="UNKNOWN" and row["baseline_effective_status"] not in DECISIVE - {probe["status"]})):
            opposed = any(check.get("bucket") == "已取得" and check.get("context_sha256") == context
                          and (check.get("column"), check.get("path")) == (row["column"], row["path"])
                          and check.get("decision") in DECISIVE - {probe["status"]} for check in checks)
            if opposed:
                decision, verdict, outcome = "UNKNOWN", "UNRESOLVED", "同一上下文的取证与局部复核冲突"
                engine_conflict = True
            else:
                decision, verdict = probe["status"], "AGENT_EVIDENCE" if probe["binding_only"] else "LOCAL_VERIFIED"
                outcome = row["reason"] if decision==prediction else (
                    "局部复核确认该键进入任务产出或行条件" if decision=="KEEP" else "完整消费者复核已排除该路径")
                local_source = {"decision_ref":probe["decision_ref"], "evidence_source":probe["source"],
                                "decision_source":verdict}
        elif (decision == "UNKNOWN" and (explicit or entry.get("attempted_run"))
              and raw in (None,"UNKNOWN")
              and (prediction != "PRUNE" or not consumer_gaps)
              and (not probe or probe["status"]=="UNKNOWN")
              and row["baseline_effective_status"] not in (DECISIVE - {prediction})
              and (independent := checked_claim(row, entry, context, checks, sites,
                                                separate_material=bool(probe), gaps=consumer_gaps)) is not None):
            decision = prediction
            verdict, outcome = "AGENT_EVIDENCE", independent[1]["finding"]
        elif decision == "UNKNOWN":
            verdict, outcome = "UNRESOLVED", ("存在未排除的消费或冲突证据，详见 consumer_gaps" if consumer_gaps
                                              else "缺少同范围的确定引擎结论或显式复核记录")
        elif prediction == "UNKNOWN":
            verdict, outcome = "NO_AGENT_CLAIM", "Agent 原判待确认，本次引擎已有确定结论"
        elif prediction == decision:
            verdict, outcome = "CONFIRMED", "同范围引擎判定支持该项 Agent 剪枝预判"
        else:
            verdict, outcome = "REFUTED", "同范围引擎判定与 Agent 剪枝预判相反"
        results.append({**row, "engine_status": raw, "final_status": decision, "verdict": verdict,
                        **({"consumer_gaps":unique_gaps(consumer_gaps)} if consumer_gaps else {}),
                        **(local_source or {}), **({"local_refs":probe["refs"]} if probe else {}),
                        **({"decision_ref":independent[0], "evidence_source":independent[1]["source"],
                            "decision_source":"AGENT_EVIDENCE"} if independent else {}),
                        "outcome": outcome, "engine_conflict": engine_conflict,
                        "verification": ("LOCAL_BINDING" if probe["binding_only"] else "LOCAL_RECHECK") if local_source else
                                        "EXPLICIT_RECHECK" if explicit else
                                        "RECHECK_NO_ENTRY" if entry.get("attempted_run") else
                                        "BASELINE" if verified_run else "MISSING",
                        "attempted_run":entry.get("attempted_run"),
                        "run": run, "index": index, "entry_id": entry.get("id"),
                        "engine_reason": entry.get("reason"), "engine_gaps": entry.get("gaps",[]),
                        "independent_engine_witness": False})
    return results
