"""End-to-end regression for declared column order and occurrence-local names."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase, main


REVIEW = Path(__file__).resolve().parents[1] / "scripts" / "review.py"
BASE = "WITH s AS (SELECT e.id, e.payload FROM db.events e) "


class RenamedInputs(TestCase):
    def review(self, sql, expected, order_version=None, expected_spare="PRUNE"):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            task = root / "task.sql"
            task.write_text(sql, encoding="utf-8")
            spec = {"version": "v1", "evidence": "fixture", "columns": ["payload", "id"], "complete": True}
            if order_version:
                spec["select_star_order"] = {
                    "profile": "SPARK_VISIBLE_INPUT_ORDER", "column_count": 2, "version": order_version,
                    "members": [{"name": "id", "source_ordinal": 1}, {"name": "payload", "source_ordinal": 2}],
                }
            schema = root / "schema.json"
            schema.write_text(json.dumps({"db.events": spec}), encoding="utf-8")
            dest = root / "results"
            subprocess.run([sys.executable, str(REVIEW), "--sql", str(task), "--dialect", "spark",
                            "--table", "db.events", "--column", "payload", "--path", "$.pin",
                            "--path", "$.spare", "--schema", str(schema), "--schema-ref", "fixture",
                            "--engine-only", "--out-dir", str(dest)], check=True, stdout=subprocess.PIPE)
            result = json.loads((dest / "agent-review.json").read_text(encoding="utf-8"))
            statuses = {row["path"]: row["status"] for row in result["entries"]}
            self.assertEqual(statuses, {"$.pin": expected, "$.spare": expected_spare})
            return result

    def test_cte_star_renames(self):
        self.review(BASE + ", q(payload,id) AS (SELECT * FROM s) "
                    "SELECT get_json_object(q.id, '$.pin') FROM q", "KEEP")

    def test_reference_renames_are_independent(self):
        self.review(BASE + "SELECT get_json_object(t.j, '$.pin'), get_json_object(u.j, '$.spare') "
                    "FROM s AS t(i,j) JOIN s AS u(j,i) ON t.i = u.j", "KEEP")

    def test_physical_order_evidence(self):
        sql = "SELECT get_json_object(e.id, '$.pin') FROM db.events AS e(payload,id)"
        self.review(sql, "KEEP", "v1")
        self.review(sql, "UNKNOWN", "v2")
        self.review(sql, "UNKNOWN")

    def test_input_order_for_renamed_physical_star(self):
        sql = "WITH s(i,j) AS (SELECT * FROM db.events) SELECT get_json_object(s.j, '$.pin') FROM s"
        self.review(sql, "KEEP", "v1")
        self.review(sql, "UNKNOWN")

    def test_star_arguments(self):
        for expr in ("struct(e.*)", "to_json(struct(*))", "to_json(struct(e.*))"):
            self.review(f"SELECT {expr} FROM db.events e", "KEEP", expected_spare="KEEP")
        self.review("SELECT COUNT(*) FROM db.events e", "PRUNE")
        result = self.review("SELECT custom(e.*) FROM db.events e", "UNKNOWN", expected_spare="UNKNOWN")
        self.assertTrue(all("OPAQUE_STAR_ARGUMENT" in e["gaps"] for e in result["entries"]))


if __name__ == "__main__":
    main()
