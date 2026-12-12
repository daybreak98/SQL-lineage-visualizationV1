"""Offline ingestion of ETL scripts. Source and effective lines remain one-to-one."""
from __future__ import annotations

import csv
import io
import re

from app.services import subfield_result_parser as parser
from sqlglot import Dialect, parse
from sqlglot.errors import SqlglotError


_MARKER = re.compile(
    r"--[ \t]+#+[ \t]+任务[ \t]+([1-9]\d*)/([1-9]\d*)"
    r"(?:[ \t]*\|[ \t]*dagId:[ \t]*(\d+))?[ \t]*(?:#+)?[ \t\r]*")
_MARKER_LIKE = re.compile(r"--[ \t]+#+[ \t]+任务[ \t]+\d+/")


def _quoted_csv_rows(raw):
    """Require an exactly reversible, one-cell-per-line CSV representation."""
    decoded = []
    found = False
    for line in raw.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        if not body:
            decoded.append(ending)
            continue
        if not body.startswith('"') or not body.endswith('"'):
            return None
        try:
            fields = next(csv.reader([body], strict=True))
        except (csv.Error, StopIteration):
            return None
        if len(fields) != 1:
            return None
        check = io.StringIO(newline="")
        csv.writer(check, quoting=csv.QUOTE_ALL, lineterminator="\n").writerow(fields)
        if check.getvalue() != body + "\n":
            return None
        decoded.append(fields[0] + ending)
        found = True
    return "".join(decoded) if found else None


def _task_ranges(sql, dialect):
    markers = []
    for span in parser._LEXICAL.finditer(sql):
        if span.lastgroup != "comment" or (span.start() and sql[span.start()-1]!='\n'):
            continue
        comment = span.group()
        if not _MARKER_LIKE.match(comment):
            continue
        marker = _MARKER.fullmatch(comment)
        if not marker:
            return None
        ordinal,total,dag = marker.groups()
        markers.append((span.start(),int(ordinal),int(total),dag))
    if not markers:
        return [("1",0,len(sql))]
    if any(index!=seq or total!=len(markers)
           for index,(_,seq,total,_) in enumerate(markers,1)):
        return None
    dags = [m[3] for m in markers if m[3] is not None]
    if dags and (len(dags)!=len(markers) or len(set(dags))!=len(dags)):
        return None
    preamble = Dialect.get_or_raise(dialect).tokenize(sql[:markers[0][0]])
    if any(t.text for t in preamble):
        return None
    return [(dag or str(seq), start if i else 0, markers[i+1][0] if i+1<len(markers) else len(sql))
            for i,(start,seq,_,dag) in enumerate(markers)]


_TEMPLATE_START = re.compile(r"\$\{|#\{|\{\{|\{%|</?[#@]|\[/?[#@]")
_TEMPLATE_CONTROL = re.compile(r"\{%|</?[#@]|\[/?[#@]")
_KEY_FUNCTIONS = {"get_json_object", "json_tuple", "json_extract", "json_extract_scalar",
                  "json_query", "json_value", "from_json", "named_struct", "map",
                  "element_at", "try_element_at", "get"}
_CALENDAR_VALUE = re.compile(r"\{\{\s*(?:(?:ds_nodash|ds|hour|hourmin)\s*(?:[+-]\s*\d+)?|macros\.ds_add\(\s*ds\s*,\s*[+-]?\d+\s*\))\s*\}\}")


def _key_slot(name, slot):
    if name in {"map", "named_struct"}:
        return slot % 2 == 0
    return name == "[" or (name in _KEY_FUNCTIONS and slot >= 1)


def _key_arguments(sql, dialect):
    """Offsets of start tokens inside SQL JSON-key/schema or indexed expressions."""
    try:
        tokens = Dialect.get_or_raise(dialect).tokenize(sql)
    except (SqlglotError, ValueError):
        return None
    positions = {}
    stack = []
    previous = ""
    for token in tokens:
        kind = token.token_type.name
        if kind == "L_PAREN":
            stack.append([previous.casefold(), 0])
        elif kind == "L_BRACKET":
            stack.append(["[", 0])
        elif kind == "COMMA" and stack:
            stack[-1][1] += 1
        elif kind in ("R_PAREN","R_BRACKET"):
            if stack:
                stack.pop()
        elif any(_key_slot(name, slot) for name, slot in stack):
            positions[token.start] = (("get_json_object", 1) if ["get_json_object", 1] in stack
                                      else tuple(stack[-1]))
        previous = token.text
    return positions


def _template_sites(sql, dialect):
    """Active symbolic SQL, excluding recognized complete scalar literals and logical DB mappings."""
    if not _TEMPLATE_START.search(sql):
        return []
    key_args = None
    key_args_checked = False
    rows = []

    def record(start, context):
        rows.append({"start":start, "line":sql.count("\n", 0, start)+1, "context":context})

    previous = 0
    for m in parser._LEXICAL.finditer(sql):
        for marker in _TEMPLATE_START.finditer(sql, previous, m.start()):
            record(marker.start(), "sql")
        previous = m.end()
        value = m.group()
        kind = m.lastgroup
        if kind == "comment":
            # Template control blocks can remove executable SQL beyond this comment.
            for marker in _TEMPLATE_CONTROL.finditer(value):
                record(m.start()+marker.start(), "control")
            continue
        if kind == "template" and (value.startswith("{#") or parser._DB_TEMPLATE.fullmatch(value)):
            continue
        marker = _TEMPLATE_START.search(value)
        if not marker:
            continue
        if (kind == "quoted" and (value[0] == "'" or (dialect == "hive" and value[0] == '"'))
                and parser.symbolic_path_literal(value[1:-1])):
            if not key_args_checked:
                key_args = _key_arguments(sql,dialect)
                key_args_checked = True
            if key_args is not None and m.start() not in key_args and _CALENDAR_VALUE.fullmatch(value[1:-1]):
                continue
            if key_args is not None and key_args.get(m.start()) == ("get_json_object", 1):
                record(m.start()+marker.start(), "runtime_key")
                continue
        if kind == "quoted":
            context = "identifier" if value[0] in ('`','"') else "string_or_path"
        else:
            context = "control" if _TEMPLATE_CONTROL.match(value) else "sql"
        record(m.start()+marker.start(), context)
    for marker in _TEMPLATE_START.finditer(sql, previous):
        record(marker.start(), "sql")
    return rows


def _inspect(sql,dialect,udf_sql):
    try:
        fm = parser.inspect_freemarker(sql,dialect)
        statements,complete = parser.parse_result_statements(sql,dialect,udf_sql=udf_sql)
        count = len(statements)
    except (SqlglotError, ValueError, RecursionError) as exc:
        return "FAIL", False, 0, {"status":"failed","reason":"PARSER_EXCEPTION"}, [f"解析失败：{type(exc).__name__}"], True
    notes = []
    if fm["status"]=="failed":
        complete = False
        notes.append("FreeMarker 目标模板归一化失败："+str(fm.get("reason","UNSUPPORTED_SINK")))
    if not count:
        notes.append("输入未产生可供反向追踪的输出语句，需要核对任务原文或导出格式")
    elif not complete:
        notes.append("部分语句或会话语义未覆盖；已识别的局部读点仍可复核")
    needs_cleaning = not count or fm["status"] == "failed"
    if count and not complete and not needs_cleaning:
        try:
            parse(fm.get("normalized_sql") or sql, read=dialect)
        except (SqlglotError, ValueError, RecursionError):
            needs_cleaning = True
            notes.append("SQL 文本有无法解析的语句，可按原始来源定向还原")
    return ("FAIL" if not count else "OK" if complete else "PARTIAL"), bool(complete), count, fm, notes, needs_cleaning


def _examine(sql,dialect,udf_sql):
    try:
        ranges = _task_ranges(sql,dialect)
    except (SqlglotError, ValueError):
        ranges = None
    malformed = ranges is None
    if malformed:
        ranges=[("unresolved",0,len(sql))]
    parts=[]
    notes=[]
    cleaned=[]
    for task,lo,hi in ranges:
        text=sql[lo:hi]
        health, complete, count, fm, problems, retry = _inspect(text, dialect, udf_sql)
        scan_text = fm.get("normalized_sql") if fm.get("status") == "ok" else text
        unresolved = _template_sites(scan_text, dialect)
        if unresolved:
            health = "PARTIAL" if count else "FAIL"
            complete, retry = False, True
            offset = sql.count("\n", 0, lo)
            unresolved = [dict(site,start=lo+site["start"],line=offset+site["line"]) for site in unresolved]
            affected = "、".join(str(n) for n in dict.fromkeys(row["line"] for row in unresolved))
            problems.append(f"原文第 {affected} 行存在未实例化的标识符、取键、标量或控制模板，需取实际编译 SQL 或参数重放")
        if malformed:
            # Lost task boundaries also change function/view binding. Never reuse a cross-task proof.
            health,complete="FAIL",False
            problems=["导出任务的分隔标记不完整或前置内容不明，需核对每个原始任务"]+problems
        fm_public = {k:v for k,v in fm.items() if k!="normalized_sql"}
        parts.append({"id":task,"start":lo,"end":hi,"line_start":sql.count("\n",0,lo)+1,
                      "line_end":sql.count("\n",0,max(lo,hi-1))+1,"engine_health":health,
                      "complete":complete,"statement_count":count,"freemarker":fm_public,
                      "unresolved_template":bool(unresolved),"template_sites":unresolved,
                      "structural_template":any(site["context"] != "runtime_key" for site in unresolved),
                      "needs_agent_cleaning":retry or malformed,"notes":problems})
        notes.extend(f"任务 {task}：{n}" if len(ranges)>1 else n for n in problems)
        cleaned.append(scan_text)
    healths={part["engine_health"] for part in parts}
    overall="OK" if healths=={"OK"} else "FAIL" if healths=={"FAIL"} else "PARTIAL"
    fms=[p["freemarker"] for p in parts if p["freemarker"]["status"]!="absent"]
    fm=(fms[0] if len(fms)==1 else {"status":"failed" if any(f["status"]=="failed" for f in fms) else "ok",
                                     "tasks":fms} if fms else {"status":"absent"})
    return {"sql":sql,"scan_sql":"".join(cleaned),"line_map":list(range(1,sql.count("\n")+2)),
            "strategies":[],"engine_health":overall,"notes":notes,"task_ranges":parts,
            "statement_count":sum(p["statement_count"] for p in parts),"complete":overall=="OK",
            "unresolved_template":any(p["unresolved_template"] for p in parts),
            "freemarker":fm,"needs_agent_cleaning":overall=="FAIL" or any(
                p["needs_agent_cleaning"] for p in parts)}


def clean_for_review(raw,dialect,*,decode_container=True,udf_sql=None):
    """Preflight source and reverse-demand coverage. scan_sql is never a pruning input."""
    sql=raw.removeprefix("\ufeff")
    report=_examine(sql,dialect,udf_sql)
    strategies=["utf8_bom"] if sql!=raw else []
    if decode_container and report["engine_health"]=="FAIL":
        decoded=_quoted_csv_rows(sql)
        if decoded is not None and decoded!=sql:
            trial=_examine(decoded,dialect,udf_sql)
            if trial["engine_health"]!="FAIL":
                report=trial
                strategies.append("csv_single_cell_per_line")
    if report["freemarker"]["status"]=="ok":
        strategies.append("freemarker_sink")
    if len(report["task_ranges"])>1:
        strategies.append("independent_export_tasks")
    report["strategies"]=strategies
    return report
