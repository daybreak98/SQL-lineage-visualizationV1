"""Verify an Agent's proposed analysis input against a complete transport or independent receipt.

source_ref is an intake reference, or {"source_ref": ..., "attestation": ...} supplied
by the caller from an independent source. Prepared input is checked before engine preflight.
"""
from bisect import bisect_right
from hashlib import sha256
import json
import re
import unicodedata


def _json_lines(raw):
    """Decode a JSON array of physical SQL lines and retain each item's source line."""
    decoder = json.JSONDecoder()
    white = re.compile(r"[ \t\r\n]*")
    pos = white.match(raw).end()
    if raw[pos:pos + 1] != "[":
        raise ValueError("原件应为逐行 SQL 的 JSON 数组")
    pos = white.match(raw, pos + 1).end()
    offsets = [m.start() for m in re.finditer("\n", raw)]
    rows, locations = [], []
    while True:
        if raw[pos:pos + 1] != '"':
            raise ValueError("每个 JSON 数组成员须为一行 SQL 字符串")
        line, end = decoder.raw_decode(raw, pos)
        if "\r" in line or "\n" in line:
            raise ValueError("一项中含内嵌换行，不符合逐行导出格式")
        rows.append(line)
        locations.append(bisect_right(offsets, pos) + 1)
        pos = white.match(raw, end).end()
        if raw[pos:pos + 1] == "]":
            if white.match(raw, pos + 1).end() != len(raw):
                raise ValueError("JSON 数组后还有其他内容")
            break
        if raw[pos:pos + 1] != ",":
            raise ValueError("JSON 数组缺少成员分隔符")
        pos = white.match(raw, pos + 1).end()
    return "\n".join(rows), locations


_NUMBERED = re.compile(r" *([0-9]+)(\t| \| )([^\r\n]*)(\r?\n)?\Z")


def _numbered_lines(raw):
    """Remove only a continuous, explicit export gutter; preserve SQL bytes and EOLs."""
    rows, locations = [], []
    separator = None
    for i, line in enumerate(raw.splitlines(keepends=True), 1):
        match = _NUMBERED.fullmatch(line)
        if not match or int(match[1]) != i:
            raise ValueError("导出行号须从 1 连续编号，并使用制表符或空格竖线空格分隔")
        if separator is not None and separator != match[2]:
            raise ValueError("导出行号分隔符中途发生变化")
        separator = match[2]
        rows.append(match[3] + (match[4] or ""))
        locations.append(i)
    if not rows:
        raise ValueError("导出原件为空")
    return "".join(rows), locations


def _fenced_sql(raw, dialect):
    """Remove one SQL fence only. The SQL includes the EOL before the closing fence."""
    lines = raw.splitlines(keepends=True)
    nonblank = [i for i, line in enumerate(lines) if line.strip()]
    if len(nonblank) < 3:
        raise ValueError("需要单个完整且含 SQL 的 Markdown 代码块")
    first, last = nonblank[0], nonblank[-1]
    stated = re.fullmatch(r" {0,3}(`{3,}|~{3,})[ \t]*(sql|hql|hive|hivesql|spark|sparksql)[ \t]*",
                          lines[first].rstrip("\r\n"), re.I)
    if not stated:
        raise ValueError("开头须为有 SQL 语言标记的围栏，外围只允许空白")
    marker, language = stated[1], stated[2].casefold()
    tagged_dialect = {"hql": "hive", "hive": "hive", "hivesql": "hive",
                      "spark": "spark", "sparksql": "spark"}.get(language)
    if tagged_dialect and tagged_dialect != dialect:
        raise ValueError("Markdown 围栏的语言标记与本次 SQL 方言不同")
    closed = re.fullmatch(r" {0,3}(`{3,}|~{3,})[ \t]*", lines[last].rstrip("\r\n"))
    if not closed or closed[1][0] != marker[0] or len(closed[1]) < len(marker):
        raise ValueError("末尾须为匹配的围栏，外围只允许空白")
    body = lines[first + 1:last]
    if any(re.match(r" {0,3}(?:`{3,}|~{3,})", line) for line in body):
        raise ValueError("当前只接受一个代码块，检测到其他围栏")
    if any(i < len(lines) - 1 and not line.endswith("\n") for i, line in enumerate(lines)):
        raise ValueError("代码块使用了无法映射的换行符")
    return "".join(body), list(range(first + 2, last + 1))


def _statements(text, dialect, line_map):
    """Physical non-comment token spans only; parsing/semantic coverage belongs to the engine."""
    from sqlglot import Dialect
    from sqlglot.tokens import TokenType

    tokens = Dialect.get_or_raise(dialect).tokenize(text)
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    result = []
    first = last = None
    for token in tokens + [None]:
        if token is not None and token.token_type != TokenType.SEMICOLON:
            if first is None:
                first = token
            last = token
            continue
        if first is None:
            continue
        end = token.end + 1 if token is not None else last.end + 1
        line_start = bisect_right(starts, first.start)
        line_end = bisect_right(starts, end - 1)
        result.append({"statement": len(result) + 1, "start": first.start, "end": end,
                       "sha256": sha256(text[first.start:end].encode("utf-8")).hexdigest(),
                       "clean_lines": [line_start, line_end],
                       "raw_lines": [line_map[line_start - 1], line_map[line_end - 1]]
                       if line_map is not None else None})
        first = last = None
    return result


def _source_edits(raw, edits, dialect):
    """Replay Agent-supplied token values or typographic punctuation at exact source sites."""
    from app.services.subfield_result_parser import _LEXICAL
    from sqlglot import Dialect
    if not isinstance(edits, list) or not edits:
        raise ValueError("source_edits 需要 edits 数组")
    lines = raw.splitlines(keepends=True)
    offsets = [0]
    for line in lines:
        offsets.append(offsets[-1] + len(line))
    quoted = list(_LEXICAL.finditer(raw))
    replacements = []
    for item in edits:
        if not isinstance(item, dict):
            raise ValueError("每处替换须提供原文行、原值、实际值及来源")
        line, old, new = item.get("line"), item.get("before"), item.get("after")
        if (type(line) is not int or not 1 <= line <= len(lines) or not isinstance(old, str)
                or not old or not isinstance(new, str) or not new or any(c in old+new for c in "\r\n\x00")
                or not isinstance(item.get("source"), str) or not item["source"].strip()):
            raise ValueError("检查替换行号、单行文本和同版材料来源")
        start = item.get("start")
        if start is None and lines[line-1].count(old) == 1:
            start = offsets[line-1] + lines[line-1].index(old)
        if (type(start) is not int or not offsets[line-1] <= start < offsets[line]
                or not raw.startswith(old,start) or start + len(old) > offsets[line]):
            raise ValueError("替换位置不唯一或原文不符，可给出从零开始的字符偏移 start")
        span = next((m for m in quoted if m.start() <= start < m.end()), None)
        inside = span.lastgroup if span else None
        if inside == "comment":
            raise ValueError("注释无需改写")
        if item.get("kind") == "punctuation":
            valid = (inside is None and len(old)==len(new)==1 and old!=new and new in ",.()=<>+"
                     and unicodedata.normalize("NFKC",old)==new)
        else:
            # The Agent supplies the real value. No scheduler expression is evaluated here.
            symbolic = re.fullmatch(r"\$\{[^{}]+\}|#\{[^{}]+\}|\{\{[^{}]+\}\}|@[\w.-]+@|\$[A-Za-z_]\w*",old)
            if inside == "quoted":
                valid = (start + len(old) < span.end() and span.group()[0] in "'\x22`"
                         and re.fullmatch(r"[\w.$:/ +\[\]-]+",new))
            elif item.get("kind") == "identifier":
                valid = re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*",new)
            else:
                tokens = Dialect.get_or_raise(dialect).tokenize(new)
                valid = (len(tokens)==1 and tokens[0].token_type.name in ("NUMBER","STRING","TRUE","FALSE","NULL")
                         and tokens[0].start==0 and tokens[0].end+1==len(new))
            valid = valid and symbolic and item.get("kind") in ("scalar","identifier")
        if not valid:
            raise ValueError("替换应为有来源的参数值、标识符或等价的全角 SQL 标点")
        replacements.append((start,start+len(old),new))
    pieces, previous = [], 0
    for start, end, new in sorted(replacements):
        if start < previous:
            raise ValueError("替换区间重叠")
        pieces.extend((raw[previous:start],new))
        previous = end
    return "".join([*pieces,raw[previous:]]), list(range(1,len(lines)+1))


def verify_agent_clean(raw_bytes, clean_bytes, manifest, source_ref):
    """Return a verdict and provenance for the proposed clean SQL; never execute it."""
    raw_hash = sha256(raw_bytes).hexdigest()
    clean_hash = sha256(clean_bytes).hexdigest()
    reference = source_ref.get("source_ref") if isinstance(source_ref, dict) else source_ref
    result = {"accepted": False, "mode": "diagnostic", "raw_sha256": raw_hash,
              "clean_sha256": clean_hash, "line_map": None, "statements": [],
              "source_ref": reference, "reason": "", "coverage": "unverified"}

    def diagnostic(message):
        result["reason"] = message
        return result

    if not isinstance(manifest, dict):
        return diagnostic("缺清洗说明")
    if not isinstance(reference, str) or not reference.strip() or reference != manifest.get("source_ref"):
        return diagnostic("清洗说明与当前任务来源不符")
    if manifest.get("raw_sha256") != raw_hash or manifest.get("clean_sha256") != clean_hash:
        return diagnostic("清洗说明中的原件或分析副本摘要不符")
    mode = manifest.get("mode")
    result["requested_mode"] = mode
    dialect = manifest.get("dialect", "hive")
    if dialect not in ("hive", "spark"):
        return diagnostic("清洗说明使用了未支持的 SQL 方言")
    try:
        clean = clean_bytes.decode("utf-8")
        if not clean.strip() or "\x00" in clean:
            return diagnostic("分析副本缺少有效 SQL 文本")
        line_map = None
        if mode in ("json_lines", "numbered_lines", "fenced_sql", "source_edits"):
            raw = raw_bytes.decode("utf-8-sig")
            if mode == "source_edits":
                expected, line_map = _source_edits(raw,manifest.get("edits"),dialect)
            elif mode == "fenced_sql":
                expected, line_map = _fenced_sql(raw, dialect)
            else:
                transform = _json_lines if mode == "json_lines" else _numbered_lines
                expected, line_map = transform(raw)
            if expected.encode("utf-8") != clean_bytes:
                return diagnostic("从原件重放得到的完整 SQL 与 Agent 副本逐字节不一致")
            coverage = "full_replayed_edits" if mode=="source_edits" else "full_replayed_bytes"
            reason = "按原文位置和提供的来源重放，完整 SQL 与分析副本逐字节一致"
        elif mode == "source_attested":
            receipt = source_ref.get("attestation") if isinstance(source_ref, dict) else None
            if (not isinstance(receipt, dict) or receipt.get("kind") != "scheduler_compiled_sql"
                    or receipt.get("source_ref") != reference or receipt.get("sha256") != clean_hash):
                return diagnostic("缺独立取得且与该副本摘要相符的调度编译制品记录")
            fields = ("task_id", "version", "instance_id", "artifact_ref")
            for name in fields:
                value = receipt.get(name)
                if not isinstance(value, str) or not value.strip() or manifest.get(name) != value:
                    return diagnostic("调度制品的任务、版本、实例或制品标识不匹配：" + name)
            result["attestation"] = {k: receipt[k] for k in ("kind", "source_ref", *fields, "sha256")}
            coverage = "full_instance_artifact"
            reason = "副本匹配独立取得的同版本实例编译制品，结论适用于该实例，原件等价性待核实"
        else:
            return diagnostic("当前清洗仅作为诊断假设，需格式重放或独立实例制品")
        # For JSON arrays a trailing empty element encodes a final newline. Preserve its
        # source position in the transport, but omit the virtual line beyond EOF.
        if line_map is not None and clean.endswith("\n") and len(line_map) > clean.count("\n"):
            line_map = line_map[:-1]
        spans = _statements(clean, dialect, line_map)
        if not spans:
            return diagnostic("分析副本只有空白、注释或分隔符")
    except (ValueError, UnicodeError, RecursionError) as exc:
        return diagnostic("无法核验完整导出或清洗后的语句：" + str(exc))
    except Exception as exc:
        # SQLGlot tokenization errors are separate from an accepted byte transport.
        from sqlglot.errors import SqlglotError
        if not isinstance(exc, SqlglotError):
            raise
        return diagnostic("分析副本无法完整定位语句：" + str(exc))
    result.update(accepted=True, mode=mode, reason=reason, coverage=coverage,
                  line_map=line_map, statements=spans)
    return result
