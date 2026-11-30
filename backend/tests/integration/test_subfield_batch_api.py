import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.subfield_batch import analyze_export
from app.middleware.local_delivery import MAX_SQL_CHARS


ENDPOINT = "/api/sql/subfield-lineage"


def test_unmarked_sql_keeps_the_normal_api_request_and_response():
    sql = (
        "-- no exported tasks\r\n"
        "SET spark.executor.cores=3;\r\n"
        "WITH c AS (SELECT payload FROM demo.events)\r\n"
        "SELECT get_json_object(payload, '$.id') AS id FROM c;\r\n"
    )
    payload = {"sql": sql, "dialect": "spark"}
    with TestClient(app) as client:
        original = client.post(ENDPOINT, json=payload)
        assert original.status_code == 200
        calls = []

        def post(request):
            calls.append(request)
            response = client.post(ENDPOINT, json=request)
            return response.status_code, response.json()

        report = analyze_export(sql, "spark", post)
    assert calls == [payload]
    assert report["split"] is False
    assert report["tasks"][0]["start_line"] == 1
    assert report["tasks"][0]["analysis"] == original.json()


def test_oversize_export_submits_two_whole_tasks_and_preserves_source_coordinates():
    def task(n, dag, path):
        return (
            f"-- ##### 任务 {n}/2 | dagId: {dag} #####\r\n"
            "SET spark.executor.cores=3;\r\n"
            "-- " + "x" * (MAX_SQL_CHARS // 2) + "\r\n"
            "WITH c AS (SELECT payload FROM demo.events)\r\n"
            f"SELECT get_json_object(payload, '{path}') AS id FROM c;\r\n"
        )

    prefix = "-- export header\r\n"
    first = prefix + task(1, "101", "$.first")
    second = task(2, "202", "$.second")
    assert len(first) < MAX_SQL_CHARS and len(second) < MAX_SQL_CHARS
    sql = first + second
    with TestClient(app) as client:
        old = client.post(ENDPOINT, json={"sql": sql, "dialect": "spark"})
        assert old.status_code == 422
        assert old.json()["detail"][0]["type"] == "string_too_long"
        calls = []

        def post(request):
            calls.append(request)
            response = client.post(ENDPOINT, json=request)
            return response.status_code, response.json()

        report = analyze_export(sql, "spark", post)
    assert calls == [{"sql": part, "dialect": "spark"} for part in (first, second)]
    assert report["split"] is True
    one, two = report["tasks"]
    assert [(r["dag_id"], r["header_line"], r["start_line"]) for r in (one, two)] == [
        ("101", 2, 1), ("202", 7, 7),
    ]
    for chunk, path, file_line in [(one, "$.first", 6), (two, "$.second", 11)]:
        assert chunk["http_status"] == 200
        assert chunk["analysis"]["coverage"]["parsed"] is True
        read = next(row for row in chunk["analysis"]["uses"] if row["kind"] == "EXTRACT" and row["path"] == path)
        assert chunk["start_line"] + read["position"]["line"] - 1 == file_line


@pytest.mark.parametrize("prefix", [
    "",
    "-- ##### 任务 1/1 | dagId: 101 #####\n-- ##### 任务 2/2 | dagId: 202 #####\n",
])
def test_single_oversize_task_is_not_split_on_semicolons(prefix):
    sql = prefix + "-- " + "x" * MAX_SQL_CHARS + "\nSET spark.executor.cores=3;\nSELECT 1;"
    def post(_request):
        raise AssertionError("oversize task must not be sent")
    report = analyze_export(sql, "spark", post)
    assert report["split"] is False
    assert len(report["tasks"]) == 1
    task = report["tasks"][0]
    assert task["status"] == "SQL_TOO_LONG"
    assert task["sql_chars"] == len(sql)
    assert "dag_id" not in task
