from dataclasses import replace
from hashlib import sha256
import time

from fastapi.testclient import TestClient

from app.main import app
from app.services.subfield_function_contract import BindingReceipt, Invocation, ReceiptRegistry
from app.services.subfield_function_observation import (
    Approval, BoundArgument, FunctionAuthority, LiveObservation, ManagedRun, ObservedCall, OUTPUT_BUILTIN,
)


def analyze(path, monkeypatch, *, build="apache-hive:3.1.3", shadowed=False, dialect="hive"):
    sql = f"SELECT get_json_object(s.j,'{path}') AS hit FROM db.src s"
    digest = sha256(sql.encode()).hexdigest()
    run = ManagedRun("hive-root-fixture", "run", "session")
    call = Invocation(1, sql.index("get_json_object"), sql.index(" AS hit"), OUTPUT_BUILTIN,
                      "fixture", "(string,string)->string", OUTPUT_BUILTIN, 2)
    bound = replace(call, implementation_id="custom:reader", resolved_builtin_id=None) if shadowed else call

    def arg(text):
        start = sql.index(text)
        return BoundArgument((start, start + len(text)), "string", False)

    live = LiveObservation(run, digest, dialect, "fixture-collector", "hive", build, "generation", (
        ObservedCall(bound, (arg("s.j"), arg(f"'{path}'")), "string"),
    ))
    receipt = BindingReceipt("reader", digest, dialect, live.engine_id, live.session_generation,
                             int(time.time()) + 600, call.statement_index, call.call_start, call.call_end,
                             call.implementation_id, call.implementation_version, call.overload_signature)
    approval = Approval(run.task_id, run.session_id, live.collector_id, live.engine_build, "reader", "reader")

    def current(managed, sql_digest, dialect_name, decide):
        assert (managed, sql_digest, dialect_name) == (run, digest, dialect)
        return decide(live)

    authority = FunctionAuthority((approval,), ReceiptRegistry((receipt,)), (), current)

    async def managed_app(scope, receive, send):
        if scope["type"] == "http":
            scope.setdefault("state", {})["subfield_managed_function_run"] = run
        await app(scope, receive, send)

    # Each observation owns one binding, even when a test calls analyze repeatedly.
    with monkeypatch.context() as observation, TestClient(managed_app) as client:
        observation.setattr(app.state, "subfield_function_authority", authority, raising=False)
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": sql, "dialect": dialect, "function_binding_receipt_id": "reader",
        })
    assert response.status_code == 200, response.text
    return sql, response.json()


def extracts(facts):
    return [row for row in facts["uses"] if row["kind"] == "EXTRACT"]


def test_hive_313_native_dotted_root_array_keeps_the_original_path_span(monkeypatch):
    sql, facts = analyze("$.[0].accountGroupKey", monkeypatch)
    [read] = extracts(facts)
    assert (read["source"], read["column"], read["path"]) == ("db.src", "j", "$[0].accountGroupKey")
    assert read["path_tokens"] == [{"kind": "index", "value": 0}, {"kind": "key", "value": "accountGroupKey"}]
    pos = read["json_path_position"]
    assert sql[pos["start"]:pos["end"]] == "'$.[0].accountGroupKey'"


def test_dotted_root_proof_does_not_rewrite_a_nested_dot_or_standard_path(monkeypatch):
    assert not extracts(analyze("$.items.[0].key", monkeypatch)[1])
    [read] = extracts(analyze("$.items[0].key", monkeypatch)[1])
    assert read["path"] == "$.items[0].key"


def test_dotted_root_needs_the_exact_hive_build_and_native_binding(monkeypatch):
    for options in ({"build": "unknown"}, {"shadowed": True}, {"dialect": "spark"}):
        assert not extracts(analyze("$.[0].accountGroupKey", monkeypatch, **options)[1])
