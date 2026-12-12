"""Replay exact scalar placeholders from an instance parameter export. No template evaluation."""
import re
from bisect import bisect_right

from sqlglot import Dialect
from sqlglot.tokens import TokenType
from scan_sql import TEMPLATE, _marker_rows

VALUE = re.compile(r"[\w.$:/ +\[\]-]*\Z")
IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z", re.ASCII)

def replay(sql, dialect, values):
    if not isinstance(values, dict) or not values:
        raise ValueError("参数须为非空 JSON 对象，键为原文中完整占位符，值为实际实例的字符串")
    if any(not isinstance(k,str) or not TEMPLATE.fullmatch(k) or not isinstance(v,str)
           for k,v in values.items()):
        raise ValueError("参数映射须以完整占位符为键、以字符串为值")
    tokens=Dialect.get_or_raise(dialect).tokenize(sql)
    starts=[t.start for t in tokens]
    changes=[]
    used=set()
    for m in _marker_rows(sql,tokens,True):
        key=m["text"]
        if key.startswith("{%"):
            raise ValueError("条件或循环模板需使用实际编译 SQL")
        if m["context"]=="comment":
            continue
        if key not in values:
            raise ValueError("参数记录缺少原文占位符："+key)
        i=bisect_right(starts,m["start"])-1
        token=tokens[i] if i>=0 else None
        value=values[key]
        # Accept only an entire quoted literal or an entire backtick-quoted identifier.
        # Guard the original quotes and the replacement alphabet before editing.
        if token is None or token.start!=m["start"]-1 or token.end!=m["end"]:
            raise ValueError("仅支持占满一个单引号值或反引号标识符的参数："+key)
        quoted=sql[token.start:token.end+1]
        string_ok=(token.token_type==TokenType.STRING and quoted=="'"+key+"'" and VALUE.fullmatch(value))
        name_ok=(token.token_type==TokenType.IDENTIFIER and quoted=="`"+key+"`" and IDENTIFIER.fullmatch(value))
        if not (string_ok or name_ok):
            raise ValueError("参数位置或取值超出受支持的字面量、标识符格式："+key)
        used.add(key)
        changes.append((m["start"],m["end"],value))
    if used!=set(values):
        raise ValueError("参数清单含本 SQL 未使用的占位符："+", ".join(sorted(set(values)-used)))
    for start,end,value in reversed(changes):
        sql=sql[:start]+value+sql[end:]
    return sql
