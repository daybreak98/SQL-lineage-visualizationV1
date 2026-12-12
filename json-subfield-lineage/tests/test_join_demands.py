"""Exercise the actual sandbox CLI, including hidden and nested JOIN inputs."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


PACKAGE = Path(__file__).resolve().parents[1]


class JoinDemands(unittest.TestCase):
    def test_automatic_discovery_also_finds_hidden_and_nested_predicates(self):
        cases = [
            ("""SELECT e.id FROM (db.events e JOIN db.dim d
                  ON get_json_object(e.payload,'$.live')=d.id)""", "$.live"),
            ("""SELECT d.id FROM db.dim d LEFT SEMI JOIN db.events r
                  ON get_json_object(r.payload,'$.items[*].id')=d.id
                  LEFT ANTI JOIN db.other r ON get_json_object(r.payload,'$.dead')=d.id""", "$.items"),
        ]
        with TemporaryDirectory() as tmp:
            for sql, path in cases:
                with self.subTest(sql=sql):
                    result = Path(tmp) / "result.json"
                    subprocess.run(
                        [sys.executable, "-B", str(PACKAGE / "scripts/cli/run.py"),
                         "--stdin", "--dialect", "spark", "--table", "db.events",
                         "--all-keys", "--quiet", "--out", str(result)],
                        input=sql, text=True, check=True)
                    data = json.loads(result.read_text(encoding="utf-8"))
                    self.assertEqual(data["engine_health"], "OK")
                    rows = data["columns"]["payload"]["entries"]
                    self.assertEqual([(r["path"], r["status"]) for r in rows], [(path, "KEEP")])

    def test_review_semi_rhs_anchors_are_instance_specific(self):
        sql = """SELECT d.id FROM db.dim d LEFT ANTI JOIN db.events r
                 ON get_json_object(r.payload,'$.live')=d.id
                 LEFT SEMI JOIN db.other r ON get_json_object(r.payload,'$.dead')=d.id"""
        with TemporaryDirectory() as tmp:
            source, result = Path(tmp) / "input.sql", Path(tmp) / "out"
            source.write_text(sql, encoding="utf-8")
            subprocess.run([sys.executable, "-B", str(PACKAGE / "scripts/review.py"),
                            "--sql", str(source), "--dialect", "spark", "--table", "db.events",
                            "--engine-only", "--out-dir", str(result)], check=True, capture_output=True)
            data = json.loads((result / "agent-review.json").read_text(encoding="utf-8"))
            self.assertEqual([(r["path"], r["status"]) for r in data["entries"]], [("$.live", "KEEP")])
            scan = json.loads((result / "scan.json").read_text(encoding="utf-8"))
            self.assertEqual([(r["source"], r["path"]) for r in scan["occurrences"]],
                             [("db.events", "$.live"), ("db.other", "$.dead")])

    def test_join_controls(self):
        cases = [
            ("SEMI filter", """SELECT e.id FROM db.events e LEFT SEMI JOIN (
                  SELECT b.id, get_json_object(b.payload,'$.dead') AS unused
                  FROM db.events b WHERE get_json_object(b.payload,'$.live')='Y'
                ) r ON e.id=r.id"""),
            ("ANTI predicate", """SELECT * FROM db.dim d LEFT ANTI JOIN db.events b
                ON get_json_object(b.payload,'$.live')=d.id"""),
            ("nested join", """SELECT b.id FROM (
                db.events b JOIN db.dim d ON get_json_object(b.payload,'$.live')=d.id)"""),
            ("repeated alias", """SELECT d.id FROM db.dim d
                LEFT SEMI JOIN (SELECT payload FROM db.events) r
                  ON get_json_object(r.payload,'$.live')=d.id
                LEFT ANTI JOIN (SELECT payload FROM db.other) r
                  ON get_json_object(r.payload,'$.dead')=d.id"""),
            ("CTE using", """WITH s AS (SELECT get_json_object(b.payload,'$.live') AS k
                FROM db.events b) SELECT d.id FROM db.dim d LEFT SEMI JOIN s r USING(k)"""),
        ]
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.sql"
            result = Path(tmp) / "result.json"
            for label, sql in cases:
                with self.subTest(name=label):
                    source.write_text(sql, encoding="utf-8")
                    subprocess.run(
                        [sys.executable, "-B", str(PACKAGE / "scripts/cli/run.py"),
                         "--sql", str(source), "--dialect", "spark", "--table", "db.events",
                         "--column", "payload", "--path", "$.live", "--path", "$.dead",
                         "--quiet", "--out", str(result)], check=True)
                    rows = json.loads(result.read_text(encoding="utf-8"))["columns"]["payload"]["entries"]
                    self.assertEqual({r["path"]: r["status"] for r in rows},
                                     {"$.live": "KEEP", "$.dead": "PRUNE"})


if __name__ == "__main__":
    unittest.main()
