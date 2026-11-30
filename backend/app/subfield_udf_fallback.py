"""Opt-in UDF evidence lookup followed by the existing local pruning engine."""
from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re

import httpx
from sqlglot import Dialect
from sqlglot.errors import SqlglotError

from app.services.subfield import statement_parts
from app.services.subfield_result_parser import _MACRO, _read_external_macros


_REGISTER = re.compile(r"CREATE\s+TEMPORARY\s+FUNCTION\s+(\w+)\s+AS\s+'([\w.$]+)'", re.I)
_SIMPLE_PATH = re.compile(r"\$(?:\.[A-Za-z0-9_]+)+")
_MAX_SOURCE = 24_000


def _chunks(sql):
    for i, (tokens, end, _) in enumerate(statement_parts(sql, "hive", reliable=True), 1):
        yield i, sql[tokens[0].start:end].strip()


def _known_macros(text):
    found = {}
    for _, statement in _chunks(text):
        match = _MACRO.fullmatch(statement)
        if match:
            name = match[1].lower()
            found[name] = None if name in found else statement + ";"
    return found


def _decisions(result):
    return {(row.get("source"), row.get("column"), row.get("path")): row["status"]
            for row in result.get("pruning", {}).get("entries", [])}


def _model_hints(model, text, calls, name, origin):
    try:
        reads = model({"function": name, "argument_slots": sorted({a["argument_slot"] for a in calls}),
                       "implementation": text}).get("reads", [])
    except (httpx.HTTPError, httpx.InvalidURL, ValueError, TypeError, KeyError, AttributeError):
        return []
    lines = text.splitlines()
    hints = []
    for row in reads if isinstance(reads, list) else []:
        if not isinstance(row, dict):
            continue
        arg, path, line = row.get("argument"), row.get("path"), row.get("line")
        if (type(arg) is not int or not isinstance(path, str) or not _SIMPLE_PATH.fullmatch(path)
                or type(line) is not int or not 1 <= line <= len(lines)):
            continue
        excerpt = lines[line - 1]
        if not all(json.dumps(key) in excerpt or f"'{key}'" in excerpt for key in path[2:].split(".")):
            continue
        for call in calls:
            source = call["source"]
            if call["argument_slot"] == arg and source.get("path") == "$":
                hint = {**origin, "line": line, "path": path, "argument": arg,
                        "source": source["source"], "column": source["column"],
                        "sql_line": call["call_position"].get("line"), "formal": False}
                if hint not in hints:
                    hints.append(hint)
    return hints


def recover_udf(request, original, catalog, root, *, post, model=None):
    """Use a same-run catalog, never a model-generated UDF body."""
    baseline = _decisions(original)
    result = {"status": "NO_SOURCE", "recovered_keep": 0, "result": original, "sources": [], "hints": []}
    if (request.get("dialect") != "hive" or request.get("udf_sql") or "UNKNOWN" not in baseline.values()):
        return {**result, "status": "NOT_NEEDED"}
    relevant = {(source, col) for (source, col, _), verdict in baseline.items() if verdict == "UNKNOWN"}
    calls_by_name = {}
    for call in original.get("opaque_call_arguments", []):
        s = call.get("source", {})
        if (s.get("source"), s.get("column")) in relevant:
            calls_by_name.setdefault(call["callee"], []).append(call)
    bindings = {}
    try:
        for pos, stmt in _chunks(request["sql"]):
            if match := _REGISTER.fullmatch(stmt):
                bindings.setdefault(match[1].lower(), []).append((pos, match[2]))
    except SqlglotError:
        return result

    definitions = []
    for name, calls in calls_by_name.items():
        registered = bindings.get(name, [])
        if len(registered) != 1 or any(call["statement"] <= registered[0][0] for call in calls):
            continue
        matches = [entry for entry in catalog if entry.get("name", "").lower() == name
                   and entry.get("registered_class") == registered[0][1]
                   and entry.get("version", "").strip()]
        if len(matches) != 1:
            continue
        item = matches[0]
        path = root / item["file"]
        try:
            with path.open("rb") as file:
                data = file.read(_MAX_SOURCE + 1)
            if len(data) > _MAX_SOURCE:
                continue
            text = data.decode("utf-8-sig")
        except (OSError, UnicodeError):
            continue
        origin = {"function": name, "version": item["version"], "file": item["file"],
                  "sha256": sha256(data).hexdigest()}
        if path.suffix.lower() == ".sql":
            try:
                body = _known_macros(text).get(name)
                macros, complete = _read_external_macros(body, Dialect.get_or_raise("hive"), True)
            except SqlglotError:
                continue
            if body and complete and macros.get(name) is not None:
                definitions.append(body)
                result["sources"].append(origin)
        elif model is not None:
            result["hints"].extend(_model_hints(model, text, calls, name, origin))
            model = None  # One model use for this run; no call for locally parseable SQL.
    if not definitions:
        return {**result, "status": "SOURCE_EVIDENCE" if result["hints"] else "NO_SOURCE"}
    replay = post({**request, "udf_sql": "\n".join(definitions)})
    after = _decisions(replay)
    if any(after.get(key) != old for key, old in baseline.items() if old != "UNKNOWN"):
        return {**result, "status": "NO_IMPROVEMENT"}
    gains = sum(old == "UNKNOWN" and after.get(key) == "KEEP" for key, old in baseline.items())
    return {**result, "result": replay if gains else original,
            "status": "RECOVERED" if gains else "NO_IMPROVEMENT", "recovered_keep": gains}


def main():
    from app.subfield_batch import _post_lineage
    from app.subfield_blocker_assist import configured_chat

    parser = argparse.ArgumentParser(description="仅为卡住的 Hive UDF 匹配同版源码，重走本机正式分析。")
    parser.add_argument("request", type=Path)
    parser.add_argument("catalog", type=Path)
    parser.add_argument("--use-model", action="store_true")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 到 65535 之间。")
    request = json.loads(args.request.read_text(encoding="utf-8-sig"))
    catalog = json.loads(args.catalog.read_text(encoding="utf-8-sig"))
    chat = configured_chat() if args.use_model else None

    def post(payload):
        code, body = _post_lineage(args.port, payload)
        if code != 200:
            parser.exit(2, f"正式接口返回 HTTP {code}，未采纳补证。\n")
        return body

    def model(payload):
        return chat("Find explicit JSON reads that affect this UDF's result. Return only JSON "
                    '{"reads":[{"argument":1,"path":"$.literal.path","line":3}]}. '
                    "Use 1-based argument and implementation line numbers. If not evidenced, omit it.",
                    payload, max_tokens=320)

    result = recover_udf(request, post(request), catalog, args.catalog.parent, post=post, model=model if chat else None)
    print(json.dumps(result, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()
