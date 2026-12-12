"""Run with Python alone. Exercise discovery, reverse decisions and candidate replay."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
CLI = SCRIPTS / "cli"
sys.path[:0] = [str(SCRIPTS), str(CLI), str(CLI / "vendor"), str(CLI / "engine")]

from app.services import subfield_pruning as pruning
from scan_sql import scan


def assessment(expression, dialect="hive", *, paths=None, uses=(), inventories=None):
    sql = "SELECT " + expression + " FROM db.t t"
    target = {"source": "db.t", "column": "j", "paths": paths}
    return pruning.assess_pruning(sql, dialect, [target], {}, inventories or {}, uses)


def states(result):
    return {e["path"]: e["status"] for e in result["entries"]}


class TestCandidates(unittest.TestCase):
    def test_both_dialects_and_witnesses(self):
        expression = "get_json_object(t.j,'$.boxes[2].items[*].id')"
        selector = "$.boxes[2].items[*].id"
        key = "$.boxes[2].items"
        for dialect in ("spark", "hive"):
            sql = "SELECT " + expression + " FROM db.t t"
            row, = scan(sql, dialect, "db.t")["occurrences"]
            self.assertEqual((row["source"], row["path"], row["selector_path"], row["input_path"]),
                             ("db.t", key, selector, selector))
            for expr, status in [(expression, "KEEP"), ("f(" + expression + ")", "UNKNOWN"),
                                 ("get_json_object(" + expression + ",'$.inner')", "UNKNOWN")]:
                result = assessment(expr, dialect)
                self.assertEqual(states(result), {key: status})
                self.assertEqual(result["entries"][0]["evidence"][0]["path"], selector)
            self.assertEqual(states(assessment(expression.replace(key, "$"), dialect)), {})
            self.assertEqual(states(assessment(expression, dialect, paths=[selector])), {selector: "UNKNOWN"})
            self.assertEqual(states(assessment(expression, dialect, paths=[])), {})
            catalog = {"db.t": {"j": ["$.other"]}}
            self.assertEqual(set(states(assessment(expression, dialect, inventories=catalog))), {"$.other"})

    def test_reparse_keeps_operations_without_crossing_wildcard_output(self):
        nested = "get_json_object(get_json_object(t.j,'$.a'),'$.items[*].id')"
        result = assessment(nested)
        self.assertEqual(states(result), {"$.a": "KEEP", "$.a::json.items": "KEEP"})
        rows = scan("SELECT " + nested + " FROM db.t t", "hive", "db.t")["occurrences"]
        self.assertEqual(rows[0]["selector_path"], "$.a::json.items[*].id")
        self.assertEqual(rows[0]["path"], "$.a::json.items")
        ambiguous = "get_json_object(get_json_object(t.j,'$.items[*].id'),'$.child')"
        rows = scan("SELECT " + ambiguous + " FROM db.t t", "hive", "db.t")["occurrences"]
        self.assertEqual([r["path"] for r in rows if r["source"]], ["$.items"])
        literal = "SELECT json_tuple(t.j,'a[*].b') FROM db.t t"
        row, = scan(literal,"hive","db.t")["occurrences"]
        self.assertEqual(row["path"], '$["a[*].b"]')
        self.assertNotIn("selector_path", row)

    def test_split_and_unknown_function_preserve_selector_evidence(self):
        expr = "get_json_object(split(get_json_object(t.j,'$.p'),'[|]')[1],'$.items[*].id')"
        candidate = '$.p::split("[|]")[1]::json.items'
        for dialect in ("hive", "spark"):
            for query, verdict in [(expr, "KEEP"), ("f(" + expr + ")", "UNKNOWN")]:
                result = assessment(query, dialect)
                self.assertEqual(states(result), {"$.p": verdict, candidate: verdict})
                row = scan("SELECT " + query + " FROM db.t t", dialect, "db.t")["occurrences"][0]
                self.assertEqual(row["selector_path"], candidate + "[*].id")
                self.assertEqual(row["path"], candidate)

    def test_bound_supplements_are_scoped_and_deduplicated(self):
        expression = ("wrapper(lower(get_json_object(t.j,'$.x'))), "
                      "f(get_json_object(t.extra,'$.other')), f(get_json_object(t.j,t.path)), "
                      "get_json_object(t.j,'$.strong'), f(get_json_object(t.j,'$.strong'))")
        row = {"source": "db.t", "column": "j", "path": "$.extra[*].id"}
        uses = [row, dict(row, path="$.wrong[*]", binding_status="UNRESOLVED"),
                dict(row, column="k", path="$.wrongcolumn[*]"), dict(row, source="db.u", path="$.wrongtable[*]")]
        result = assessment(expression, uses=uses)
        self.assertEqual(states(result), {"$.strong": "KEEP", "$.x": "UNKNOWN", "$.extra": "UNKNOWN"})
        self.assertEqual(len(result["entries"]), 3)
        with patch.object(pruning, "_MAX_AUTO_PRUNING_PATHS", 1):
            result = assessment(expression, uses=uses)
        self.assertEqual(states(result), {"$.strong": "KEEP"})
        self.assertTrue(result["targets"][0]["candidate_coverage"]["omitted_reparse_carriers"])

    def test_index_agrees_with_full_scan_for_splits_and_implicit_arrays(self):
        expr = ("get_json_object(split(get_json_object(t.j,'$.p'),'[|]')[1],'$.x'), "
                "get_json_object(t.j,'$.items[*].id'), get_json_object(t.j,'$.q.a'), "
                "f(get_json_object(t.j,'$.opaque'))")
        paths = ["$.p", '$.p::split(\"[|]\")[1]::json.x', "$.p.x", "$.q[2].a", "$.opaque",
                 "$.items", "$.items[3].id", "$.other", "$[2]"]
        for extra in ("", ", t.j", ", get_json_object(t.j,'$[3]')"):
            result = assessment(expr + extra, paths=paths)
            with patch.object(pruning, "_index_by_root_key", return_value=None):
                self.assertEqual(result, assessment(expr + extra, paths=paths))

    def test_cli_table_discovery_and_batch_inventory(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tasks = root / "tasks"
            tasks.mkdir()
            query = tasks / "test.sql"
            query.write_text("SELECT get_json_object(t.j,'$.items[*].id'), "
                             "get_json_object(nvl(t.k,''),'$.nested[*]') FROM db.t t", encoding="utf-8")
            result = root / "result.json"
            subprocess.run([sys.executable, "-B", str(CLI / "run.py"), "--sql", str(query),
                            "--table", "db.t", "--all-keys", "--out", str(result), "--quiet"], check=True)
            columns = json.loads(result.read_text(encoding="utf-8"))["columns"]
            self.assertEqual(states(columns["j"]), {"$.items": "KEEP"})
            self.assertIn("$.nested", states(columns["k"]))
            batch = root / "batch"
            subprocess.run([sys.executable, "-B", str(SCRIPTS / "batch_check.py"), "--sql-dir", str(tasks),
                            "--dialect", "hive", "--table", "db.t", "--inventory-only",
                            "--out-dir", str(batch)], check=True)
            self.assertEqual(json.loads((batch / "known_keys.json").read_text(encoding="utf-8")),
                             {"j": ["$.items"], "k": ["$.nested"]})


if __name__ == "__main__":
    unittest.main()
