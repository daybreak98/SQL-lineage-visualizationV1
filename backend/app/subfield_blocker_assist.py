"""Optional, read-only triage for an already finished subfield analysis."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

import httpx


_ACTIONS = {
    "PARSE_ERROR": "先确认 Spark/Hive 方言；如果是模板，补渲染后实际提交的完整 SQL，再按报错行重跑。",
    "SQL_TOO_LONG": "按已有任务标记拆成完整任务；没有标记时提供独立任务的原样 SQL，不按分号硬拆。",
    "UNKNOWN_FUNCTION": "先核对函数名和执行版本；如果是自定义函数，补同版本的输入字段与输出字段依赖。",
    "NO_KEY_INVENTORY": "补对应表和 JSON 列的同版本键目录，再请求剪枝判断；不要把点名路径当成完整清单。",
    "SESSION_SETTING_UNVERIFIED": "核对实际运行的相关会话设置；提供已生效的值或同一次运行的最终 SQL。",
}
_GAP_ALIASES = {
    "PATH_NOT_IN_KEY_INVENTORY": "NO_KEY_INVENTORY",
    "WHOLE_UDF_UNRESOLVED": "UNKNOWN_FUNCTION",
}


def _sql_length_error(report):
    details = report.get("detail")
    return isinstance(details, list) and any(
        isinstance(error, dict) and error.get("type") == "string_too_long"
        and isinstance(error.get("loc"), list) and error["loc"][-1:] == ["sql"]
        for error in details
    )


def recover_export(report, request, post):
    """Retry only a length-rejected ordinary export on a trusted local callback."""
    from app.subfield_batch import MAX_EXPORT_BYTES, MAX_SQL_CHARS, _task_slices, analyze_export

    def skipped(reason):
        return {"status": "NOT_RETRIED", "reason": reason}

    if not _sql_length_error(report):
        return skipped("原报告不是 SQL 长度超限；保持原样。")
    if not isinstance(request, dict) or not request.keys() <= {"sql", "dialect", "source_schemas"}:
        return skipped("只重试普通血缘请求；含剪枝、模板或额外输入的请求保持原样。")
    sql, dialect, schemas = request.get("sql"), request.get("dialect", "spark"), request.get("source_schemas")
    if (not isinstance(sql, str) or not MAX_SQL_CHARS < len(sql) <= MAX_EXPORT_BYTES
            or len(sql.encode("utf-8")) > MAX_EXPORT_BYTES or dialect not in ("spark", "hive")
            or (schemas is not None and not isinstance(schemas, dict))):
        return skipped("原请求不符合批量重试范围。")
    tasks = list(_task_slices(sql, dialect))
    if len(tasks) < 2 or any("dag_id" not in task or len(part) > MAX_SQL_CHARS for task, part in tasks):
        return skipped("未确认多任务边界，或某个单任务仍超限；不拆分。")
    result = analyze_export(sql, dialect, post, source_schemas=schemas)
    states = [task["status"] for task in result["tasks"]]
    status = ("RECOVERED" if all(state == "ANALYZED" for state in states)
              else "PARTIAL" if any(state in ("ANALYZED", "PARTIAL") for state in states) else "RETRY_FAILED")
    return {"status": status, "result": result}

def _diagnostics(report):
    def collect(data, offset):
        for unknown in data.get("unknowns") or []:
            yield unknown.get("code"), (unknown.get("position") or {}).get("line"), offset
        for entry in (data.get("pruning") or {}).get("entries") or []:
            if entry.get("status") != "UNKNOWN":
                continue
            line = next((e["line"] for e in entry.get("evidence") or [] if type(e.get("line")) is int), None)
            codes = {_GAP_ALIASES.get(code, code) for code in entry.get("gaps") or [] if isinstance(code, str)}
            for code in codes:
                yield code, line, offset

    if _sql_length_error(report):
        yield "SQL_TOO_LONG", None, 0
    if "tasks" not in report:
        yield from collect(report, 0)
        return
    for task in report.get("tasks") or []:
        start = task.get("start_line")
        offset = start - 1 if type(start) is int and start > 0 else 0
        if task.get("status") == "SQL_TOO_LONG":
            yield "SQL_TOO_LONG", 1, offset
        if isinstance(task.get("analysis"), dict):
            yield from collect(task["analysis"], offset)


def advise(report, *, rank=None):
    """Create a separate report. No patching, resubmission, or formal decisions."""
    counts = Counter()
    lines = defaultdict(set)
    for code, line, offset in _diagnostics(report):
        if not isinstance(code, str) or code not in _ACTIONS:
            continue
        counts[code] += 1
        if type(line) is int and line > 0:
            lines[code].add(line + offset)
    order = [code for code in _ACTIONS if code in counts]
    source = "rules"
    if rank is not None and len(order) > 1:
        try:
            proposed = rank([{"code": code, "count": counts[code]} for code in order])
            if (isinstance(proposed, list) and len(proposed) == len(order)
                    and all(isinstance(code, str) for code in proposed) and set(proposed) == set(order)):
                order, source = proposed, "model"
        except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, IndexError):
            pass
    return {
        "source": source,
        "suggestions": [
            {"code": code, "count": counts[code], "lines": sorted(lines[code])[:5], "next_step": _ACTIONS[code]}
            for code in order
        ],
    }


def configured_chat(environ=None, *, transport=None):
    """Build a chat-completions adapter without calling it or logging its credentials."""
    env = os.environ if environ is None else environ
    url, model, key = (env.get(f"LINEAGE_ASSIST_{name}", "").strip()
                       for name in ("ENDPOINT", "MODEL", "API_KEY"))
    if not (url and model and key):
        return None
    try:
        parsed = urlsplit(url)
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.fragment):
            return None
    except ValueError:
        return None

    def chat(system, payload, *, max_tokens=160):
        request = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(payload)},
            ],
        }
        with httpx.Client(timeout=4.0, follow_redirects=False, trust_env=False, transport=transport) as client:
            response = client.post(url, headers={"Authorization": f"Bearer {key}"}, json=request)
            response.raise_for_status()
            return json.loads(response.json()["choices"][0]["message"]["content"])

    return chat


def configured_ranker(environ=None, *, transport=None):
    chat = configured_chat(environ, transport=transport)
    if chat is None:
        return None

    def rank(blockers):
        return chat("Prioritize fixes that unblock SQL analysis before missing pruning evidence. "
                    "Return only a JSON object with the key order containing every supplied blocker code exactly once. "
                    "Never add codes, SQL or pruning decisions.", {"blockers": blockers})["order"]

    return rank

def main():
    parser = argparse.ArgumentParser(description="只读整理解析卡点，不改原结论。")
    parser.add_argument("report", type=Path, help="亚字段血缘 API 或批量 CLI 的原 JSON 回包")
    parser.add_argument("--use-model", action="store_true", help="主动启用已配置的模型，只发送卡点代码和次数")
    parser.add_argument("--recover-export", type=Path, help="显式重试：传入原始普通血缘请求 JSON，仅处理已确认的多任务超限")
    parser.add_argument("--port", type=int, default=8000, help="只用于重试的本机分析服务端口")
    args = parser.parse_args()
    if args.recover_export and not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 到 65535 之间。")
    try:
        report = json.loads(args.report.read_text(encoding="utf-8-sig"))
        if not isinstance(report, dict):
            raise ValueError
        result = advise(report, rank=configured_ranker() if args.use_model else None)
        if args.recover_export:
            from app.subfield_batch import _post_lineage
            original = json.loads(args.recover_export.read_text(encoding="utf-8-sig"))
            result["recovery"] = recover_export(report, original, lambda payload: _post_lineage(args.port, payload))
    except (OSError, ValueError, AttributeError, TypeError):
        parser.error("无法读取有效的分析报告 JSON。")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
