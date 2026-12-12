"""Run with python tests/test_review_integrity.py. All inputs are synthetic."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import review


class ReviewIntegrity(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.base = Path(work.name)
        self.src = self.base / "task.sql"
        self.src.write_text(
            "WITH s AS (SELECT get_json_object(t.j,'$.dead') AS unused, t.id FROM db.t t) "
            "SELECT id FROM s", encoding="utf-8")
        self.args = ["--sql", str(self.src), "--dialect", "spark", "--table", "db.t",
                     "--column", "j", "--path", "$.dead"]

    def build(self, name, *args):
        dest = self.base / name
        dest.mkdir()
        with patch.object(sys, "argv", ["review.py", *self.args, "--out-dir", str(dest), *args]):
            return review.build(review.options(), dest)[0]

    def test_agreeing_unknown_replayed_once(self):
        self.build("prep", "--prepare-only")
        request = review.read_json(self.base / "prep/assessment-request.json")
        request["claims"] = [{"column":"j", "path":"$.dead", "prediction":"UNKNOWN",
                              "reason":"Check outer projection", "evidence":[
                                  {"line":1, "snippet":"get_json_object(t.j,'$.dead')"}]}]
        review.save(self.base / "claim", request)
        self.assertEqual(self.build("check", "--assessment", str(self.base / "claim")), 0)
        report = review.read_json(self.base / "check/agent-review.json")
        row, = report["comparison"]
        self.assertEqual(row["baseline_status"], "UNKNOWN")
        self.assertEqual((row["final_status"], row["verification"]), ("PRUNE", "EXPLICIT_RECHECK"))
        self.assertEqual(len(report["runs"]), 2)
        self.assertEqual(report["entries"][0]["status"], "PRUNE")

    def test_context_binds_schema_inventory_and_candidate_reference(self):
        def prepare(name, path, ref):
            review.save(self.base / "schema", {"db.t":{"columns":["id","j"], "complete":True,
                                                       "json_paths":{"j":[path]}}})
            review.save(self.base / "list", {"j":["$.x"]})
            self.build(name, "--prepare-only", "--schema", str(self.base / "schema"), "--schema-ref", "v1",
                       "--candidates", str(self.base / "list"), "--candidate-ref", ref)
            return review.read_json(self.base / name / "assessment-request.json")["context_sha256"]
        self.assertEqual(len({prepare("a","$.a","one"), prepare("b","$.b","one"),
                              prepare("c","$.a","two")}),3)

    def test_missing_or_broken_explicit_output(self):
        execute = subprocess.run
        for failure in ("crash", "missing", "bad_json", "missing_entry", "partial"):
            with self.subTest(failure=failure):
                def inject(cmd, **kwargs):
                    if "explicit-001.json" not in cmd:
                        return execute(cmd, **kwargs)
                    result_file = kwargs["cwd"] / "explicit-001.json"
                    if failure == "crash":
                        return subprocess.CompletedProcess(cmd, 9, "", "worker died")
                    if failure == "missing":
                        return subprocess.CompletedProcess(cmd, 0, "", "")
                    proc = execute(cmd, **kwargs)
                    if failure == "bad_json":
                        result_file.write_text("{", encoding="utf-8")
                    else:
                        result = review.read_json(result_file)
                        if failure == "missing_entry":
                            result["columns"]["j"]["entries"] = []
                        else:
                            result["engine_health"] = "PARTIAL"
                            result["columns"]["j"] = {"error":"column failed"}
                        review.save(result_file, result)
                    return proc
                with patch.object(subprocess, "run", inject):
                    self.assertNotEqual(self.build(failure, "--engine-only"), 0)
                data = review.read_json(self.base / failure / "agent-review.json")
                self.assertEqual(data["preflight_health"], "OK")
                self.assertNotEqual(data["engine_health"], "OK")
                self.assertNotEqual(data["review_health"], "OK")
                self.assertEqual(data["entries"][0]["status"], "UNKNOWN")
                self.assertTrue(data["runs"][-1]["errors"])

    def test_current_keep_check_stops_engine_prune_without_trusting_stale_checks(self):
        self.build("first", "--prepare-only")
        context = review.read_json(self.base / "first/assessment-request.json")["context_sha256"]
        check = dict(bucket="已取得", source="fixture-v1", line=1, column="j", path="$.dead",
                     basis="output_or_control", decision="KEEP", finding="independent review")
        for name, digest, status in (("current",context,"UNKNOWN"), ("stale","0"*64,"PRUNE")):
            review.save(self.base / "checks", [dict(check, context_sha256=digest)])
            self.build(name, "--engine-only", "--checks", str(self.base / "checks"))
            entry = review.read_json(self.base / name / "agent-review.json")["entries"][0]
            self.assertEqual((entry["engine_status"],entry["status"]), ("PRUNE",status))

    def test_missing_requested_column_cannot_pass_as_empty_success(self):
        self.src.write_text("SELECT t.j FROM db.t t", encoding="utf-8")
        self.args = self.args[:-2]
        execute = subprocess.run

        def drop_column(cmd, **kwargs):
            proc = execute(cmd, **kwargs)
            path = kwargs["cwd"] / "observed.json"
            result = review.read_json(path)
            result["columns"].clear()
            review.save(path, result)
            return proc

        with patch.object(subprocess, "run", drop_column):
            self.assertEqual(self.build("missing_col", "--engine-only"), 2)
        data = review.read_json(self.base / "missing_col/agent-review.json")
        self.assertNotEqual(data["review_health"], "OK")
        self.assertIn("缺少点名列", data["runs"][0]["errors"][0])

    def test_strict_inventory_and_explicit_plus_discovery(self):
        dest = self.base / "results.json"
        self.src.write_text("SELECT get_json_object(t.j,'$.used') FROM db.t t", encoding="utf-8")
        def raw(*args):
            subprocess.run([sys.executable, "-B", str(SCRIPTS/"cli/run.py"), *self.args, *args,
                            "--out", str(dest), "--quiet"], check=True)
            return {e["path"]:e["status"] for e in review.read_json(dest)["columns"]["j"]["entries"]}
        schema = {"db.t":{"columns":["id","j"],"complete":True,"json_paths":{"j":["$.dead"]}}}
        flags = ["--schema",str(self.base/"schema"),"--require-complete-inventory"]
        review.save(self.base / "schema", schema)
        self.assertEqual(raw(*flags), {"$.dead":"UNKNOWN"})
        schema["db.t"].update(version="v1", evidence="fixture")
        review.save(self.base / "schema", schema)
        self.assertEqual(raw(*flags), {"$.dead":"PRUNE"})
        self.assertEqual(raw("--all-keys"), {"$.dead":"PRUNE", "$.used":"KEEP"})


if __name__ == "__main__":
    unittest.main()
