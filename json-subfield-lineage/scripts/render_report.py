"""Render a single task/source review. All decisions are supplied by the runner."""
from collections import Counter
from html import escape
import re


LABELS = {"KEEP": "保留", "PRUNE": "可剪候选", "UNKNOWN": "待确认"}
FACTS = {
    "whole_output": "整列通过投影进入最终输出",
    "whole_with_default": "整列经缺省值处理后进入最终输出",
    "whole_usage": "最终结果或其控制条件依赖整列值",
    "opaque": "整列传给函数，函数对键的依赖待核对",
    "root_gap": "最终结果可能受整列值影响，消费方式待核对",
    "null_test": "当前表达式检查整列是否为 NULL",
}
WHOLE_KINDS = {"whole_output", "whole_with_default", "whole_usage"}
REASONS = {
    "final_projection": "最终投影",
    "where_control": "WHERE 筛行",
    "join_control": "JOIN 连接条件",
    "having_control": "HAVING 筛选分组",
    "group_control": "分组",
    "order_control": "排序或选取",
    "lateral_row_control": "行展开",
    "table_generator_row_control": "行生成",
    "user_udf_field_usage": "按函数读键声明保留",
}
GAPS = {
    "ENGINE_DECISION_CONFLICT": "对照 observed.json 和 explicit-001.json 中同一键的原始结论和读取位置",
    "CONSUMER_COVERAGE_INCOMPLETE": "核对未覆盖的消费者或冲突依据，见 comparison.json 的 consumer_gaps",
    "WHOLE_UDF_UNRESOLVED": "补充同版本函数对该实参的处理",
    "SQL_VALUE_DEPENDENCY_UNVERIFIED": "核对提取值如何传到最终输出或控制条件",
    "SOURCE_BINDING_UNRESOLVED": "核对关系实例和源列的绑定",
    "OUTPUT_SLOT_UNRESOLVED": "核对最终产出列及其位置",
    "DYNAMIC_PATH": "取得动态路径的实际取值或已验证的可能范围",
    "JSON_SHAPE_UNVERIFIED": "核对相关 JSON 值的结构与解析方式",
    "NO_KEY_INVENTORY": "核对目标列的键目录，或按已有来源的路径逐项复核",
    "SESSION_SETTING_UNVERIFIED": "取得实际运行会话的相关设置",
    "ACTIVE_VIEW_DEFINITION_UNVERIFIED": "核对当时生效的视图定义",
    "PATH_LITERAL_UNVERIFIED": "核对该方言对路径字面量的解析",
    "JSON_PATH_FUNCTION_UNVERIFIED": "取得执行版本的 json_path 实现及原文路径的语义",
    "NEGATIVE_ARRAY_INDEX_UNVERIFIED": "核对该函数的负下标、空数组和短数组语义",
    "ANALYSIS_INCOMPLETE": "补齐影响该路径的输入与解析覆盖",
}


def _cell(value):
    if value is None or value == "":
        return "—"
    s = escape(str(value), quote=False)
    s = re.sub(r"([\\|`*_\[\]~])", r"\\\1", s)
    return s.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")


def _table(lines, headers, rows):
    lines.extend(["", "| " + " | ".join(headers) + " |",
                  "| " + " | ".join("---" for _ in headers) + " |"])
    lines.extend("| " + " | ".join(_cell(v) for v in row) + " |" for row in rows)
    lines.append("")


def _line(line):
    return "行号待定位" if not line else "L" + str(line)


def _gap(code):
    return GAPS.get(code, code)


def _record(entry):
    if entry.get("run") is None or entry.get("index") is None:
        return "本轮无引擎条目"
    key = entry["column"].replace("~", "~0").replace("/", "~1")
    return "{}#/columns/{}/entries/{}".format(entry["run"], key, entry["index"])


def _same_source(source, target):
    return bool(source) and str(source).casefold() == str(target).casefold()


def render(review):
    """Create Markdown from the canonical reviews. Missing links raise ValueError."""
    target = review["table"]
    entries = list(review.get("entries", []))
    points = {p["id"]: p for p in review.get("occurrences", [])
              if _same_source(p.get("source"), target)}
    facts = [dict(fact, display_id="C" + str(i + 1))
             for i, fact in enumerate(review.get("column_facts", []))
             if _same_source(fact.get("source"), target) and fact.get("kind") in FACTS]
    indexed = {}
    used_ids = set()
    for entry in entries:
        key = (entry["column"], entry["path"])
        if key in indexed or entry["id"] in used_ids or entry["status"] not in LABELS:
            raise ValueError("重复逐键条目、重复证据编号或未知状态：" + str(key))
        for oid in entry.get("occurrence_ids", []):
            if oid not in points or points[oid].get("column") != entry["column"]:
                raise ValueError("读点与当前源或列不符：" + str(oid))
        if entry["status"] == "PRUNE":
            native = (entry.get("engine_status") == "PRUNE" and entry.get("run")
                      and type(entry.get("index")) is int and entry["index"] >= 0)
            reviewed = entry.get("decision_source") in ("AGENT_EVIDENCE","LOCAL_VERIFIED") and any(
                row.get("entry_id") == entry["id"] and row["verdict"] == entry["decision_source"]
                and row.get("decision_ref") == entry.get("decision_ref") and row["final_status"] == "PRUNE"
                for row in review.get("comparison", ()))
            if not (native or reviewed):
                raise ValueError("可剪候选缺本次引擎记录或独立核验材料：" + str(key))
        indexed[key] = entry
        used_ids.add(entry["id"])

    gaps = list(review.get("gaps", []))
    if not gaps:
        gaps = list(dict.fromkeys(g for e in entries for g in e.get("gaps", [])))
    counts = Counter(e["status"] for e in entries)
    has_unknown = counts["UNKNOWN"] > 0 or any(f["kind"] in ("opaque", "root_gap") for f in facts)
    summary_gap = (_gap(gaps[0]) if gaps else
                   "详见待确认项" if has_unknown else "当前检查范围内无已记录缺口")
    requested_columns = review.get("columns_requested") or []
    requested_paths = review.get("paths_requested") or []
    source_ref = review.get("source_ref") or "本次提供的 SQL"
    whole_count = len({f["column"] for f in facts if f["kind"] in WHOLE_KINDS})
    opaque_count = len({f["column"] for f in facts if f["kind"] == "opaque"})
    lines = ["# JSON 亚字段血缘与剪枝评审", "", "## 摘要", "",
             "- 本轮检查 {}，方言 {}，来源 {}。".format(
                 _cell(target), _cell(review["dialect"]), _cell(source_ref)),
             "- 已评具体路径 {} 项，保留 {}，可剪候选 {}，待确认 {}。另有 {} 个源列有整值依赖，{} 个源列整列进入待核函数。".format(
                 len(entries), counts["KEEP"], counts["PRUNE"], counts["UNKNOWN"], whole_count, opaque_count),
             "- 当前缺口：" + _cell(summary_gap) + "。", "",
             "## 用户指定项"]
    if "review_health" in review:
        lines.insert(-2, f"- 预检 {review['preflight_health']}，引擎 {review['engine_health']}，"
                         f"本轮交付 {review['review_health']}。"
                         + ("已通过局部复核恢复本轮请求。" if review["local_recovery"] else ""))
    if review.get("mode")=="ENGINE_ONLY":
        lines.insert(-2, "- 本次为引擎单方诊断。")
    if review.get("other_table_reads"):
        lines.insert(-2, "- 其他源表的取键位置数：" + "、".join(
            f"{_cell(table)}（{count}）" for table, count in review["other_table_reads"].items()) + "。")
    requested_rows = []
    for column in requested_columns:
        if requested_paths:
            for path in requested_paths:
                entry = indexed.get((column, path))
                if entry:
                    requested_rows.append((column, path, LABELS[entry["status"]],
                                           entry["reason"], entry["id"]))
                else:
                    requested_rows.append((column, path, "待确认", "本轮未取得该指定项的判定条目", None))
        else:
            column_facts = [f for f in facts if f["column"] == column]
            relevant = [e for e in entries if e["column"] == column]
            whole = any(f["kind"] in WHOLE_KINDS for f in column_facts)
            detail = "存在整值依赖" if whole else "已评 {} 个具体路径，整列其余范围待核对".format(len(relevant))
            refs = [f["display_id"] for f in column_facts] + [e["id"] for e in relevant]
            requested_rows.append((column, "列级", "保留" if whole else "按路径评审", detail,
                                   "、".join(refs)))
    _table(lines, ("指定列", "指定路径或范围", "结论", "说明", "证据"), requested_rows)
    if not requested_columns and not requested_paths:
        lines.extend(["未指定。", ""])
    elif requested_paths and not requested_columns:
        lines.extend(["需补充指定路径对应的源列。", ""])

    lines.append("## 保留项")
    rows = [(f["column"], "整列", FACTS[f["kind"]],
             f.get("output") or REASONS.get(f.get("reason"), "最终投影"), f["display_id"])
            for f in facts if f["kind"] in WHOLE_KINDS]
    for e in entries:
        if e["status"] == "KEEP":
            roles = list(dict.fromkeys(REASONS.get(x.get("reason"), x.get("reason", ""))
                                       for x in e.get("evidence", [])))
            rows.append((e["column"], e["path"], e["reason"], "、".join(roles), e["id"]))
    _table(lines, ("列", "路径或范围", "保留原因", "消费位置", "证据"), rows)
    if not rows:
        lines.extend(["本轮无已确认保留项。", ""])

    lines.append("## 待确认项")
    rows = []
    for e in entries:
        if e["status"] == "UNKNOWN":
            rows.append((e["column"], e["path"], e["reason"],
                         "、".join(_gap(g) for g in e.get("gaps", [])), e["id"]))
    rows.extend((f["column"], "列级", FACTS["opaque"], "取得同版本定义并关联该实参", f["display_id"])
                for f in facts if f["kind"] == "opaque")
    rows.extend((f["column"], "列级", FACTS["root_gap"], "核对整列到最终结果的表达式", f["display_id"])
                for f in facts if f["kind"] == "root_gap")
    _table(lines, ("列", "路径或范围", "已知情况", "待核对", "证据"), rows)
    if not rows:
        lines.extend(["本轮无已登记的逐键或列级待确认项。", ""])
    if gaps:
        lines.extend(["覆盖缺口：" + "、".join(_cell(_gap(g)) for g in gaps) + "。", ""])

    lines.append("## 本任务可剪候选")
    rows = []
    for e in entries:
        if e["status"] == "PRUNE":
            origin = e.get("path_source") or (
                "用户指定" if e["path"] in requested_paths else
                "SQL 读点" if e.get("occurrence_ids") else "引擎候选")
            rows.append((e["column"], e["path"], e["reason"], origin, e["id"]))
    _table(lines, ("列", "路径", "依据", "路径来源", "证据"), rows)
    if not rows:
        lines.extend(["本轮无可确认的可剪候选。", ""])
    lines.extend(["可剪候选仅适用于本次输入、任务产出和列出的路径。", "", "## 证据册", "",
                  "分析 SQL SHA-256：" + _cell(review.get("sql_sha256")) + "。"])
    if review.get("original_sha256") and review["original_sha256"] != review.get("sql_sha256"):
        lines.append("原始 SQL SHA-256：" + _cell(review["original_sha256"]) + "。")

    rows = []
    for e in entries:
        consumption = ["{} {} ({})".format(_line(x.get("line")), x.get("path") or "路径待核对",
                                            REASONS.get(x.get("reason"), x.get("reason", "")))
                       for x in e.get("evidence", [])]
        states = "{} → {}".format(e.get("engine_status") or "未返回", e["status"])
        rows.append((e["id"], e["column"], e["path"], states, "、".join(e.get("occurrence_ids", [])),
                     "；".join(consumption), " / ".join(s for s in (
                         _record(e),*e.get("local_refs",()),e.get("decision_ref"),e.get("evidence_source")) if s)))
    _table(lines, ("编号", "列", "路径", "引擎 → 最终", "原文读点", "引擎证据位置", "运行记录"), rows)
    if points:
        lines.append("**分析 SQL 中的取键位置**")
        rows = [(p["id"], p.get("column"), p.get("path"), _line(p.get("line")), p.get("start"),
                 p.get("sql"), ("函数实参 / " + (p.get("output") or p["role"])
                                if p.get("path_kind") == "written_argument" else p.get("role")))
                for p in points.values()]
        _table(lines, ("读点", "源列", "路径", "行", "字符偏移（0 起）", "表达式", "局部用途"), rows)
    if facts:
        lines.append("**列级消费位置**")
        _table(lines, ("编号", "列", "程序识别的使用方式", "分析 SQL 行", "表达式"),
               [(f["display_id"], f["column"], FACTS[f["kind"]], _line(f.get("line")),
                 f.get("sql")) for f in facts])
    if review.get("unbound"):
        lines.append("**已找到调用，源列待核对**")
        _table(lines, ("读点", "原文输入", "调用中的路径", "分析 SQL 行", "原文调用", "局部用途"),
               [(p.get("id"), p.get("raw_column"), p.get("input_path"), _line(p.get("line")),
                 p.get("sql"), p.get("role")) for p in review["unbound"]])

    if review.get("mode") == "DUAL_REVIEW":
        lines.extend(["## 逐项发现与核验记录", "",
                      "原始预判、后续补查及引擎证据的位置见 comparison.json。"])
        labels={"CONFIRMED":"证实","REFUTED":"证伪","UNRESOLVED":"待确认","NO_AGENT_CLAIM":"无确定预判",
                "AGENT_EVIDENCE":"采用 Agent 实证","LOCAL_VERIFIED":"局部引擎与原任务证据已核验"}
        _table(lines,("列 / 路径","Agent 初判","引擎初判","初判复核后","点名复判","核验结果","证据"),
               [(c["column"]+" / "+c["path"],c["agent_status"] or "未提出",c["baseline_status"] or "未返回",
                 c.get("baseline_effective_status"),
                 c["final_status"] if c["verification"]=="LOCAL_RECHECK" else "SQLGlot 定位" if c["verification"]=="LOCAL_BINDING" else
                 c["engine_status"] if c["verification"]=="EXPLICIT_RECHECK" else ("复用初判" if c["verification"]=="BASELINE" else "未获复判"),
                 labels[c["verdict"]],c.get("entry_id")) for c in review["comparison"]])
    checks = review.get("checks") or []
    if checks:
        lines.append("## 补证记录与后续分工")
        buckets = {"已取得": "已取得", "A": "A · Agent 可补",
                   "B": "B · 已查未取得", "C": "C · 待用户协助"}
        for bucket, title in buckets.items():
            group = [c for c in checks if c.get("bucket") == bucket]
            if not group:
                continue
            lines.extend(["", "**" + title + "**"])
            _table(lines, ("列", "路径", "材料或查询来源", "已查明的事实", "下一步"),
                   [(c.get("column"), c.get("path"), c.get("source"), c.get("finding"),
                     c.get("next")) for c in group])
    elif gaps or has_unknown:
        lines.extend(["## 后续分工", "",
                      "Agent 优先核对上面会改变当前判定的缺口，取得材料后按原源列和路径复核。"])
    return "\n".join(lines).rstrip() + "\n"
