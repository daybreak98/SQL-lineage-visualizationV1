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


def configured_ranker(environ=None, *, transport=None):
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

    def rank(blockers):
        request = {
            "model": model,
            "max_tokens": 160,
            "messages": [
                {"role": "system", "content": "Prioritize fixes that unblock SQL analysis before missing pruning evidence. "
                 "Return only a JSON object with the key order containing every supplied blocker code exactly once. "
                 "Never add codes, SQL or pruning decisions."},
                {"role": "user", "content": json.dumps({"blockers": blockers})},
            ],
        }
        with httpx.Client(timeout=4.0, follow_redirects=False, trust_env=False, transport=transport) as client:
            response = client.post(url, headers={"Authorization": f"Bearer {key}"}, json=request)
            response.raise_for_status()
            return json.loads(response.json()["choices"][0]["message"]["content"])["order"]

    return rank


def main():
    parser = argparse.ArgumentParser(description="只读整理解析卡点，不改原结论。")
    parser.add_argument("report", type=Path, help="亚字段血缘 API 或批量 CLI 的原 JSON 回包")
    parser.add_argument("--use-model", action="store_true", help="主动启用已配置的模型，只发送卡点代码和次数")
    args = parser.parse_args()
    try:
        report = json.loads(args.report.read_text(encoding="utf-8-sig"))
        if not isinstance(report, dict):
            raise ValueError
        result = advise(report, rank=configured_ranker() if args.use_model else None)
    except (OSError, ValueError, AttributeError, TypeError):
        parser.error("无法读取有效的分析报告 JSON。")
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
