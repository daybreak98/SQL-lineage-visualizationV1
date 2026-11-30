"""Read-only analysis of JSON paths for the subfield workbench."""

import logging
from typing import Annotated, Literal

import sqlglot
from fastapi import APIRouter, HTTPException, Request
from sqlglot import Dialect
from sqlglot.tokens import TokenType
from pydantic import BaseModel, Field, SkipValidation, field_validator, model_validator

from app.middleware.local_delivery import MAX_SQL_CHARS
from app.api.subfield_fact_cache import FactCacheRoute, fact_key, read_facts, propose_facts
from app.api.composition_controller import CompositionRequest, compose_lineage

router = APIRouter(route_class=FactCacheRoute)
MAX_PRUNING_SQL_CHARS = 512 * 1024
SUPPORTED_SQLGLOT_VERSION = "30.31.0"


class SourceSchema(BaseModel):
    columns: list[str]
    complete: bool = False
    version: str = ""
    evidence: str = ""
    select_star_order: dict | None = None
    json_paths: dict[str, list[str]] | None = None
    column_types: dict[str, str] | None = Field(
        default=None, description="Physical column names and types from this schema snapshot; not a JSON key inventory."
    )


class ProtectedOutput(BaseModel):
    statement: int = Field(ge=1)
    scope: str
    slot: int = Field(ge=1)


class CandidateKeys(BaseModel):
    source: str = Field(min_length=1)
    column: str = Field(min_length=1)
    keys: list[Annotated[str, Field(max_length=256)]] = Field(min_length=1, max_length=50)
    key_format: Literal["literal_key"] | None = Field(
        default=None, description="keys are exact top-level JSON member names; path expressions are unsupported.",
    )


class PruningTarget(BaseModel):
    source: str = Field(min_length=1)
    column: str = Field(min_length=1)
    paths: list[Annotated[str, Field(max_length=1024)]] | None = Field(default=None, max_length=5000)


class UdfFieldUsage(BaseModel):
    name: str = Field(min_length=1, max_length=194, description="SQL function name, including any qualifier.")
    field: str = Field(min_length=1, max_length=128, description="Column name at the SQL argument site.")
    paths: list[Annotated[str, Field(min_length=2, max_length=1024)]] = Field(max_length=100)

    @field_validator("paths")
    @classmethod
    def concrete_paths(cls, paths):
        from app.services.subfield_pruning import decode_candidate

        if any(decode_candidate(path) is None for path in paths):
            raise ValueError("Use a concrete JSON path with member names or array indices.")
        return paths


class SubfieldRequest(BaseModel):
    mode: Literal["analyze"] = "analyze"
    sql: str = Field(min_length=1, max_length=MAX_PRUNING_SQL_CHARS, description=(
        "SQL over 64 Ki characters requires pruning_targets (pruning only) or allow_long_reads (ordinary reads only)."
    ))
    dialect: Literal["hive", "spark"] = "spark"
    allow_long_reads: bool = False
    require_complete_key_inventory: bool = False
    source_schemas: dict[str, SourceSchema] | None = None
    template_render_context: SkipValidation[dict | None] = None
    function_binding_receipt_id: SkipValidation[str | None] = None
    include_two_step_evidence: bool = False
    protected_outputs: list[ProtectedOutput] | None = None
    candidate_keys: list[CandidateKeys] | None = Field(default=None, max_length=25)
    pruning_targets: list[PruningTarget] | None = Field(default=None, max_length=25)
    udf_sql: str | None = Field(default=None, max_length=MAX_SQL_CHARS)
    udf_field_usage: list[UdfFieldUsage] | None = Field(default=None, max_length=25)

    @model_validator(mode="before")
    @classmethod
    def validate_sql_budget(cls, value):
        if isinstance(value, dict) and value.get("mode", "analyze") == "analyze":
            sql = value.get("sql")
            widened = value.get("pruning_targets") is not None or value.get("allow_long_reads") is True
            limit = MAX_PRUNING_SQL_CHARS if widened else MAX_SQL_CHARS
            if isinstance(sql, str) and len(sql) > limit:
                # Preserve the field error without echoing hundreds of KiB of SQL or the request body.
                raise HTTPException(status_code=422, detail=[{
                    "loc": ["body", "SubfieldRequest", "sql"], "type": "string_too_long",
                    "msg": f"String should have at most {limit} characters",
                    "ctx": {"max_length": limit},
                }])
        return value

    @model_validator(mode="before")
    @classmethod
    def validate_candidate_key_formats(cls, value):
        # Validate at request level, where the original array indices are known.
        candidates = value.get("candidate_keys") if isinstance(value, dict) else None
        if not isinstance(candidates, (list, tuple)):
            return value
        errors = []
        for index, candidate in enumerate(candidates):
            if not isinstance(candidate, dict):
                continue
            fields = []
            if candidate.get("key_format") not in (None, "literal_key"):
                fields.append("key_format")
            fields.extend(field for field in ("path", "paths", "literal_key") if field in candidate)
            errors.extend({"loc": ["body", "candidate_keys", index, field]} for field in fields)
        if errors:
            # Only fixed field names and original indices are safe to return.
            raise HTTPException(status_code=422, detail={
                "code": "UNSUPPORTED_CANDIDATE_KEY_FORMAT",
                "message": "Supply top-level member names in keys with key_format='literal_key'; JSON paths are not supported.",
                "loc": errors[0]["loc"],
                "errors": errors,
            })
        return value


def _has_insert_token(sql: str) -> bool:
    # Cheap lexical admission only. WriteScope's same-run statement events,
    # not this probe, determine supported writes and build their evidence.
    if "insert" not in sql.lower():
        return False
    try:
        return any(tok.token_type is TokenType.INSERT for tok in Dialect.get_or_raise("spark").tokenize(sql))
    except Exception:
        return False  # Keep normal parser/recovery behavior on lexical errors.


def _joint_review_request(request, http_request):
    ports = request.protected_outputs
    return (http_request is not None
            and getattr(http_request.app.state, "a02_joint_review_enabled", False) is True
            and request.dialect == "spark" and bool(request.candidate_keys)
            and not request.include_two_step_evidence and ports is not None and len(ports) == 2
            and ports[0].statement == ports[1].statement == 1
            and bool(ports[0].scope) and ports[0].scope == ports[1].scope
            and ports[0].slot != ports[1].slot)


def _pruning_result(request: SubfieldRequest, schemas: dict, uses: list) -> dict:
    from app.services.subfield_pruning import assess_pruning

    inventories = {
        name: schema.json_paths for name, schema in (request.source_schemas or {}).items()
        if schema.json_paths is not None
    }
    return assess_pruning(
        request.sql, request.dialect, [target.model_dump() for target in request.pruning_targets or []],
        schemas, inventories, uses, udf_sql=request.udf_sql,
        require_complete_key_inventory=request.require_complete_key_inventory,
        udf_field_usage=[item.model_dump() for item in request.udf_field_usage or ()],
    )


@router.post("/sql/subfield-lineage")
def analyze_subfield_lineage(request: SubfieldRequest | CompositionRequest, http_request: Request = None) -> dict:
    if sqlglot.__version__ != SUPPORTED_SQLGLOT_VERSION:
        raise HTTPException(status_code=503, detail={
            "code": "UNSUPPORTED_SQLGLOT_VERSION",
            "expected": SUPPORTED_SQLGLOT_VERSION,
            "actual": sqlglot.__version__,
        })
    if isinstance(request, CompositionRequest):
        return compose_lineage(request)

    from app.services.subfield import SourceSchemaConflict, analyze_subfields

    schemas = {relation: schema.model_dump(exclude={"json_paths"}, exclude_none=True)
               for relation, schema in (request.source_schemas or {}).items()}
    # Long ordinary reads are explicit; keep long pruning and the default API unchanged.
    if len(request.sql) > MAX_SQL_CHARS:
        has_review_options = (request.protected_outputs is not None
                              or request.candidate_keys is not None or request.include_two_step_evidence
                              or request.function_binding_receipt_id is not None
                              or request.template_render_context is not None)
        ordinary_long_read = (request.allow_long_reads and request.pruning_targets is None
                              and not has_review_options and request.udf_sql is None)
        if not ordinary_long_read:
            if not request.pruning_targets or has_review_options:
                raise HTTPException(status_code=422, detail={
                    "code": "LONG_SQL_PRUNING_ONLY",
                    "message": "长 SQL 请指定剪枝目标，或单独开启 allow_long_reads 读取。",
                })
            return {"pruning": _pruning_result(request, schemas, [])}

    reviewing = request.protected_outputs is not None or request.candidate_keys is not None
    scope_enabled = (request.dialect == "spark" and http_request is not None
                     and getattr(http_request.app.state, "etl_write_scope_enabled", False) is True)
    explicit_scope = scope_enabled and getattr(
        http_request.app.state, "etl_write_scope_explicitly_enabled", True) is True
    scope_request = request.protected_outputs is None and not request.include_two_step_evidence
    automatic_scope = scope_enabled and scope_request and _has_insert_token(request.sql)
    function_capture = None
    function_block = None
    if request.function_binding_receipt_id is not None and not automatic_scope:
        from app.services.subfield_function_observation import begin

        function_capture = begin(http_request, request)
    joint_review = _joint_review_request(request, http_request)
    # Selected evidence belongs to this review's actual resolver run. Never
    # use or populate its ordinary analysis key with a review snapshot.
    lexical_protection = bool(request.protected_outputs) and any("select_star_order" in s for s in schemas.values())
    # A legacy selector addresses lexical slots. Never reuse a warmed
    # unselected response whose root slots may have an expanded layout.
    key = None if joint_review or lexical_protection or function_capture is not None else fact_key(
        http_request, request.sql, request.dialect, schemas, analyze_subfields, etl=automatic_scope)
    result = None if joint_review or function_capture is not None else read_facts(key, etl=automatic_scope)
    # A03 snapshots carry analysis output only. Keep the write block aside
    # so both cold and warm responses attach it after the current review.
    write_block = result.pop("etl_write_scope", None) if automatic_scope and result is not None else None
    write_scope = local_reads = None
    retained = result.pop("_two_step_v1", None) if result is not None else None
    if result is None:
        try:
            hooks = {}
            if joint_review:
                from app.services.etl_write_scope import SelectedRootReads

                local_reads = SelectedRootReads(request.protected_outputs, joint_enabled=True)
                hooks = {"observe_bound_query": local_reads.observe}
            elif automatic_scope or (explicit_scope and scope_request):
                from app.services.etl_write_scope import WriteScope

                write_scope = WriteScope()
                hooks = {"observe_bound_query": write_scope.observe_query,
                         "observe_statement": write_scope.observe_statement}
            elif explicit_scope and request.protected_outputs and request.candidate_keys:
                from app.services.etl_write_scope import SelectedRootReads

                local_reads = SelectedRootReads(request.protected_outputs)
                hooks = {"observe_bound_query": local_reads.observe}
            if function_capture is not None:
                previous = hooks.get("observe_bound_query")

                def observe(analysis, event):
                    if previous is not None:
                        previous(analysis, event)
                    function_capture.observe(analysis, event)

                hooks["observe_bound_query"] = observe
                if function_capture.is_concat:
                    hooks["observe_concat_literal_site"] = function_capture.observe_concat
            if lexical_protection:
                hooks["allow_root_ordered_star"] = False
            result = analyze_subfields(request.sql, request.dialect, schemas, **hooks)
            if function_capture is not None and (function_capture.is_concat or function_capture.is_hive_root_array):
                def replay_path(verified):
                    # Keep observations tied to one analysis run even when write observers are enabled.
                    replay_scope = type(write_scope)() if write_scope is not None else None
                    replay_hooks = ({"observe_bound_query": replay_scope.observe_query,
                                     "observe_statement": replay_scope.observe_statement}
                                    if replay_scope is not None else {})
                    proof_key = "verified_hive_root" if function_capture.is_hive_root_array else "verified_concat"
                    replay_hooks[proof_key] = verified
                    facts = analyze_subfields(request.sql, request.dialect, schemas, **replay_hooks)
                    return facts, replay_scope

                accepted = function_capture.result(result, replay_verified_path=replay_path)
                if accepted is not None:
                    (result, write_scope), function_block = accepted
        except SourceSchemaConflict as exc:
            raise HTTPException(status_code=422, detail={
                "code": "CONFLICTING_SOURCE_SCHEMAS", "relations": exc.relations,
            }) from exc
        if automatic_scope:
            write_block = write_scope.result(result["coverage"]["parsed"] and not result["coverage"]["partial"])
            if write_block is not None and write_block.get("writes"):
                # Publish the same-run facts and scoped writes atomically.
                # Request-specific review must never enter this snapshot.
                propose_facts(http_request, key, {**result, "etl_write_scope": write_block}, etl=True)
        elif not reviewing and function_capture is None:
            propose_facts(http_request, key, result)
    if reviewing:
        from app.services.subfield_review import build_review

        ports = [output.model_dump() for output in request.protected_outputs or []]
        if request.candidate_keys is None:
            result["review"] = build_review(result, ports)
        else:
            result["review"] = build_review(
                result, ports,
                candidate_keys=[item.model_dump() for item in request.candidate_keys],
            )
        from app.services.subfield_branch_review import build_branch_review, is_coalesce_port_model

        if ports and any(is_coalesce_port_model(mapping) for mapping in result["mappings"]):

            branch_review = build_branch_review(result, ports)
            if branch_review.get("by_protected_output"):
                result["review"]["observed_branch_demands"] = branch_review
        if (request.include_two_step_evidence and len(ports) == 1 and request.source_schemas is None
                and "dialect" in request.model_fields_set):
            try:
                from app.services.subfield_static_evidence import static_extraction_evidence

                def publish(blocks):
                    facts = {k: v for k, v in result.items() if k != "review"}
                    propose_facts(http_request, key, {**facts, "_two_step_v1": blocks})

                evidence = static_extraction_evidence(request.sql, request.dialect, ports[0], result,
                                                      retained=retained, publish=publish if key is not None else None)
                if evidence is not None:
                    result["review"]["static_extraction_evidence"] = evidence
            except Exception:
                logging.getLogger(__name__).debug("Optional two-step evidence unavailable", exc_info=True)
    if local_reads is not None and result["coverage"]["parsed"] and not result["coverage"]["partial"]:
        local_reads.publish(result, [item.model_dump() for item in request.candidate_keys])
    if write_scope is not None and not automatic_scope:
        write_block = write_scope.result(result["coverage"]["parsed"] and not result["coverage"]["partial"])
    if write_block is not None:
        result = {**result, "etl_write_scope": write_block}
    # Response-only diagnostics/coordinates: never alter cached SQL facts,
    # review, rendered input, or the shared script/parser pipeline.
    if request.dialect == "spark" and "{%" in request.sql:
        from app.services.template_control_scan import observe_unrendered_template

        observation = observe_unrendered_template(request.sql, request.dialect)
        if observation is not None:
            result = {**result, "template_control_observation": observation,
                      "unknowns": [*result["unknowns"], {
                          "code": "TEMPLATE_RENDER_REQUIRED", "statement": None,
                          "position": observation["control_tags"][0],
                          "message": "Import the already-rendered SQL to analyze its active branch.",
                      }]}
    if function_capture is not None:
        if not (function_capture.is_concat or function_capture.is_hive_root_array):
            function_block = function_capture.result(result)
        if function_block is not None:
            name = ("builtin_hive_root_array_path_evidence" if function_capture.is_hive_root_array
                    else "builtin_concat_path_evidence" if function_capture.is_concat else "udf_output_path_evidence")
            result = {**result, name: function_block}
    if request.template_render_context is not None:
        from app.api.template_render_receipt import template_render_receipt

        # Only authenticated server middleware may assign this state. An
        # arbitrary task header, request field or receipt ID grants nothing.
        task_id = getattr(http_request.state, "subfield_render_task_id", None) if http_request is not None else None
        result = {**result, "template_render_receipt": template_render_receipt(
            request.template_render_context, request.sql, request.dialect, result, trusted_task_id=task_id)}
    if request.pruning_targets is not None:
        result = {**result, "pruning": _pruning_result(request, schemas, result.get("uses") or [])}
    return result
