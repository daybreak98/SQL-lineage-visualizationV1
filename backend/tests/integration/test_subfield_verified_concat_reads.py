from dataclasses import replace
from hashlib import sha256
import time

from fastapi.testclient import TestClient

from app.main import app
from app.services.subfield_function_contract import BindingReceipt, Invocation, ReceiptRegistry
from app.services.subfield_function_observation import (
    Approval, BoundArgument, CONCAT_BUILTIN, FunctionAuthority, LiveObservation, ManagedRun, ObservedCall,
    OUTPUT_BUILTIN,
)


SQL = ("CREATE VIEW v AS WITH c AS (SELECT s.j FROM src s) "
       "SELECT get_json_object(c.j,CONCAT('$.','k')) AS hit FROM c")


def _request_with_server_binding(monkeypatch, *, shadowed=False):
    """Exercise the real endpoint with a fixture for its server-owned live observer."""
    managed = ManagedRun("a09-fixture", "run", "session")
    digest = sha256(SQL.encode("utf-8")).hexdigest()
    engine, generation = "fixture-spark", "generation-1"
    end = SQL.index(" AS hit")
    outer = Invocation(1, SQL.index("get_json_object"), end, OUTPUT_BUILTIN, "1",
                       "(string,string)->string", OUTPUT_BUILTIN, 2)
    inner = Invocation(1, SQL.index("CONCAT"), end - 1, CONCAT_BUILTIN, "1",
                       "(string,string)->string", CONCAT_BUILTIN, 2)

    def receipt(name, call):
        return BindingReceipt(name, digest, "spark", engine, generation, int(time.time()) + 600,
                              call.statement_index, call.call_start, call.call_end, call.implementation_id,
                              call.implementation_version, call.overload_signature)

    def arg(text):
        start = SQL.index(text)
        return BoundArgument((start, start + len(text)), "string", False)

    resolved = replace(inner, implementation_id="custom:concat", resolved_builtin_id=None) if shadowed else inner
    live = LiveObservation(managed, digest, "spark", "fixture-observer", engine, "fixture-build", generation, (
        ObservedCall(resolved, (arg("'$.'"), arg("'k'")), "string"),
        ObservedCall(outer, (arg("c.j"), BoundArgument((inner.call_start, inner.call_end), "string", False)), "string"),
    ))
    approval = Approval(managed.task_id, managed.session_id, live.collector_id, live.engine_build, "concat", "reader")

    def current(run, sql_sha, dialect, decide):
        assert (run, sql_sha, dialect) == (managed, digest, "spark")
        return decide(live)

    authority = FunctionAuthority((approval,), ReceiptRegistry((receipt("concat", inner), receipt("reader", outer))),
                                  (), current)
    monkeypatch.setattr(app.state, "subfield_function_authority", authority, raising=False)

    async def managed_app(scope, receive, send):
        if scope["type"] == "http":
            scope.setdefault("state", {})["subfield_managed_function_run"] = managed
        await app(scope, receive, send)

    with TestClient(managed_app) as client:
        response = client.post("/api/sql/subfield-lineage", json={
            "sql": SQL, "dialect": "spark", "function_binding_receipt_id": "concat",
        })
    assert response.status_code == 200, response.text
    return response.json()


def test_verified_concat_promotes_the_original_call_to_an_exact_physical_read(monkeypatch):
    facts = _request_with_server_binding(monkeypatch)
    evidence = facts["builtin_concat_path_evidence"]
    assert evidence["path"] == "$.k" and evidence["pruning_authorized"] is False
    [read] = [r for r in facts["uses"] if r["kind"] == "EXTRACT"]
    assert (read["source"], read["column"], read["path"]) == ("src", "j", "$.k")
    assert facts["unknowns"] == []
    [root] = [r for r in facts["mappings"] if r["root"]]
    assert root["kind"] == "EXTRACT" and root["inputs"][0]["path"] == "$.k"
    assert "json_path_position" not in read
    pos = read["json_path_expression_position"]
    assert SQL[pos["start"]:pos["end"]] == "CONCAT('$.','k')"
    assert evidence["argument_spans"] == read["json_path_argument_positions"]


def test_same_receipt_does_not_promote_a_shadowed_concat(monkeypatch):
    facts = _request_with_server_binding(monkeypatch, shadowed=True)
    assert "builtin_concat_path_evidence" not in facts
    assert not any(r["kind"] == "EXTRACT" for r in facts["uses"])
    assert "UNSUPPORTED_JSON_PATH" in {r["code"] for r in facts["unknowns"]}
