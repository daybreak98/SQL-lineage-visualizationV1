"""Offline batch regressions. Run with python tests/test_batch_coverage.py."""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import batch_check as batch


class BatchCoverage(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.jobs = self.root / "jobs"
        self.jobs.mkdir()
        self.args = ["--sql-dir", str(self.jobs), "--dialect", "hive", "--table", "db.t"]

    def run_batch(self, name, *extra, expected=0):
        dest = self.root / name
        command = [sys.executable, "-B", str(ROOT / "scripts/batch_check.py"),
                   *self.args, "--out-dir", str(dest), *map(str, extra)]
        completed = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(completed.returncode, expected, completed.stderr)
        return dest

    def test_agent_and_engine_additions_reach_other_consumers(self):
        # The shared catalog intentionally knows neither the UDF's internal
        # key nor the rendered path. Each is first found by one task only.
        for name, sql in {
            "a": "SELECT feature(t.j) FROM db.t t",
            "b": "SELECT t.j FROM db.t t",
            "c": "SELECT get_json_object(t.j,'${key}') FROM db.t t",
        }.items():
            (self.jobs / (name + ".sql")).write_text(sql, encoding="utf-8")
        batch.save(self.root / "seed", {"j": ["$.seed"]})
        batch.save(self.root / "params", {"c.sql":{"source":"instance-v1", "values":{"${key}":"$.actual"}}})
        self.args.extend(["--candidates", str(self.root / "seed"), "--candidate-ref", "catalog-v1",
                          "--params-by-task", str(self.root / "params")])
        first = self.run_batch("first")
        request = batch.read_json(first / "task-0001/assessment-request.json")
        request["claims"] = [{
            "column":"j", "path":"$.b", "prediction":"PRUNE", "reason":"This implementation reads only a.",
            "evidence":[{"line":1, "snippet":"feature(t.j)", "basis":"all_consumers", "source":"feature/v1"}],
        }]
        follow = self.root / "follow"
        follow.mkdir()
        batch.save(follow / "a.sql.json", request)
        instance = batch.read_json(first / "summary.json")["tasks"][2]
        batch.save(self.root / "gold", [
            {"sql":"b.sql", "column":"j", "path":"$.b", "status":"KEEP"},
            {"sql":"c.sql", "column":"j", "path":"$.b", "status":"PRUNE",
             "instance_sha256":instance["instance_sha256"]},
        ])
        out = self.run_batch("combined", "--follow-ups-dir", follow, "--gold", self.root / "gold")
        self.assertEqual((first / "known_keys.json").read_bytes(), (out / "known_keys.json").read_bytes())
        self.assertEqual(batch.read_json(out / "effective_keys.json"), {"j":["$.actual", "$.b", "$.seed"]})
        self.assertEqual(batch.read_json(out / "task-0002-delta.json"), {"j":["$.actual", "$.b"]})
        self.assertEqual(batch.read_json(out / "task-0003-delta.json"), {"j":["$.b"]})
        self.assertEqual(batch.read_json(out / "task-0001/follow-up.json"), request)
        original = batch.read_json(out / "task-0002/agent-review.json")
        self.assertEqual([entry["path"] for entry in original["entries"]], ["$.seed"])
        summary = batch.read_json(out / "summary.json")
        self.assertEqual(summary["mode"], "MIXED")
        self.assertEqual(summary["failed_tasks"], 0)
        self.assertEqual(summary["missing_task_keys"], 0)
        self.assertEqual(summary["metrics"]["misses"], [])
        supplemental = summary["tasks"][2]["supplement"]
        self.assertEqual(supplemental["instance_sha256"], instance["instance_sha256"])
        self.assertNotEqual(supplemental["context_sha256"], instance["context_sha256"])
        records = {item["path"]:item for item in batch.read_json(out / "coverage.json")["keys"]}
        self.assertEqual(records["$.b"]["status"], "KEEP")
        self.assertEqual(records["$.b"]["tasks"], {"PRUNE":["a.sql","c.sql"], "KEEP":["b.sql"]})
        self.assertIn("b.sql", records["$.actual"]["tasks"]["KEEP"])
        # A context digest identifies the exact review, including its candidate set.
        task = summary["tasks"][2]
        for context, expected in ((task["context_sha256"], "VERSION_MISMATCH"),
                                  (supplemental["context_sha256"], "PRUNE")):
            gold = dict(sql="c.sql",column="j",path="$.b",status="PRUNE",context_sha256=context)
            result = batch.score([gold], {("c.sql","j","$.b"):"PRUNE"}, instances={"c.sql":task})
            self.assertEqual(result["classes"]["PRUNE"]["outcomes"], {expected:1})

    def test_wrong_task_or_broken_evidence_never_grants_prune(self):
        (self.jobs / "a.sql").write_text("SELECT get_json_object(t.j,'$.a') FROM db.t t", encoding="utf-8")
        batch.save(self.root / "seed", {"j":["$.b"]})
        self.args.extend(["--candidates", str(self.root / "seed"), "--candidate-ref", "test"])
        original = self.run_batch("original")
        self.assertEqual(batch.read_json(original/"summary.json")["coverage_counts"]["PRUNE"], 1)
        for problem in ("identity", "original", "engine", "keep", "input", "index", "health"):
            def broken(cmd, **kwargs):
                task = Path(cmd[cmd.index("--out-dir") + 1])
                shutil.copytree(original / "task-0001", task)
                data = batch.read_json(task / "agent-review.json")
                status = "KEEP" if problem == "keep" else "PRUNE"
                entry = next(e for e in data["entries"] if e["status"] == status)
                if problem == "identity":
                    data.update(table="db.other", source_ref="other.sql")
                elif problem == "original":
                    (task / "original.sql").write_text("SELECT t.j FROM db.t t", encoding="utf-8")
                elif problem in ("engine","input","keep"):
                    evidence = batch.read_json(task / entry["run"])
                    if problem == "input":
                        evidence["input_sha256"] = "0"*64
                    else:
                        evidence["columns"]["j"]["entries"][entry["index"]]["status"] = "UNKNOWN"
                    batch.save(task / entry["run"], evidence)
                elif problem == "index":
                    entry["index"] = 999999
                else:
                    data["review_health"] = []
                batch.save(task / "agent-review.json", data)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            out = self.root / ("fault-" + problem)
            command = ["batch_check.py", *self.args, "--out-dir", str(out)]
            with self.subTest(problem=problem), patch.object(sys,"argv",command), patch.object(batch.subprocess,"run",broken):
                self.assertEqual(batch.main(), 2)
                self.assertEqual(batch.read_json(out / "summary.json")["delivery_counts"], {"FAIL":1})
                self.assertEqual(batch.read_json(out / "coverage.json")["keys"][0]["status"], "UNKNOWN")

    def test_partial_success_missing_and_corrupt_reports_are_counted(self):
        # A zero process status must not conceal incomplete or missing results.
        for name in ("a", "b", "c"):
            (self.jobs / (name + ".sql")).write_text("SELECT t.id FROM db.t t", encoding="utf-8")
        batch.save(self.root / "seed", {"j":["$.b"]})
        out = self.root / "result"
        def incomplete(cmd, **kwargs):
            task = Path(cmd[cmd.index("--out-dir") + 1])
            if task.name == "task-0001":
                task.mkdir()
                batch.save(task / "agent-review.json", {
                    "engine_health":"PARTIAL", "review_health":"PARTIAL",
                    "entries":[{"column":"j","path":"$.b","status":"PRUNE"}],
                })
            if task.name == "task-0003":
                task.mkdir()
                (task / "agent-review.json").write_text("{", encoding="utf-8")
            return subprocess.CompletedProcess(cmd, 0, "", "")
        command = ["batch_check.py", *self.args, "--out-dir", str(out), "--candidates", str(self.root / "seed"),
                   "--candidate-ref", "test"]
        with patch.object(sys, "argv", command), patch.object(batch.subprocess, "run", incomplete):
            self.assertEqual(batch.main(), 2)
        summary = batch.read_json(out / "summary.json")
        self.assertEqual(summary["failed_tasks"], 3)
        self.assertEqual(summary["degraded_engine_tasks"], 3)
        self.assertEqual(summary["delivery_counts"], {"PARTIAL":1, "FAIL":2})
        self.assertEqual(summary["missing_task_keys"], 2)
        self.assertIn("JSONDecodeError", summary["tasks"][2]["error"])
        record = batch.read_json(out / "coverage.json")["keys"][0]
        self.assertEqual(record["status"], "UNKNOWN")
        self.assertEqual(record["tasks"]["MISSING"], ["b.sql","c.sql"])

    def test_supplement_never_rewrites_existing_decisions_or_accepts_drift(self):
        expected = {("j", "$.a"), ("j", "$.b")}
        old, new = ("t.sql","j","$.a"), ("t.sql","j","$.b")
        for replay_id in ("same", "changed"):
            first = {"sql":"t.sql", "review_health":"OK", "instance_sha256":"same", "counts":{"KEEP":1}}
            replay = {"review_health":"OK", "instance_sha256":replay_id}
            with patch.object(batch, "run_task", return_value=(replay,{old:"PRUNE",new:"KEEP"})):
                row, decisions = batch.complete_task(None, (first,{old:"KEEP"}), expected, None, None)
            self.assertEqual(decisions[old], "KEEP")
            self.assertEqual(new in decisions, replay_id == "same")
            self.assertEqual(row["delivery_health"], "OK" if replay_id == "same" else "PARTIAL")

    def test_partial_supplement_blocks_only_its_negative_evidence(self):
        expected = {("j","$.baseline"), ("j","$.new")}
        first = {"sql":"t.sql", "review_health":"OK", "instance_sha256":"same", "counts":{"PRUNE":1}}
        replay = {"review_health":"PARTIAL", "instance_sha256":"same"}
        with patch.object(batch, "run_task", return_value=(replay,{("t.sql","j","$.new"):"PRUNE"})):
            row, result = batch.complete_task(
                None, (first,{("t.sql","j","$.baseline"):"PRUNE"}), expected, None, None)
        reduced = batch.coverage(expected, [row], result)
        self.assertEqual(row["delivery_health"], "PARTIAL")
        self.assertEqual(row["unverified_prunes"], {"j":["$.new"]})
        self.assertEqual({item["path"]:item["status"] for item in reduced},
                         {"$.baseline":"PRUNE", "$.new":"UNKNOWN"})
        gold = [dict(sql="t.sql",column=c,path=p,status="PRUNE") for c,p in expected]
        metrics = batch.score(gold,result,instances={"t.sql":row})["classes"]["PRUNE"]
        self.assertEqual(metrics["outcomes"], {"PRUNE":1,"UNVERIFIED_PRUNE":1})
        self.assertEqual(metrics["recall"], 0.5)

    def test_failed_run_cannot_score_correct_decisions(self):
        task = {"review_health":"FAIL"}
        gold = [dict(sql="a.sql",column="j",path="$.b",status="PRUNE")]
        metrics = batch.score(gold,{("a.sql","j","$.b"):"PRUNE"},instances={"a.sql":task})
        self.assertEqual(metrics["classes"]["PRUNE"]["outcomes"], {"FAILED":1})
        self.assertEqual(metrics["classes"]["PRUNE"]["recall"], 0.0)

    def test_parameterized_gold_is_instance_specific(self):
        gold = {"sql":"a.sql", "column":"j", "path":"$.x", "sha256":"same-template", "status":"KEEP"}
        current = {"sql_sha256":"render-v2", "params_ref":"run-v2", "instance_sha256":"instance-v2"}
        def outcomes(**extra):
            result = batch.score([{**gold, **extra}], {("a.sql","j","$.x"):"KEEP"},
                                 {"a.sql":"same-template"}, {"a.sql":current})
            return result["classes"]["KEEP"]["outcomes"]
        self.assertEqual(outcomes(), {"INSTANCE_UNVERIFIED":1})
        self.assertEqual(outcomes(instance_sha256="instance-v1"), {"VERSION_MISMATCH":1})
        self.assertEqual(outcomes(sql_sha256="render-v2", params_ref="run-v1"), {"VERSION_MISMATCH":1})
        self.assertEqual(outcomes(sql_sha256="render-v2", params_ref="run-v2"), {"KEEP":1})
        self.assertEqual(outcomes(instance_sha256="instance-v2"), {"KEEP":1})


if __name__ == "__main__":
    unittest.main()
