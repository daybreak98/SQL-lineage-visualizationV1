"""Strict statement intake for final-output subfield analysis.

Only this analyzer consumes the normalized AST; the existing source evidence
endpoint continues to parse original SQL using its own provenance rules.
"""
from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, replace
import re

import sqlglot
from sqlglot import exp
from sqlglot.dialects import Dialect
from sqlglot.dialects.hive import Hive
from sqlglot.dialects.spark import Spark
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import traverse_scope
from sqlglot.parsers.hive import HiveParser
from sqlglot.parsers.spark import SparkParser
from sqlglot.tokens import TokenType

from app.services.subfield_hive_path import HIVE_LITERAL_GAP, as_json_path, written_path as hive_written_path
from app.services.subfield_spark_path import SPARK_LITERAL_GAP, literal_text as spark_literal_text
from app.services.subfield_spark_path import written_path as spark_written_path
from app.services.subfield_template_relations import mark_table_templates, symbolic_path_literal


def _spark_pruning_named_struct(args):
    # The default builder erases keys and an unmatched trailing argument.
    # Keep those arguments for unknown cases instead of missing a read.
    call = exp.Anonymous(this="named_struct", expressions=args)
    call.meta["pruning_check_named_struct"] = True
    return call


def _pruning_json_extract(args):
    if len(args) != 2:
        return exp.Anonymous(this="get_json_object", expressions=args)
    # Keep the original path expression before SQLGlot applies its own
    # JSONPath grammar, including inside a macro definition.
    call = exp.JSONExtractScalar(this=args[0], expression=args[1])
    call.meta["pruning_native_get_json_object"] = True
    return call


class _SparkPruningParser(SparkParser):
    FUNCTIONS = {
        **SparkParser.FUNCTIONS, "NAMED_STRUCT": _spark_pruning_named_struct,
        "GET_JSON_OBJECT": _pruning_json_extract,
    }

    def _parse_ordered(self, parse_method=None):
        original = None

        def parse():
            nonlocal original
            original = (parse_method or self._parse_disjunction)()
            return original

        ordered = super()._parse_ordered(parse)
        if ordered is not None and isinstance(ordered.this, exp.Var) and ordered.this.name == "ALL":
            # SQLGlot canonicalizes even e.ALL, quoted names and string
            # literals to a bare Var. Spark resolves the original first.
            ordered.set("this", original)
            if isinstance(original, exp.Column) and len(original.parts) == 1:
                ordered.meta["pruning_spark_order_all"] = True
        return ordered

    def _parse_group(self, skip_group_by_token=False):
        first = self._curr if skip_group_by_token else self._next
        group = super()._parse_group(skip_group_by_token)
        if group is None:
            return None
        bare = group.args.get("all") and first is not None and first.token_type == TokenType.ALL
        if bare:
            # The generic grammar stores a leading ALL as a boolean. Spark
            # first treats it as an ordinary name, including its spelling.
            name = self.expression(exp.Identifier(this=first.text), token=first)
            group.set("all", None)
            group.set("expressions", [exp.Column(this=name), *group.expressions])
        if len(group.expressions) == 1 and not any(
            group.args.get(k) for k in ("rollup", "cube", "grouping_sets", "totals")
        ):
            ref = group.expressions[0]
            while isinstance(ref, exp.Paren):
                ref = ref.this
            if isinstance(ref, exp.Column) and len(ref.parts) == 1 and ref.name.casefold() == "all":
                group.meta["pruning_spark_group_all"] = True
        return group

    def _is_fixed_struct_key(self, key):
        pos = key.meta.get("start")
        return (isinstance(key, exp.Literal) and key.is_string and pos is not None
                # Spark sessions can interpret double quotes as identifiers.
                and self.sql[pos:pos + 1] == "'"
                and not any(marker in key.this for marker in ("${", "{{", "{%")))

    def validate_expression(self, expression, args=None):
        if isinstance(expression, exp.Anonymous) and expression.meta.pop("pruning_check_named_struct", False):
            keys = (args or ())[::2]
            if (keys and len(args) % 2 == 0 and not any(arg.is_star for arg in args)
                    and all(self._is_fixed_struct_key(key) for key in keys)
                    and len({key.this.casefold() for key in keys}) == len(keys)):
                expression = SparkParser.FUNCTIONS["NAMED_STRUCT"](args)
                expression.meta["pruning_literal_named_struct"] = True
        return super().validate_expression(expression, args)


class _SparkPruningDialect(Spark):
    Parser = _SparkPruningParser


class _HivePruningParser(HiveParser):
    FUNCTIONS = {**HiveParser.FUNCTIONS, "GET_JSON_OBJECT": _pruning_json_extract}


class _HivePruningDialect(Hive):
    Parser = _HivePruningParser


_WORD = r"[A-Za-z_][A-Za-z_0-9]*"
_DB_TEMPLATE = re.compile(r"""\$\{\s*db\s*\[\s*(['"])([A-Za-z_][A-Za-z_0-9]*)\1\s*\]\s*\}""")
_FUNCTION_DDL = re.compile(
    r"^(?:CREATE\s+(?:OR\s+REPLACE\s+)?|DROP\s+)(?:TEMPORARY\s+)?(?:FUNCTION|MACRO)\b",
    re.I,
)
_LEXICAL = re.compile(
    r"""(?P<quoted>'(?:''|\\.|[^'\\])*'|"(?:""|\\.|[^"\\])*"|`(?:``|[^`])*`)"""
    r"|(?P<comment>--[^\n]*|/\*.*?\*/)"
    r"|(?P<template>\$\{[^{}]*\}|\{\{.*?\}\}|\{%.*?%\}|\{\#.*?\#\})",
    re.DOTALL,
)
_MACRO = re.compile(
    rf"CREATE\s+TEMPORARY\s+MACRO\s+({_WORD})\s*\(([^()]*)\)\s*(.+)",
    re.I | re.S,
)
_FORMAL_NAME = re.compile(_WORD)
_FORMAL_SCALARS = {
    exp.DType.TEXT, exp.DType.BOOLEAN, exp.DType.TINYINT, exp.DType.SMALLINT,
    exp.DType.INT, exp.DType.BIGINT, exp.DType.FLOAT, exp.DType.DOUBLE,
}
_FORMAL_COLLECTION_ARITY = {exp.DType.ARRAY: 1, exp.DType.MAP: 2}
_SET = re.compile(r"SET\s+([\w.-]+)\s*=\s*[^;]+", re.I)
_SPARK_STRING_ESCAPE_MODE = re.compile(
    r"(?i:SET)\s+spark\.sql\.parser\.escapedStringLiterals\s*=\s*((?i:true|false))"
)
_SPARK_TEMP_VIEW_STORAGE = re.compile(
    r"(?i:SET)\s+spark\.sql\.legacy\.storeAnalyzedPlanForView\s*=\s*((?i:true|false))"
)
_SET_LOCATION = re.compile(r"SET\s+([A-Za-z0-9_.-]{1,128})\s*=\s*(?=[^\s;])", re.I | re.ASCII)
_MAX_SET_LOCATIONS = 3
# These configure resources, execution strategy, or admission of an existing
# write. Do not admit an entire hive.* or spark.* namespace: ANSI, variable
# substitution, catalog, case sensitivity, and function resolution are semantic.
_OPERATIONAL_SETTINGS = frozenset("""
    mapred.job.priority mapreduce.jobtracker.split.metainfo.maxsize
    hive.exec.dynamic.partition hive.exec.dynamic.partition.mode
    hive.map.aggr hive.map.aggr.hash.force.flush.memory.threshold
    hive.optimize.correlation hive.unarchive.automatic.enable hive.vectorized.execution.enabled
    spark.default.parallelism spark.driver.cores spark.driver.maxresultsize
    spark.driver.memory spark.driver.memoryoverhead
    spark.dynamicallocation.enabled spark.dynamicallocation.maxexecutors
    spark.dynamicallocation.minexecutors spark.executor.cores spark.executor.memory
    spark.executor.memoryoverhead spark.executor.vcores.delta spark.io.compression.codec
    spark.kwai.canbalanceunsafeexternalsortermem spark.kwai.maxinmemorysizewhenjoin
    spark.kwai.optimizesortmergejoinmemory spark.kwai.sql.dynamic.maxpartition.tuneenabled
    spark.kwai.sql.dynamic.maxpartitionbytes spark.kwai.sql.dynamic.maxpartitioncount
    spark.memory.fraction spark.reducer.maxblocksinflightperaddress spark.reducer.maxreqsinflight
    spark.shuffle.io.connectiontimeout spark.shuffle.io.maxretries spark.shuffle.io.retrywait
    spark.speculation.multiplier spark.speculation.quantile spark.sql.adaptive.enabled
    spark.sql.adaptive.maxnumpostshufflepartitions spark.sql.adaptive.minnumpostshufflepartitions
    spark.sql.autobroadcastjointhreshold spark.sql.files.maxpartitionbytes
    spark.sql.mergefile.avgfilesize.threshold spark.sql.mergefile.minfilecount.threshold
    spark.sql.mergefile.target.filesize spark.sql.objecthashaggregate.sortbased.fallbackthreshold
    spark.sql.parquet.mergev2 spark.sql.shuffle.partitions spark.stage.maxconsecutiveattempts
    spark.yarn.executor.memoryoverhead
""".split())


# Apache Hive documents these as write-admission caps (not partition routing).
_OPERATIONAL_HIVE_PARTITION_LIMITS = frozenset({
    "hive.exec.max.dynamic.partitions",
    "hive.exec.max.dynamic.partitions.pernode",
})

# Only documented vendor I/O settings at values observed in the job material.
# Do not infer that other settings or values are harmless from their names.
_OPERATIONAL_DFS_VALUES = {
    "dfs.client.read.slow.switch.bandwith.threshold": "1048576",
    "dfs.client.read.slow.switch.time.threshold": "10",
    "dfs.client.write.slow.switch.bandwith.threshold": "1048576",
    "dfs.client.write.slow.switch.time.threshold": "10",
    "dfs.client.write.slow.avoid.retry.threshold": "5",
}
_OPERATIONAL_SPARK_FILE_COUNTS = frozenset({"10", "100", "200", "1000"})

# Exact upstream settings observed on Spark tasks, without vendor equivalents.
# Layout and admission are separate: an executable query can still observe
# file placement, partition membership or encounter order.
_SPARK_STANDARD_LAYOUT_VALUES = {
    "hive.merge.sparkfiles": "false",
    "hive.merge.mapfiles": "false",
    "hive.merge.mapredfiles": "false",
    "spark.sql.parquet.filterPushdown": "true",
    "spark.sql.parquet.enableVectorizedReader": "true",
}
_SPARK_STANDARD_LAYOUT_COUNTS = frozenset({
    "mapreduce.input.fileinputformat.split.maxsize",
    "hive.exec.reducers.bytes.per.reducer",
    "spark.sql.files.maxRecordsPerFile",
})
_SPARK_STANDARD_NETWORK_WAITS = frozenset({"spark.network.timeout", "spark.rpc.askTimeout"})
_SPARK_HIVE_ADMISSION_VALUES = {
    "hive.strict.checks.type.safety": "false",
    "hive.mapred.mode": "nonstrict",
}
_LAYOUT_COLUMNS = frozenset({
    "_metadata", "input__file__name", "block__offset__inside__file",
    "row__offset__inside__block", "raw__data__size", "row__id",
})
_LAYOUT_FUNCTIONS = frozenset({
    "spark_partition_id", "monotonically_increasing_id", "input_file_name",
    "input_file_block_start", "input_file_block_length",
})
_LAYOUT_EXPRESSIONS = (
    exp.Limit, exp.Fetch, exp.Offset, exp.TableSample, exp.Window, exp.Rand, exp.Randn, exp.Uuid,
    exp.First, exp.Last, exp.FirstValue, exp.LastValue, exp.AnyValue, exp.ArrayAgg,
    exp.ArrayUniqueAgg, exp.GroupConcat, exp.ArgMin, exp.ArgMax,
)


def _spark_standard_layout_setting(setting: re.Match) -> bool:
    key = setting[1]
    value = setting.group().partition("=")[2].strip()
    if key in _SPARK_STANDARD_LAYOUT_COUNTS:
        return bool(re.fullmatch(r"[1-9][0-9]{0,18}", value)) and int(value) <= 9_223_372_036_854_775_807
    return _SPARK_STANDARD_LAYOUT_VALUES.get(key) == value


def _observes_execution_layout(statement: exp.Expression) -> bool:
    return any(
        isinstance(node, _LAYOUT_EXPRESSIONS)
        or (isinstance(node, exp.Anonymous) and node.name.casefold() in _LAYOUT_FUNCTIONS)
        or (isinstance(node, exp.Column)
            and any(part.name.casefold() in _LAYOUT_COLUMNS for part in node.parts))
        for node in statement.walk()
    )


_WRITE_ROUTING_SETTINGS = frozenset({
    "hive.invalid.val.backup.partition.enable",
    "hive.invalid.val.backup.partition.name",
    "hive.load.dynamic.partitions.overwrite.all.after.static.enable",
    "hive.load.dynamic.partitions.overwrite.all.count.max",
})


def _operational_setting(setting: re.Match, dialect: str) -> bool:
    key = setting[1].casefold()
    raw_value = setting.group().partition("=")[2].strip()
    value = raw_value.casefold()
    if dialect == "spark":
        if setting[1] in _SPARK_STANDARD_NETWORK_WAITS:
            return bool(re.fullmatch(r"[1-9][0-9]{0,8}(?:ms|s|m)", raw_value))
        if setting[1] in _SPARK_HIVE_ADMISSION_VALUES:
            # Hive StrictChecks gates admission, not the accepted query's binding.
            return raw_value == _SPARK_HIVE_ADMISSION_VALUES[setting[1]]
    if setting[1] == "spark.sql.adaptive.coalescePartitions.enabled":
        # Spark AQE only coalesces existing post-shuffle partitions.
        return dialect == "spark" and raw_value == "true"
    if key == "hive.strict.checks.large.query":
        # Hive 2.x admission check, not an input/read setting (HIVE-18552).
        # Admit only the exact property and literal false in Hive SQL.
        return dialect == "hive" and setting[1] == key and raw_value == "false"
    if setting[1] == "hive.mapred.mode":
        # HiveConf.StrictChecks uses this mode to admit/reject a query. The
        # observed nonstrict setting does not add a JSON input or a new read.
        return dialect == "hive" and raw_value == "nonstrict"
    if key == "hive.specify.execution.engine.enforce.name":
        return value == ("hive" if dialect == "hive" else "spark")
    if key in {"beacon.hook.schema.consistency.reject.enable", "hive.smart.router.failback.enable"}:
        # The disabled rejection/fallback hook does not add a SQL input.
        return value == "false"
    if key in _OPERATIONAL_HIVE_PARTITION_LIMITS:
        return bool(re.fullmatch(r"[0-9]{1,10}", value)) and 0 < int(value) <= 2_147_483_647
    if key in _OPERATIONAL_DFS_VALUES:
        return value == _OPERATIONAL_DFS_VALUES[key]
    if key == "spark.kwai.maxpartitionfilescount":
        return dialect == "spark" and value in _OPERATIONAL_SPARK_FILE_COUNTS
    return key in _OPERATIONAL_SETTINGS


_TEMP_FUNCTION = re.compile(
    rf"CREATE\s+TEMPORARY\s+FUNCTION\s+({_WORD})\s+AS\s+'[^']+'"
    r"(?:\s+USING\s+(?:JAR|FILE|ARCHIVE)\s+'[^']+')?",
    re.I,
)
_ADD = re.compile(r"ADD\s+(?:JAR|FILE|ARCHIVE)\s+\S+", re.I)
_DROP_MACRO = re.compile(rf"DROP\s+TEMPORARY\s+MACRO\s+(?:IF\s+EXISTS\s+)?({_WORD})", re.I)
_STATIC_JAR_OPERATION = re.compile(
    r"(DELETE|ADD)\s+JAR\s+"
    r"((?:hdfs|viewfs)://(?:[A-Z0-9][A-Z0-9.-]*(?::[0-9]+)?)?"
    r"(?:/[A-Z0-9_~.-]+)+\.jar)",
    re.I | re.ASCII,
)
_QUALIFIED_IDENTIFIER = re.compile(rf"{_WORD}(?:\.{_WORD}){{1,2}}")


@dataclass(frozen=True)
class _Macro:
    parameters: tuple[str, ...]
    body: exp.Expression


_FM_ASSIGN = re.compile(
    rf"<#assign\s+(?P<name>{_WORD})\s*=\s*"
    r"""(?:'(?P<single>(?:\\['\\]|[^'\\])*)'|"(?P<double>(?:\\["\\]|[^"\\])*)")"""
    r"\s*(?:<#--(?:(?!-->).)*-->\s*)?>",
    re.DOTALL,
)
_FM_LEXICAL = re.compile(_LEXICAL.pattern + rf"|(?P<fm_assignment>{_FM_ASSIGN.pattern})", re.DOTALL)


def _blank(source: str) -> str:
    return "".join(char if char in "\r\n" else " " for char in source)


# SQL comments and literals do not hide FreeMarker directives from its renderer.
_FM_OTHER_CONTROL = re.compile(r"\$\{|#\{|</?[#@]|\[/?[#@]|\[=|\{%|\{#")
_FM_DATE_PARAMETER = re.compile(r"'\{\{\s*(?:ds_nodash|ds|hourmin|hour)\s*(?:[+-]\s*[0-9]+\s*)?\}\}'")
_FM_COMMENT_PARAMETER = re.compile(r"(?<!\{)\{\{[^{}\r\n]*\}\}(?!\})")


def _mask_fm_scalar(span):
    source = span.group()
    if span.lastgroup == "comment":
        def mask_date(parameter):
            value = parameter.group()
            return _blank(value) if _FM_DATE_PARAMETER.fullmatch("'" + value + "'") else value

        # SQL comments don't disable template processing. Only these known
        # single-line scalars can be rendered without changing the SQL comment.
        return _FM_COMMENT_PARAMETER.sub(mask_date, source)
    if span.lastgroup == "quoted" and _FM_DATE_PARAMETER.fullmatch(source):
        return _blank(source)
    return source


@dataclass(frozen=True)
class _FreeMarkerSink:
    offset: int
    suffix: str
    literal: str | None


def _fm_write_target(statement):
    if isinstance(statement, exp.Insert):
        return _insert_table(statement) if isinstance(statement.expression, exp.Query) else None
    if (isinstance(statement, exp.Create) and statement.kind.upper() == "TABLE"
            and isinstance(statement.expression, exp.Query) and isinstance(statement.this, exp.Table)):
        return statement.this
    return None


def _inspect_fm(sql, reader):
    """Use a same-width marker only when its token is the outer write target."""
    if "<#assign" not in sql:
        return sql, None, None
    assignments = [m for m in _FM_LEXICAL.finditer(sql) if m.lastgroup == "fm_assignment"]
    if len(assignments) != 1:
        return sql, None, "需要一条可识别的、使用单引号或双引号的目标表赋值"
    assignment = assignments[0]
    text = assignment["single"] if assignment["single"] is not None else assignment["double"]
    value = re.sub(r"""\\(['"\\])""", r"\1", text)
    db = _DB_TEMPLATE.match(value)
    literal_suffix = db and re.fullmatch(rf"\.{_WORD}", value[db.end():])
    if not literal_suffix and not _QUALIFIED_IDENTIFIER.fullmatch(value):
        return sql, None, "目标表赋值需要固定限定名，或受支持的 db 字典项加固定表名"
    masked = sql[:assignment.start()] + _blank(assignment.group()) + sql[assignment.end():]
    use = re.compile(r"\$\{\s*" + re.escape(assignment["name"]) + r"\s*\}")
    matches = list(use.finditer(masked))
    if len(matches) != 1:
        return sql, None, "目标变量应恰好引用一次"
    target = matches[0]
    if target.start() < assignment.end() or "\n" in target.group() or "\r" in target.group():
        return sql, None, "目标变量须在赋值后使用，并位于同一行"
    if not any(span.lastgroup == "template" and span.span() == target.span()
               for span in _LEXICAL.finditer(masked)):
        return sql, None, "目标变量未占用独立的 SQL 标识符位置"
    outside = masked[:target.start()] + _blank(target.group()) + masked[target.end():]
    if _FM_OTHER_CONTROL.search(outside):
        return sql, None, "除目标赋值及写入位置外还存在其他 FreeMarker 或模板控制语句"
    # Check every opening delimiter, including unmatched or nested ones. A raw
    # interpolated value is never invented. Only the full quoted scalar grammar
    # is admitted by this template adapter.
    remaining = _LEXICAL.sub(_mask_fm_scalar, outside)
    if marker := re.search(r"\{\{|\}\}", remaining):
        line = sql.count("\n", 0, marker.start()) + 1
        return sql, None, f"第 {line} 行模板参数须独占单引号字面量，支持 ds、ds_nodash、hour、hourmin 及整数偏移"
    marked = masked[:target.start()] + "_ft".ljust(len(target.group())) + masked[target.end():]
    info = _FreeMarkerSink(target.start(), value.rsplit(".", 1)[-1], None if literal_suffix else value)
    try:
        span = next(((a, b) for a, b in _statement_slices(marked, reader) if a <= info.offset < b), None)
        if span:
            a, b = span
            node = sqlglot.parse_one(marked[a:b], read=reader)
            owner = _fm_write_target(node)
            if (owner is not None and owner.name == "_ft" and not owner.db and not owner.catalog
                    and owner.this.meta.get("start") == info.offset - a):
                return marked, info, None
    except (SqlglotError, ValueError, RecursionError):
        return sql, None, "无法解析目标变量所在的输出语句"
    return sql, None, "该引用未绑定到外层 INSERT 或 CTAS 的写入表名"


def _normalize_freemarker_sink(sql: str, reader: Dialect) -> tuple[str, _FreeMarkerSink | None]:
    """Preserve the original two-item API for existing diagnostic callers."""
    normalized, info, _ = _inspect_fm(sql, reader)
    return normalized, info


def inspect_freemarker(sql: str, dialect: str) -> dict:
    """Public diagnostics and coordinate-preserving text for source scanning.

    Negative decisions must use the authored SQL: its pruning parse retains
    the symbolic-sink metadata and the original write/read independence tests.
    """
    if "<#assign" not in sql:
        return {"status": "absent", "reason": "", "normalized_sql": None,
                "sink_physical_verified": False}
    if dialect.lower() not in {"spark", "hive"}:
        return {"status": "failed", "reason": "此适配器仅面向 Hive 或 Spark", "normalized_sql": None,
                "sink_physical_verified": False}
    reader = _SparkPruningDialect() if dialect.lower() == "spark" else _HivePruningDialect()
    masked, info, reason = _inspect_fm(sql, reader)
    if not info:
        return {"status": "failed", "reason": reason, "normalized_sql": None,
                "sink_physical_verified": False}
    return {"status": "ok", "reason": "已核验目标变量占用外层写入位置，原文坐标保持一致",
            "normalized_sql": masked, "sink_physical_verified": False,
            "sink_offset": info.offset, "sink_suffix": info.suffix}


def _normalize(sql: str, *, hive_like: bool) -> tuple[str, bool]:
    """Rewrite lexical template tokens without moving the original coordinates.

    Database lookups of the literal form db['name'] use their declared logical
    database name. Other unquoted templates can change the relation/query and
    are never used to prove a negative. Quoted values stay as authored.
    """
    complete = True

    def replace(match: re.Match) -> str:
        nonlocal complete
        source = match.group()
        if match.lastgroup != "template":
            return source
        database = _DB_TEMPLATE.fullmatch(source) if hive_like else None
        if not database and not source.startswith("{#"):
            complete = False
        # Keep CR/LF coordinates even for multiline parameter templates.
        blank = _blank(source)
        if database:
            lo, hi = database.span(2)
            return blank[:lo] + database[2] + blank[hi:]
        return blank

    return _LEXICAL.sub(replace, sql), complete


_EXPORTED_TASK = re.compile(
    r"--[ \t]+#{5,}[ \t]+任务[ \t]+([1-9][0-9]{0,2})/([1-9][0-9]{0,2})"
    r"[ \t]*\|[ \t]*dagId:[ \t]*([0-9]+)[ \t]+#{5,}[ \t\r]*"
)


def _export_task_starts(sql: str, dialect: Dialect) -> list[int]:
    if "dagId:" not in sql:
        return [0]
    markers = []
    for span in _LEXICAL.finditer(sql):
        if span.lastgroup != "comment" or (span.start() and sql[span.start() - 1] != "\n"):
            continue
        if match := _EXPORTED_TASK.fullmatch(span.group()):
            markers.append((span.start(), *map(int, match.groups())))
    if (not markers or len({dag_id for _, _, _, dag_id in markers}) != len(markers)
            or any(seq != i or total != len(markers)
                   for i, (_, seq, total, _) in enumerate(markers, 1))
            or dialect.tokenize(sql[:markers[0][0]])):
        return [0]
    return [item[0] for item in markers]


def _statement_slices(sql: str, dialect: Dialect):
    first = None
    for token in dialect.tokenize(sql):
        if token.token_type == TokenType.SEMICOLON:
            if first is not None:
                yield first, token.start
                first = None
        elif first is None:
            first = token.start
    if first is not None:
        yield first, len(sql)


def _is_adjacent_jar_replacement(sql, slices, index):
    """Recognize literal resource management without executing either command."""
    if index + 1 == len(slices):
        return False
    task, start, end = slices[index]
    next_task, next_start, next_end = slices[index + 1]
    # Inspect raw spans, not normalized templates. A single semicolon and
    # whitespace prove adjacency even when exported task markers are invalid.
    if task != next_task or not re.fullmatch(r";[ \t\r\n]*", sql[end:next_start]):
        return False
    deletion = _STATIC_JAR_OPERATION.fullmatch(sql[start:end].rstrip())
    if not deletion or deletion[1].upper() != "DELETE":
        return False
    addition = _STATIC_JAR_OPERATION.fullmatch(sql[next_start:next_end].rstrip())
    return bool(
        addition and addition[1].upper() == "ADD"
        and deletion[2] == addition[2]
        and not {".", ".."}.intersection(deletion[2].split("/"))
    )


_VIEW_DDL = re.compile(r"CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMPORARY\s+)?VIEW\b", re.I)
_PARTITIONED_ON = re.compile(r"\bPARTITIONED\s+ON\s*\(", re.I)


def _normalize_view_partitions(text: str, dialect: Dialect) -> str:
    """Hive metastore VIEW exports spell the column-only clause PARTITIONED ON."""
    if not _VIEW_DDL.match(text) or not _PARTITIONED_ON.search(text):
        return text
    tokens = dialect.tokenize(text)
    depth = 0
    for i, token in enumerate(tokens):
        kind = token.token_type
        if kind == TokenType.L_PAREN:
            depth += 1
        elif kind == TokenType.R_PAREN:
            depth -= 1
        if depth:
            continue
        if kind == TokenType.ALIAS:
            break
        if ((kind, token.text.upper()) != (TokenType.VAR, "PARTITIONED")
                or [t.token_type for t in tokens[i + 1:i + 3]]
                != [TokenType.ON, TokenType.L_PAREN]):
            continue
        # Accept only a non-empty comma-separated list of column identifiers.
        # Do not rewrite expressions or syntax in the SELECT body.
        j = i + 3
        while j < len(tokens) and tokens[j].token_type in (TokenType.VAR, TokenType.IDENTIFIER):
            j += 1
            if j >= len(tokens):
                break
            if tokens[j].token_type == TokenType.COMMA:
                j += 1
                continue
            if tokens[j].token_type == TokenType.R_PAREN:
                on = tokens[i + 1]
                return text[:on.start] + "BY" + text[on.end + 1:]
            break
        return text
    return text


def _parse_at(sql: str, start: int, end: int, dialect: Dialect, lines: list[int], *, keep_sql_escapes=None):
    node = sqlglot.parse_one(_normalize_view_partitions(sql[start:end], dialect), read=dialect)
    hive = isinstance(dialect, _HivePruningDialect)
    spark = isinstance(dialect, _SparkPruningDialect)
    for part in node.walk():
        meta = part.meta
        if "start" in meta and "end" in meta:
            meta["start"] += start
            meta["end"] += start
            meta["line"] = bisect_right(lines, meta["end"])
            meta["col"] = meta["end"] - lines[meta["line"] - 1] + 1
            if (hive or spark) and isinstance(part, exp.Literal) and part.is_string:
                raw = sql[meta["start"]:meta["end"] + 1]
                if spark and isinstance(part.parent, exp.RegexpSplit) and part.arg_key=="expression":
                    meta["pruning_split_literal"]=raw
                if (raw == "'" + part.this + "'"
                        and not any(c in part.this for c in ("'", "\\", "\r", "\n", "${", "{{", "{%"))):
                    meta["pruning_plain_text_literal"] = True
                if (spark and raw.startswith('"') and raw.endswith('"')
                        and not isinstance(part.parent, exp.Column)):
                    # These bytes may name one column under Spark ANSI
                    # double-quoted identifiers, even if SQLGlot saw text.
                    meta["pruning_possible_spark_identifier"] = raw[1:-1].replace('""', '"')
                elif raw.startswith("'$") or (hive and raw.startswith('"$')):
                    # Literal arguments can also be forwarded into a macro.
                    meta["pruning_written_json_path"] = (hive_written_path(raw) if hive
                                                         else spark_written_path(raw, keep_sql_escapes=keep_sql_escapes))
    return node


def _is_formal_type(kind: exp.Expression | None) -> bool:
    if not isinstance(kind, exp.DataType) or set(kind.args) - {"this", "expressions", "nested"}:
        return False
    if kind.this in _FORMAL_SCALARS:
        return not kind.expressions
    arity = _FORMAL_COLLECTION_ARITY.get(kind.this)
    return (arity is not None and len(kind.expressions) == arity
            and all(_is_formal_type(item) for item in kind.expressions))


def read_macro_signature(text: str, dialect: Dialect | str) -> tuple[tuple[str, exp.DType], ...] | None:
    """Read formal names and types without interpreting the body or its binding."""
    text = text.strip()
    if not text:
        return ()
    # SQLGlot accepts trailing commas in a CREATE TABLE schema. A macro
    # signature does not; retain the strict separator rule.
    if text.endswith(","):
        return None
    declaration = sqlglot.parse_one(f"CREATE TABLE _macro_formals ({text})", read=dialect)
    if (not isinstance(declaration, exp.Create) or declaration.kind != "TABLE"
            or not isinstance(declaration.this, exp.Schema)
            or not declaration.this.expressions):
        return None
    parameters = []
    for column in declaration.this.expressions:
        if (not isinstance(column, exp.ColumnDef)
                or set(column.args) - {"this", "kind", "constraints", "position"}
                or column.args.get("position") is not None
                or column.args.get("constraints")
                or not isinstance(column.this, exp.Identifier)
                or column.this.quoted
                or not _FORMAL_NAME.fullmatch(column.name)
                or not _is_formal_type(column.args.get("kind"))):
            return None
        parameters.append((column.name.lower(), column.args["kind"].this))
    return tuple(parameters) if len(parameters) == len({name for name, _ in parameters}) else None


def _read_macro_formals(text: str, dialect: Dialect) -> tuple[str, ...] | None:
    signature = read_macro_signature(text, dialect)
    return None if signature is None else tuple(name for name, _ in signature)


def _read_macro(sql: str, start: int, end: int, dialect: Dialect, lines: list[int], match: re.Match):
    formals = _read_macro_formals(match[2], dialect)
    if formals is None:
        return None
    body = _parse_at(sql, start + match.start(3), end, dialect, lines)
    if any(isinstance(part, (exp.Query, exp.UDTF, exp.Star, exp.Window, exp.AggFunc, exp.Command,
                             exp.Alias, exp.DDL, exp.DML))
           # A quoted Spark value can be a formal reference. Do not
           # substitute it as a proven constant inside an unknown session.
           or "pruning_possible_spark_identifier" in part.meta
           or (isinstance(part, exp.Column)
               and (part.table or part.is_star or part.name.lower() not in formals))
           for part in body.walk()):
        return None
    return _Macro(formals, body)


def _expand_macros(node, macros, dialect):
    complete = True
    # Bound recursive expansion as well as cyclic references. Unknown calls
    # remain ordinary opaque expressions; their arguments are not dropped.
    budget = 10_000

    def expand(tree, stack):
        def substitute(part):
            nonlocal complete, budget
            if not isinstance(part, exp.Anonymous) or isinstance(part.parent, exp.Dot):
                return part
            name = part.name.lower()
            if name not in macros:
                return part
            macro = macros[name]
            if (macro is None or name in stack or len(stack) >= 16 or budget <= 0
                    or len(macro.parameters) != len(part.expressions)):
                complete = False
                return part
            budget -= 1
            bindings = dict(zip(macro.parameters, (expand(arg.copy(), stack) for arg in part.expressions)))
            body = macro.body.transform(
                lambda child: bindings[child.name.lower()].copy() if isinstance(child, exp.Column) else child
            )
            for path_read in body.find_all(exp.JSONExtractScalar, exp.JSONExtract):
                path = path_read.expression
                if (not path_read.meta.get("pruning_native_get_json_object")
                        and isinstance(path, exp.Literal) and path.is_string):
                    path_read.set("expression", dialect.to_json_path(path))
            return expand(body, (*stack, name))

        return tree.transform(substitute, copy=False)

    return expand(node, ()), complete


def _normalize_bigint_cast(node, macros, function_bindings):
    # Both engines register the unqualified BIGINT shorthand as a conversion.
    # A qualified or explicitly replaced function is not the builtin.
    if "bigint" in macros or "bigint" in function_bindings:
        return
    for call in reversed(list(node.find_all(exp.Anonymous))):
        if (isinstance(call.this, str) and call.name.lower() == "bigint"
                and len(call.expressions) == 1 and not isinstance(call.parent, exp.Dot)):
            cast = exp.Cast(this=call.expressions[0].copy(), to=exp.DataType.build("BIGINT"))
            cast.meta.update(call.meta)
            call.replace(cast)


def _finalize_native_json_paths(node, *, native, hive):
    gap_reason = HIVE_LITERAL_GAP if hive else SPARK_LITERAL_GAP
    for value in list(node.find_all(exp.JSONExtractScalar)):
        if not value.meta.get("pruning_native_get_json_object"):
            continue
        if not native or isinstance(value.parent, exp.Dot):
            call = exp.Anonymous(this="get_json_object", expressions=[value.this, value.expression])
            call.meta.update(value.meta)
            value.replace(call)
            continue
        field = value.expression
        while isinstance(field, exp.Paren):
            field = field.this
        if not isinstance(field, (exp.Literal, exp.JSONPath)):
            # Dynamic keys consume their operands in both Hive and Spark.
            continue
        selectors, exact = (field.meta.get("pruning_written_json_path", ((), False))
                            if isinstance(field, exp.Literal) else ((), False))
        if exact:
            value.set("expression", as_json_path(selectors))
        else:
            value.meta["pruning_native_path_gap"] = (selectors, gap_reason)
        if hive and selectors:
            value.meta["pruning_hive_member_lookup"] = True


def _mark_json_text_extractions(node, sql):
    for value in node.find_all(exp.JSONExtractScalar):
        start, end = value.meta.get("start"), value.meta.get("end")
        if start is None or end is None:
            continue
        if (sql[start:end + 1].lower() == "get_json_object" and not isinstance(value.parent, exp.Dot)
                and set(value.args) == {"this", "expression"}):
            value.meta["pruning_json_text_extraction"] = True


def _written_tuple_keys(field, sql, *, spark, keep_sql_escapes):
    while isinstance(field, exp.Paren):
        field = field.this
    if not isinstance(field, exp.Literal) or not field.is_string:
        return None
    start, end = field.meta.get("start"), field.meta.get("end")
    if start is None or end is None:
        return None
    raw = sql[start:end + 1]
    if any(marker in raw for marker in ("${", "{{", "{%")):
        return None
    if spark:
        key, exact = spark_literal_text(raw, keep_sql_escapes=keep_sql_escapes)
        if exact:
            return (key,)
        if keep_sql_escapes is None:
            variants = [spark_literal_text(raw, keep_sql_escapes=mode) for mode in (False, True)]
            if all(known for _, known in variants):
                return tuple(dict.fromkeys(value for value, _ in variants))
        return None
    if raw == "'" + field.this + "'" and not any(c in raw[1:-1] for c in ("'", "\\", "\r", "\n")):
        return (field.this,)
    return None


def _mark_native_json_tuples(node, sql, *, spark, keep_sql_escapes):
    if any(w.args.get("udfs") for w in node.find_all(exp.With)):
        return
    for lateral in node.find_all(exp.Lateral):
        call = lateral.this
        if (not lateral.args.get("view") or type(call) is not exp.Anonymous
                or call.name.lower() != "json_tuple" or not _original_call_is(call, sql, "json_tuple")
                or len(call.expressions) < 2 or any(arg.is_star for arg in call.expressions)):
            continue
        # The verified builtin emits one row even for absent keys or null JSON.
        call.meta["pruning_native_json_tuple"] = True
        aliases = lateral.alias_column_names
        if (aliases and len(aliases) == len(call.expressions) - 1
                and len({name.casefold() for name in aliases}) == len(aliases)):
            # A known slot emits SQL text for one literal JSON key, not a path.
            call.meta["pruning_json_tuple_keys"] = _tuple_key_proof(call, sql, spark, keep_sql_escapes)


def _tuple_key_proof(call, sql, spark, keep_sql_escapes):
    return tuple(_written_tuple_keys(field, sql, spark=spark, keep_sql_escapes=keep_sql_escapes)
                 for field in call.expressions[1:])


# Retain only Spark schemas exercised by the bounded non-OUTER row rule.
# A generic SQLGlot DataType is not validation of a Spark schema string.
_FIXED_EXPLODE_ARRAY_DDL = re.compile(
    r"ARRAY\s*<\s*(?:STRING|MAP\s*<\s*STRING\s*,\s*STRING\s*>)\s*>",
    re.I | re.ASCII,
)
_FIXED_EXPLODE_PATH = re.compile(r"\s*,\s*'\$\.([A-Za-z_][A-Za-z0-9_]*)'\s*\)")
_EXPLODE_ROW_BUILTINS = ("explode", "split", "from_json", "get_json_object")
_SELECT_EXPLODE_NAMES = ("explode", "explode_outer", "posexplode", "posexplode_outer")
_SELECT_INLINE_NAMES = ("inline", "inline_outer")
_SPARK_SELECT_GENERATORS = (*_SELECT_EXPLODE_NAMES, *_SELECT_INLINE_NAMES, "stack", "json_tuple")
_INLINE_ARRAY_DDL = re.compile(
    r"ARRAY\s*<\s*STRUCT\s*<\s*([A-Za-z_][A-Za-z_0-9]*\s*:\s*STRING"
    r"(?:\s*,\s*[A-Za-z_][A-Za-z_0-9]*\s*:\s*STRING)*)\s*>\s*>",
    re.I | re.ASCII,
)
_SPARK_GENERATOR_META = "pruning_spark_select_generator"


@dataclass(frozen=True)
class _SparkGeneratorContract:
    """Independent proofs of row count and physical output slots."""
    # A FROM generator can also demand a scalar argument's value or just its rows.
    rows: str = "opaque"
    columns: tuple[str, ...] | None = None
    values: str = "opaque"
    has_position: bool = False
    tuple_keys: tuple[tuple[str, ...] | None, ...] = ()
    bindings: frozenset[str] = frozenset()


def spark_generator_contract(projection):
    return projection.meta.get(_SPARK_GENERATOR_META)



def _original_call_is(node, sql, name):
    start, end = node.meta.get("start"), node.meta.get("end")
    return (start is not None and end is not None and not isinstance(node.parent, exp.Dot)
            and sql[start:end + 1].lower() == name)


def _fixed_explode_json_key(read, sql):
    if type(read) is not exp.JSONExtractScalar or not read.meta.get("pruning_json_text_extraction"):
        return None
    column = read.this
    if (not isinstance(column, exp.Column) or column.is_star or column.db
            or (end := column.this.meta.get("end")) is None):
        return None
    if key := _FIXED_EXPLODE_PATH.match(sql, end + 1):
        return key[1]
    return None


def _fixed_spark_explode_array(array, sql):
    if type(array) is exp.RegexpSplit:
        name, argument_ok = "split", lambda text: text == ","
    elif type(array) is exp.FromJson:
        name, argument_ok = "from_json", _FIXED_EXPLODE_ARRAY_DDL.fullmatch
    else:
        return None
    if set(array.args) != {"this", "expression"} or not _original_call_is(array, sql, name):
        return None
    literal = array.expression
    if (not isinstance(literal, exp.Literal) or not literal.meta.get("pruning_plain_text_literal")
            or not argument_ok(literal.this)):
        return None
    return _fixed_explode_json_key(array.this, sql)


def _fixed_spark_explode_keys(node, sql):
    """Nominate an original JSON carrier key, not a transformed array member."""
    if any(w.args.get("udfs") for w in node.find_all(exp.With)):
        return
    for lateral in node.find_all(exp.Lateral):
        generator = lateral.this
        if (lateral.args.get("view") is not True or lateral.args.get("outer")
                or lateral.args.get("cross_apply") or lateral.args.get("ordinality")
                or len(lateral.alias_column_names) != 1 or type(generator) is not exp.Explode or generator.expressions
                or not _original_call_is(generator, sql, "explode")):
            continue
        if key := _fixed_spark_explode_array(generator.this, sql):
            yield lateral, key


def spark_generator_call(projection):
    while isinstance(projection, (exp.Alias, exp.Aliases, exp.Paren)):
        projection = projection.this
    return projection.expression if isinstance(projection, exp.Dot) else projection


def spark_generator_array(call):
    return call.expressions[0] if isinstance(call, (exp.Anonymous, exp.Tuple)) else call.this


def _safe_generator_text(value, sql):
    return (isinstance(value, exp.Null) or _fixed_explode_json_key(value, sql)
            or (isinstance(value, exp.Literal) and value.is_string
                and value.meta.get("pruning_plain_text_literal")))


def _literal_generator_array(value, sql):
    return type(value) is exp.Array and _original_call_is(value, sql, "array")


def _explode_contract(call, sql, name):
    if not isinstance(call, exp.Explode) or call.expressions:
        return None
    array = call.this
    positional = isinstance(call, exp.Posexplode)
    columns = ("pos", "col") if positional else ("col",)
    if (_literal_generator_array(array, sql)
            and all(_safe_generator_text(value, sql) for value in array.expressions)):
        return _SparkGeneratorContract("fixed", columns, "expression", positional,
                                       bindings=frozenset({name, "array", "get_json_object"}))
    if _fixed_spark_explode_array(array, sql):
        return _SparkGeneratorContract("input", columns, "expression", positional,
                                       bindings=frozenset({name, "split", "from_json", "get_json_object"}))
    # Preserve normal value tracing for a verified native explode even
    # when its array/map shape and default column set cannot be proved.
    return _SparkGeneratorContract(values="expression", bindings=frozenset({name}))


def _inline_contract(call, sql, name):
    if not (type(call) is exp.Inline or type(call) is exp.Anonymous and len(call.expressions) == 1):
        return None
    array = spark_generator_array(call)
    if (type(array) is exp.FromJson and set(array.args) == {"this", "expression"}
            and _original_call_is(array, sql, "from_json") and _fixed_explode_json_key(array.this, sql)):
        schema = array.expression
        if isinstance(schema, exp.Literal) and schema.meta.get("pruning_plain_text_literal"):
            if fields := _INLINE_ARRAY_DDL.fullmatch(schema.this):
                columns = tuple(part.split(":")[0].strip() for part in fields[1].split(","))
                if len({col.casefold() for col in columns}) == len(columns):
                    return _SparkGeneratorContract("input", columns, "expression",
                                                   bindings=frozenset({name, "from_json", "get_json_object"}))

    if _literal_generator_array(array, sql) and array.expressions:
        columns = None
        for struct in array.expressions:
            if (type(struct) is not exp.Struct or not struct.meta.get("pruning_literal_named_struct")
                    or not _original_call_is(struct, sql, "named_struct")
                    or not all(isinstance(field, exp.PropertyEQ) and _safe_generator_text(field.expression, sql)
                               for field in struct.expressions)):
                return None
            names = tuple(field.name for field in struct.expressions)
            if not names or columns is not None and columns != names:
                return None
            columns = names
        return _SparkGeneratorContract("fixed", columns, "inline",
                                       bindings=frozenset({name, "array", "named_struct", "get_json_object"}))
    return None


def _stack_contract(call, sql):
    if type(call) is not exp.Stack:
        return None
    n = call.this
    if (not isinstance(n, exp.Literal) or not n.is_int
            or not re.fullmatch(r"[1-9][0-9]{0,9}", n.this) or not _original_call_is(n, sql, n.this)):
        return None
    rows = int(n.this)
    if (rows > 2_147_483_647 or not call.expressions
            or not all(_safe_generator_text(value, sql) for value in call.expressions)):
        return None
    width = (len(call.expressions) + rows - 1) // rows
    return _SparkGeneratorContract("fixed", tuple(f"col{i}" for i in range(width)), "stack",
                                   bindings=frozenset({"stack", "get_json_object"}))


def _spark_generator_proof(call, sql, *, prove_shape, native_tuple, keep_sql_escapes):
    name = next((name for name in _SPARK_SELECT_GENERATORS if _original_call_is(call, sql, name)), None)
    if name == "json_tuple":
        if native_tuple and len(call.expressions) >= 2 and not any(arg.is_star for arg in call.expressions):
            keys = _tuple_key_proof(call, sql, True, keep_sql_escapes)
            return _SparkGeneratorContract("fixed", tuple(f"c{i}" for i in range(len(keys))), "tuple",
                                           tuple_keys=keys, bindings=frozenset({name}))
    elif prove_shape:
        if name in _SELECT_EXPLODE_NAMES:
            return _explode_contract(call, sql, name)
        if name in _SELECT_INLINE_NAMES:
            return _inline_contract(call, sql, name)
        if name == "stack":
            return _stack_contract(call, sql)
    return None


def _spark_select_generators(node, sql, *, prove_shape, native_tuple, keep_sql_escapes):
    if any(w.args.get("udfs") for w in node.find_all(exp.With)):
        prove_shape = native_tuple = False
    for select in node.find_all(exp.Select):
        for index, projection in enumerate(select.selects):
            call = spark_generator_call(projection)
            if not (isinstance(call, (exp.Explode, exp.Inline, exp.Stack))
                    or type(call) is exp.Anonymous and call.name.lower() in _SPARK_SELECT_GENERATORS):
                continue
            proof = _spark_generator_proof(call, sql, prove_shape=prove_shape,
                                           native_tuple=native_tuple, keep_sql_escapes=keep_sql_escapes)
            # Track the owning slot, since rewriting a same-name macro can
            # replace the original expression (and its metadata) entirely.
            yield select, index, call, proof


def _spark_from_generator_proof(table, sql, *, prove_shape, native_tuple, keep_sql_escapes):
    if any(value is not None and value is not False and value != []
           for key, value in table.args.items() if key not in {"this", "alias", "joins"}):
        return None
    call = table.this
    proof = _spark_generator_proof(call, sql, prove_shape=prove_shape,
                                   native_tuple=native_tuple, keep_sql_escapes=keep_sql_escapes)
    if proof is None or not isinstance(call, exp.Explode):
        return proof
    if proof.columns is not None:
        return replace(proof, values="tvf_array")

    # A scalar subquery may supply a verified array. Its WHERE/LIMIT still
    # determine whether the value exists, even for a fixed-size array.
    scalar = call.this
    if not isinstance(scalar, exp.Subquery) or not isinstance(scalar.this, exp.Select):
        return proof
    projections = scalar.this.selects
    if len(projections) != 1 or projections[0].is_star:
        return proof
    array = projections[0].unalias()
    if (_literal_generator_array(array, sql)
            and all(_safe_generator_text(item, sql) for item in array.expressions)):
        rows, bindings = "scalar_rows", {"array", "get_json_object"}
    elif _fixed_spark_explode_array(array, sql):
        rows, bindings = "scalar_value", {"split", "from_json", "get_json_object"}
    else:
        return proof
    positional = isinstance(call, exp.Posexplode)
    return replace(proof, rows=rows, columns=("pos", "col") if positional else ("col",),
                   values="tvf_array", has_position=positional, bindings=proof.bindings | bindings)


def _spark_lateral_scalar_generators(node, sql, *, prove_shape, native_tuple, keep_sql_escapes):
    if not prove_shape or any(w.args.get("udfs") for w in node.find_all(exp.With)):
        return
    for lateral in node.find_all(exp.Lateral):
        call = lateral.this
        if not isinstance(call, exp.Explode) or not isinstance(call.this, exp.Subquery):
            continue
        proof = _spark_from_generator_proof(lateral, sql, prove_shape=prove_shape,
                                            native_tuple=native_tuple, keep_sql_escapes=keep_sql_escapes)
        if proof is not None and proof.rows in {"scalar_value", "scalar_rows"}:
            yield lateral, None, call, proof


def _spark_from_generators(node, sql, *, prove_shape, native_tuple, keep_sql_escapes):
    if any(w.args.get("udfs") for w in node.find_all(exp.With)):
        prove_shape = native_tuple = False
    # Bottom up: moving an outer call's arguments must not strand a nested
    # table function or a scope already made visible inside those arguments.
    for table in reversed(list(node.find_all(exp.Table))):
        if (not isinstance(table.this, exp.Func) or table.arg_key != "this"
                or not isinstance(table.parent, (exp.From, exp.Join, exp.Subquery))):
            continue
        proof = _spark_from_generator_proof(table, sql, prove_shape=prove_shape,
                                            native_tuple=native_tuple, keep_sql_escapes=keep_sql_escapes)
        call = table.this
        args = list(call.expressions) if proof is not None and proof.values == "stack" else list(call.iter_expressions())
        relation_args = {key: value for key, value in table.args.items()
                         if key != "this" and key in exp.Subquery.arg_types and value is not None}
        # An unmodeled modifier cannot provide an exact shape, but its
        # expressions can still be dependencies of the consumed relation.
        for key, value in table.args.items():
            if key not in relation_args and key not in {"this", "db", "catalog"}:
                args.extend(expr for expr in (value if isinstance(value, list) else [value])
                            if isinstance(expr, exp.Expr))
        # SQLGlot treats Table(...) as a physical source and also stops at
        # UDTF expressions. Give its arguments an ordinary, private SELECT
        # scope for analysis only; original SQL is not rewritten or emitted.
        projection = exp.Tuple(expressions=list(args))
        projection.meta.update(call.meta)
        projection.meta["pruning_from_generator"] = True
        inner = exp.Select(expressions=[projection])
        relation = exp.Subquery(this=inner, **relation_args)
        relation.meta["pruning_from_generator"] = True
        table.replace(relation)
        yield inner, 0, projection, proof


def _mark_template_references(node):
    markers = ("${", "#{", "{{", "{%")
    # Lexical normalization leaves quoted identifiers unchanged.
    complete = mark_table_templates(node)
    for part in node.find_all(exp.JSONExtractScalar, exp.JSONExtract, exp.JSONValue):
        path = part.expression
        if path and any(marker in path.sql() for marker in markers):
            if part.meta.get("pruning_native_get_json_object"):
                # Only substitute the symbolic value. Other operands may themselves read JSON.
                for literal in list(path.find_all(exp.Literal)):
                    if literal.is_string and symbolic_path_literal(literal.this):
                        literal.replace(exp.Placeholder())
            if any(marker in part.expression.sql() for marker in markers):
                complete = False
    return complete


def _normalize_tables(node):
    for table in node.find_all(exp.Table):
        embedded = table.this
        if (table.db or table.catalog or not isinstance(embedded, exp.Identifier)
                or not embedded.quoted or not _QUALIFIED_IDENTIFIER.fullmatch(embedded.name)):
            continue
        # Hive metastore exports can backtick the whole catalog path.
        parts = embedded.name.split(".")
        for key, name in zip(("this", "db", "catalog"), reversed(parts)):
            component = exp.to_identifier(name, quoted=True)
            component.meta.update(embedded.meta)
            table.set(key, component)


def _read_external_macros(sql, reader, hive_like):
    if not sql or not sql.strip():
        return {}, True
    if not hive_like:
        return {}, False
    normalized, complete = _normalize(sql, hive_like=True)
    macros = {}
    try:
        lines = [0] + [match.end() for match in re.finditer("\n", sql)]
        for start, end in _statement_slices(normalized, reader):
            text = normalized[start:end].rstrip()
            match = _MACRO.fullmatch(text)
            if not match:
                complete = False
                continue
            name = match[1].lower()
            try:
                macros[name] = _read_macro(normalized, start, start + len(text), reader, lines, match)
            except SqlglotError:
                macros[name] = None
            if macros[name] is None:
                complete = False
            else:
                # The separate definitions have no coordinates in the ETL
                # source. Keep semantic markers about the written JSON
                # literal; actual arguments retain their own positions.
                for part in macros[name].body.walk():
                    for key in ("start", "end", "line", "col"):
                        part.meta.pop(key, None)
    except (SqlglotError, RecursionError):
        complete = False
    return macros, complete


def _table_identity(table):
    return tuple(part.name.casefold() for part in table.parts)


def _literal_partition(partition):
    if not isinstance(partition, exp.Partition) or not partition.expressions:
        return None
    items = {}
    for pair in partition.expressions:
        if (not isinstance(pair, exp.EQ) or not isinstance(pair.this, exp.Column)
                or pair.this.table or not isinstance(pair.expression, exp.Literal)):
            return None
        name = pair.this.name.casefold()
        if name in items:
            return None
        items[name] = (pair.expression.this, pair.expression.is_string)
    return items


def _drop_partition_signature(node):
    if not isinstance(node, exp.Alter) or node.kind.upper() != "TABLE":
        return None
    if (not isinstance(node.this, exp.Table) or not node.this.db
            or any(node.args.get(key) for key in ("only", "cascade", "iceberg", "cluster", "partition"))):
        return None
    actions = node.args.get("actions") or []
    if len(actions) != 1 or not isinstance(actions[0], exp.DropPartition):
        return None
    action = actions[0]
    if (len(action.expressions) != 1
            or any(value for key, value in action.args.items() if key not in ("expressions", "exists"))):
        return None
    partition = _literal_partition(action.expressions[0])
    return (_table_identity(node.this), partition) if partition else None


def _insert_table(statement):
    if not isinstance(statement, exp.Insert):
        return None
    target = statement.this
    if isinstance(target, exp.Schema):
        target = target.this
    return target if isinstance(target, exp.Table) else None


def _reads_table(statement, table):
    query = statement if isinstance(statement, exp.Query) else statement.expression
    for read in query.find_all(exp.Table):
        other = _table_identity(read)
        # An unqualified scan with the same basename might read the target.
        if other and all(left == right for left, right in zip(reversed(table), reversed(other))):
            return True
    return False


def _partition_maintenance_is_independent(drop, following):
    table, partition = drop
    target = _insert_table(following[0]) if following else None
    if (target is None or _table_identity(target) != table
            or _literal_partition(target.args.get("partition")) != partition):
        return False
    return not any(_reads_table(statement, table) for statement in following)


def _write_routing_is_independent(following):
    written = set()
    for statement in following:
        if any(_reads_table(statement, table) for table in written):
            return False
        target = _insert_table(statement)
        if target is not None:
            written.add(_table_identity(target))
    return True


def _unbound_freemarker_sink_is_independent(statement, suffix):
    """Prove only relation-name non-overlap, never a physical write target."""
    # Extra write clauses (e.g. Spark REPLACE WHERE or RETURNING) can
    # read the unknown target even without an explicit FROM reference.
    accepted = {"this", "expression", "with_", "overwrite"} if isinstance(statement, exp.Insert) else {
        "this", "expression", "with_", "kind", "replace"
    }
    if any(value for key, value in statement.args.items() if key not in accepted):
        return False
    # Inspect the entire INSERT, including any attached WITH, subqueries and
    # all branches. Include even CTE references in the conservative check.
    # A synthesized scope exposes arguments, not an inventory of reads
    # performed by the original table function. It is not a plain subquery.
    if (any(isinstance(relation, exp.UDTF) or relation.meta.get("pruning_from_generator")
            for relation in statement.find_all(exp.UDTF, exp.Subquery))
            or any(node.args.get("recursive") for node in statement.find_all(exp.With))
            or any(node.args.get("into") for node in statement.find_all(exp.Query))):
        return False
    for clause in statement.find_all(exp.From, exp.Join):
        relation = clause.this
        if not (isinstance(relation, exp.Table)
                or (isinstance(relation, exp.Subquery) and isinstance(relation.this, exp.Query))):
            return False
    target = _fm_write_target(statement)
    if target is None or any(value for key, value in target.args.items() if key not in {"this", "partition"}):
        return False
    for read in statement.find_all(exp.Table):
        if read is target:
            continue
        parts = read.parts
        if (not 1 <= len(parts) <= 3
                or any(not isinstance(part, exp.Identifier) or not _FORMAL_NAME.fullmatch(part.name)
                       for part in parts)
                or any(value for key, value in read.args.items()
                       if key not in {"this", "db", "catalog", "alias"})
                # Spark provider.`path` can read a file instead of a table.
                or (len(parts) == 2 and parts[-1].quoted)
                or parts[-1].name.casefold() in {suffix.casefold(), "_ft"}):
            return False

    scopes = traverse_scope(statement)
    if not scopes:
        return False
    for scope in scopes:
        names = [name.casefold() for name in scope.selected_sources]
        if len(names) != len(set(names)) or "" in names:
            return False
        visible = set(names)
        outer = scope
        while outer.can_be_correlated and outer.parent is not None:
            outer = outer.parent
            visible.update(name.casefold() for name in outer.selected_sources)
        if any(column.table and column.table.casefold() not in visible for column in scope.columns):
            return False
    return True


def parse_result_statements(
    sql: str, dialect: str, *, udf_sql: str | None = None,
    unresolved_settings: list[tuple[int, str]] | None = None,
) -> tuple[list[exp.Expression], bool]:
    """Return analyzable output candidates in order, plus completeness.

    The caller decides whether an output candidate is transient or terminal.
    Unsupported active statements do not hide recoverable neighboring outputs,
    but they prevent the returned script from proving an absent output path.
    The optional diagnostic collects only locations and keys, never values.
    """
    spark = dialect.lower() == "spark"
    hive = dialect.lower() == "hive"
    hive_like = dialect.lower() in {"hive", "spark", "spark2", "databricks"}
    try:
        reader = (_SparkPruningDialect() if spark else _HivePruningDialect() if hive
                  else Dialect.get_or_raise(dialect))
        sql_input, fm_sink, fm_failure = _inspect_fm(sql, reader) if hive_like else (sql, None, None)
        normalized, complete = _normalize(sql_input, hive_like=hive_like)
        complete = complete and fm_failure is None
        task_starts = _export_task_starts(normalized, reader)
    except (SqlglotError, ValueError):
        return [], False
    lines = [0] + [match.end() for match in re.finditer("\n", sql)]
    # Don't describe a setting as active if unrendered control may have
    # conditionally emitted it. The normal completeness result is unchanged.
    statements_unconditional = complete and not _FM_OTHER_CONTROL.search(normalized)
    settings_are_locatable = unresolved_settings is not None and hive_like and statements_unconditional
    supplied_macros, external_complete = _read_external_macros(udf_sql, reader, hive_like)
    macros = dict(supplied_macros)
    function_bindings = {}
    complete &= external_complete
    results = []
    fixed_explode_keys = []
    select_generators = []
    rebound_functions = {}
    pending_drops = []
    routing_scopes = {}
    slices = []
    for task, (lo, hi) in enumerate(zip(task_starts, task_starts[1:] + [len(normalized)])):
        try:
            slices.extend((task, lo + start, lo + end)
                          for start, end in _statement_slices(normalized[lo:hi], reader))
        except (SqlglotError, ValueError):
            complete = False
    current_task = 0
    unresolved_function_ddl = False
    unbound_sink_is_terminal = False
    unbound_sink_has_closed_prelude = True
    resource_prelude_open = True
    spark_layout_configured = False
    spark_keep_sql_escapes = None
    spark_store_temp_plan = None
    for index, (task, start, end) in enumerate(slices):
        if task != current_task:
            macros = dict(supplied_macros)
            function_bindings.clear()
            unresolved_function_ddl = False
            current_task = task
            resource_prelude_open = True
            spark_layout_configured = False
            spark_keep_sql_escapes = None
            spark_store_temp_plan = None
        statement = normalized[start:end].rstrip()
        unsupported_statement = False
        if fm_sink is not None and fm_sink.literal is None and end <= fm_sink.offset:
            setting = _SET.fullmatch(statement)
            # Other accepted setup can change relation/function bindings. Do
            # not use it to close an unknown write's execution scope.
            unbound_sink_has_closed_prelude &= bool(
                setting and _operational_setting(setting, dialect.lower())
            )
        try:
            macro = _MACRO.fullmatch(statement) if hive_like else None
            if macro:
                name = macro[1].lower()
                rebound_functions.setdefault(task, set()).add(name)
                macros[name] = _read_macro(normalized, start, start + len(statement), reader, lines, macro)
                complete = complete and macros[name] is not None
                continue
            drop = _DROP_MACRO.fullmatch(statement) if hive_like else None
            if drop:
                name = drop[1].lower()
                rebound_functions.setdefault(task, set()).add(name)
                macros.pop(name, None)
                continue
            registration = _TEMP_FUNCTION.fullmatch(statement) if hive_like else None
            if registration:
                name = registration[1].lower()
                rebound_functions.setdefault(task, set()).add(name)
                # A separately supplied body describes this registered function.
                # An in-script macro is a different binding, and a change of
                # registered implementation makes a by-name body ambiguous.
                signatures = function_bindings.setdefault(name, set())
                signatures.add(statement)
                if name in supplied_macros and len(signatures) == 1:
                    macros[name] = supplied_macros[name]
                else:
                    macros.pop(name, None)
                continue
            if hive_like and _FUNCTION_DDL.match(statement):
                unresolved_function_ddl = True
            setting = _SET.fullmatch(statement) if hive_like else None
            if spark and statements_unconditional and setting:
                storage = _SPARK_TEMP_VIEW_STORAGE.fullmatch(sql[start:end].rstrip())
                if storage:
                    # A literal setting controls how later SQL temporary
                    # views are stored, not how prior views were registered.
                    spark_store_temp_plan = storage[1].lower() == "true"
                    continue
            if spark and setting and _spark_standard_layout_setting(setting):
                spark_layout_configured = True
                continue
            if setting and _operational_setting(setting, dialect.lower()):
                continue
            if setting and setting[1].casefold() in _WRITE_ROUTING_SETTINGS:
                routing_scopes.setdefault(task, len(results))
                continue
            if hive_like and _ADD.fullmatch(statement):
                continue
            # Replacing a JAR doesn't certify the version described by an
            # external UDF body. Preserve uncertainty when such SQL is supplied.
            if (hive_like and resource_prelude_open and not udf_sql
                    and _is_adjacent_jar_replacement(sql, slices, index)):
                # The following ADD goes through the existing resource path.
                continue
            resource_prelude_open = False
            node = _parse_at(normalized, start, end, reader, lines, keep_sql_escapes=spark_keep_sql_escapes)
            if spark and isinstance(node, (exp.Create, exp.Drop)) and node.kind in {"FUNCTION", "MACRO"}:
                unresolved_function_ddl = True
            if hive_like and (drop := _drop_partition_signature(node)):
                pending_drops.append((task, len(results), drop))
                continue
            if isinstance(node, exp.Query):
                supported = node.args.get("into") is None
            elif isinstance(node, exp.Insert):
                supported = isinstance(node.expression, exp.Query)
            elif isinstance(node, exp.Create) and node.kind.upper() in {"TABLE", "VIEW", "MATERIALIZED VIEW"}:
                if node.expression is None and node.kind.upper() == "TABLE":
                    continue  # Schema-only DDL does not consume data.
                supported = isinstance(node.expression, exp.Query)
            else:
                supported = False
            if supported:
                if not unresolved_function_ddl and "split" not in macros and "split" not in function_bindings:
                    for splitter in node.find_all(exp.RegexpSplit):
                        start, stop = splitter.meta.get("start"), splitter.meta.get("end")
                        if (isinstance(start, int) and isinstance(stop, int)
                                and sql[start:stop + 1].casefold() == "split"
                                and not isinstance(splitter.parent, exp.Dot)):
                            splitter.meta["pruning_builtin_split"] = True
                native_json = (not unresolved_function_ddl
                               and "get_json_object" not in macros and "get_json_object" not in function_bindings)
                if (hive or spark) and native_json:
                    _mark_json_text_extractions(node, sql)
                native_tuple = (external_complete and not unresolved_function_ddl
                                and "json_tuple" not in macros and "json_tuple" not in function_bindings)
                if (hive or spark) and native_tuple:
                    _mark_native_json_tuples(node, sql, spark=spark, keep_sql_escapes=spark_keep_sql_escapes)
                if spark and complete and not udf_sql and not unresolved_function_ddl and not any(
                    name in macros or name in function_bindings for name in _EXPLODE_ROW_BUILTINS
                ):
                    fixed_explode_keys.extend((task, lateral, key)
                                              for lateral, key in _fixed_spark_explode_keys(node, sql))
                if spark:
                    for collect in (_spark_select_generators, _spark_lateral_scalar_generators,
                                    _spark_from_generators):
                        select_generators.extend(
                            (task, select, slot, call, proof) for select, slot, call, proof in collect(
                                node, sql, prove_shape=complete and not udf_sql and not unresolved_function_ddl,
                                native_tuple=native_tuple, keep_sql_escapes=spark_keep_sql_escapes,
                            )
                        )
                if spark and not unresolved_function_ddl and "struct" not in macros and "struct" not in function_bindings:
                    for constructor in node.find_all(exp.Struct):
                        if (not _original_call_is(constructor, sql, "struct")
                                or not any(field.is_star for field in constructor.expressions)):
                            continue
                        constructor.meta["pruning_struct_star"] = True
                        serializer = constructor.parent
                        if (len(constructor.expressions) == 1 and type(serializer) is exp.JSONFormat
                                and set(serializer.args) == {"this"} and _original_call_is(serializer, sql, "to_json")
                                and "to_json" not in macros and "to_json" not in function_bindings):
                            serializer.meta["pruning_struct_star_json"] = True
                if spark and not unresolved_function_ddl and not any(
                    name in macros or name in function_bindings for name in ("to_json", "named_struct")
                ):
                    # Capture the original pair before a macro can create
                    # either the serializer or the struct in the parsed tree.
                    for call in node.find_all(exp.JSONFormat):
                        if (set(call.args) == {"this"} and isinstance(call.this, exp.Struct)
                                and call.this.meta.get("pruning_literal_named_struct")):
                            call.meta["pruning_fixed_named_json"] = True
                if hive_like:
                    _normalize_tables(node)
                    node, expanded = _expand_macros(node, macros, reader)
                    complete &= expanded
                    _normalize_bigint_cast(node, macros, function_bindings)
                complete &= _mark_template_references(node)
                if hive or spark:
                    _finalize_native_json_paths(node, native=native_json, hive=hive)
                if spark_layout_configured and _observes_execution_layout(node):
                    complete = False
                node.meta["pruning_export_task"] = task
                if (spark and isinstance(node, exp.Create) and node.kind == "VIEW"
                        and spark_store_temp_plan is not None):
                    node.meta["pruning_spark_store_temp_plan"] = spark_store_temp_plan
                if fm_sink is not None and start <= fm_sink.offset < end:
                    table = _fm_write_target(node)
                    # Verify that the marker occupies the actual sink binding.
                    if (table is not None and table.name == "_ft" and not table.db and not table.catalog
                            and table.this.meta.get("start") == fm_sink.offset):
                        node.meta["pruning_freemarker_sink"] = True
                        if fm_sink.literal is None:
                            node.meta["pruning_unbound_sink"] = True
                            unbound_sink_is_terminal = index == len(slices) - 1
                        else:
                            literal_table = exp.to_table(fm_sink.literal)
                            for part in ("this", "db", "catalog"):
                                table.set(part, literal_table.args.get(part))
                results.append(node)
            else:
                complete = False
                unsupported_statement = True
        except (SqlglotError, RecursionError):
            complete = False
            unsupported_statement = True
        if spark and unsupported_statement:
            spark_store_temp_plan = None
            # An explicit mode identifies the JSON key here, but it also
            # changes other string semantics. Do not make this SET operational
            # or use it to reopen script-wide negative evidence.
            mode = (_SPARK_STRING_ESCAPE_MODE.fullmatch(sql[start:end].rstrip())
                    if statements_unconditional else None)
            spark_keep_sql_escapes = mode[1].lower() == "true" if mode else None
        if (unsupported_statement and settings_are_locatable and unresolved_settings is not None
                and len(unresolved_settings) < _MAX_SET_LOCATIONS
                and (location := _SET_LOCATION.match(sql, start, end))):
            unresolved_settings.append((bisect_right(lines, start), location[1]))
    if fm_sink is not None:
        complete &= (len(results) == 1 and results[0].meta.get("pruning_freemarker_sink") is True)
        if complete and fm_sink.literal is None:
            try:
                complete = (len(task_starts) == 1 and unbound_sink_is_terminal
                            and unbound_sink_has_closed_prelude
                            and _unbound_freemarker_sink_is_independent(results[0], fm_sink.suffix))
            except (SqlglotError, RecursionError):
                complete = False
    for task, first, drop in pending_drops:
        following = [node for node in results[first:] if node.meta["pruning_export_task"] == task]
        complete &= _partition_maintenance_is_independent(drop, following)
    for task, first in routing_scopes.items():
        following = [node for node in results[first:] if node.meta["pruning_export_task"] == task]
        complete &= _write_routing_is_independent(following)
    if complete:
        for task, lateral, key in fixed_explode_keys:
            if not rebound_functions.get(task, set()).intersection(_EXPLODE_ROW_BUILTINS):
                lateral.meta["pruning_fixed_explode_key"] = key
    for task, owner, slot, call, proof in select_generators:
        if slot is None:  # Native LATERAL scalar argument; retain the relation and its correlation.
            carrier, actual = owner, owner.this
        else:
            if slot >= len(owner.selects):
                continue
            carrier = owner.selects[slot]
            actual = spark_generator_call(carrier)
        trusted = (proof is not None and actual is call
                   and (complete or proof.values == "tuple")
                   and not proof.bindings.intersection(rebound_functions.get(task, ())))
        carrier.meta[_SPARK_GENERATOR_META] = proof if trusted else _SparkGeneratorContract()
    return results, complete
