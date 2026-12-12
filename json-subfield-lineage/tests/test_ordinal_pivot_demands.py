"""Exercise ordinal and pivot controls via the standalone sandbox CLI."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


CLI = Path(__file__).resolve().parents[1] / "scripts" / "cli" / "run.py"


class OrdinalPivotDemands(unittest.TestCase):
    def decisions(self, sql):
        with TemporaryDirectory() as tmp:
            result = Path(tmp) / "result.json"
            subprocess.run(
                [sys.executable, "-B", str(CLI), "--stdin", "--dialect", "spark",
                 "--table", "db.events", "--column", "payload", "--path", "$.live",
                 "--path", "$.dead", "--quiet", "--out", str(result)],
                input=sql, text=True, check=True)
            data = json.loads(result.read_text(encoding="utf-8"))
            self.assertEqual(data["engine_health"], "OK")
            return {r["path"]: r["status"] for r in data["columns"]["payload"]["entries"]}

    def test_ordinals(self):
        for clause, expected in [
            ("ORDER BY ((2)) DESC LIMIT 1", "KEEP"),
            ("ORDER BY (2+1) LIMIT 1", "PRUNE"),
            ("GROUP BY (1), (2)", "KEEP"),
            ("GROUP BY GROUPING SETS ((1), (1, 2))", "KEEP"),
        ]:
            with self.subTest(clause=clause):
                sql = f"""WITH src AS (
                    SELECT id, get_json_object(payload,'$.live') AS k FROM db.events
                ), limited AS (SELECT id, k FROM src {clause}) SELECT id FROM limited"""
                self.assertEqual(self.decisions(sql), {"$.live": expected, "$.dead": "PRUNE"})

    def test_pivot_controls(self):
        for sql in [
            """SELECT a FROM (SELECT id, get_json_object(payload,'$.live') AS k FROM db.events)
               PIVOT (COUNT(*) FOR k IN ('a','b'))""",
            """SELECT a FROM db.dim d JOIN
               (SELECT eid, get_json_object(payload,'$.live') AS k FROM db.events) e ON d.id=e.eid
               PIVOT (MAX(k) FOR id IN ('a','b'))""",
            """SELECT id FROM (SELECT id, get_json_object(payload,'$.live') AS k FROM db.events)
               UNPIVOT (v FOR g IN (k))""",
        ]:
            with self.subTest(sql=sql):
                self.assertEqual(self.decisions(sql), {"$.live": "UNKNOWN", "$.dead": "PRUNE"})


if __name__ == "__main__":
    unittest.main()
