"""Regression for per-consumer PRUNE evidence through the public review entry."""
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch


REVIEW = Path(__file__).resolve().parents[1] / "scripts" / "review.py"


def exclusion(snippet, line=1, **extra):
    return dict(line=line, snippet=snippet, basis="all_consumers", source=snippet + "@v1", **extra)


def claim(key, *evidence, decision="PRUNE"):
    return dict(column="j", path=key, prediction=decision, reason="fixture/v1 reviewed", evidence=evidence)


class TestConsumerProof(unittest.TestCase):
    def review(self, sql, claims, checks=(), *, blocked=False, schema=None):
        with TemporaryDirectory() as td:
            root = Path(td)
            task = root / "task.sql"
            task.write_text(sql, encoding="utf-8")
            args = [sys.executable, "-B", str(REVIEW), "--sql", task, "--table", "db.t",
                    "--column", "j", "--source-ref", "fixture/v1", "--dialect", "spark"]
            if schema:
                catalog = root / "schema.json"
                catalog.write_text(json.dumps(schema), encoding="utf-8")
                args.extend(["--schema", catalog, "--schema-ref", "fixture/v1"])
            prep, out = root / "prepare", root / "review"
            first = subprocess.run(args + ["--prepare-only", "--out-dir", prep], capture_output=True)
            self.assertEqual(first.returncode, 3 if blocked else 0, first.stderr)
            request = json.loads((prep / "assessment-request.json").read_text(encoding="utf-8"))
            request["claims"] = claims
            frozen = root / "agent.json"
            frozen.write_text(json.dumps(request), encoding="utf-8")
            if checks:
                base = dict(bucket="已取得", context_sha256=request["context_sha256"], column="j",
                            basis="all_consumers", line=1, decision="PRUNE", finding="fixture/v1",
                            source="fixture/v1-contract")
                items = [{**base, **check} for check in checks]
                log = root / "checks.json"
                log.write_text(json.dumps(items), encoding="utf-8")
                args.extend(["--checks", log])
            review = subprocess.run(args + ["--assessment", frozen, "--out-dir", out], capture_output=True)
            self.assertEqual(review.returncode, 0, review.stderr)
            report = json.loads((out / "agent-review.json").read_text(encoding="utf-8"))
            rows = {r["path"]: r for r in report["comparison"]}
            for entry in report["entries"]:
                self.assertEqual(entry["status"], rows[entry["path"]]["final_status"])
            return rows

    def test_multiple_consumers_and_checks_on_one_line(self):
        sql = "SELECT f(t.j), g(t.j) FROM db.t t"
        f, g = exclusion("f(t.j)"), exclusion("g(t.j)")
        refs = [dict(line=1, snippet=loc["snippet"]) for loc in (f, g)]
        rows = self.review(sql, [
            claim("$.missing", f), claim("$.both", f, g),
            claim("$.wide", exclusion(sql)), claim("$.repeat", f, f),
            claim("$.onlytext", f, refs[1]), claim("$.line", *refs),
            claim("$.aligned", *refs),
            claim("$.keep", dict(g, basis="output_or_control"), decision="KEEP"),
        ], [dict(path="$.line"), *(dict(path="$.aligned", start=sql.index(item["snippet"])) for item in refs)])
        for key in ("$.missing", "$.repeat", "$.wide", "$.onlytext", "$.line"):
            self.assertEqual(rows[key]["final_status"], "UNKNOWN", rows[key])
            self.assertTrue(rows[key]["consumer_gaps"])
        self.assertEqual(rows["$.missing"]["consumer_gaps"][0]["function"], "g")
        for key in ("$.both", "$.aligned"):
            self.assertEqual(rows[key]["final_status"], "PRUNE", rows[key])
        self.assertEqual(rows["$.keep"]["final_status"], "KEEP")

    def test_binding_only_probe_must_cover_each_consumer(self):
        sql = "SELECT f(t.j), g(t.j) FROM db.t t"
        f, g = [exclusion(snippet, verifier="sqlglot", probe_sql=sql) for snippet in ("f(t.j)", "g(t.j)")]
        rows = self.review(sql, [
            claim("$.partial", f), claim("$.both", f, g),
            claim("$.broad", exclusion(sql, verifier="sqlglot", probe_sql=True)),
        ])
        for key in ("$.partial", "$.broad"):
            self.assertEqual(rows[key]["final_status"], "UNKNOWN", rows[key])
            self.assertTrue(rows[key]["consumer_gaps"])
        self.assertEqual(rows["$.both"]["final_status"], "PRUNE", rows["$.both"])
        self.assertEqual(rows["$.both"]["verification"], "LOCAL_BINDING")

    def test_failed_wrapper_keeps_local_token_identity(self):
        sql = "SELECT f(t.j), g(t.j) FROM db.t t"
        marker = dict(line=1, snippet="@export@", context_only=True, source="format/v1")
        f, g = [exclusion(snippet, line=2, verifier="sqlglot", probe_sql=sql)
                for snippet in ("f(t.j)", "g(t.j)")]
        rows = self.review("@export@\n"+sql, [
            claim("$.partial", f, marker), claim("$.both", f, g, marker),
        ], blocked=True)
        self.assertEqual(rows["$.partial"]["final_status"], "UNKNOWN", rows["$.partial"])
        self.assertEqual(rows["$.both"]["final_status"], "PRUNE", rows["$.both"])

    def test_whole_column_and_unsupported_selector(self):
        sql = "SELECT t.j, f(t.j) FROM db.t t"
        f = exclusion("f(t.j)")
        key = "$.items[-1].id"
        rows = self.review(sql, [claim(key, f), claim("$.x", f)])
        self.assertEqual(rows[key]["final_status"], "UNKNOWN")
        self.assertIn("whole_output", {gap["kind"] for gap in rows[key]["consumer_gaps"]})
        self.assertEqual(rows["$.x"]["final_status"], "KEEP")

    def test_repeated_argument_offsets(self):
        sql = "SELECT f(t.j,t.j) FROM db.t t"
        f = exclusion("f(t.j,t.j)")
        first, second = (dict(f, consumer_start=offset) for offset in (sql.index("t.j"), sql.rindex("t.j")))
        rows = self.review(sql, [claim("$.partial", first), claim("$.both", first, second)])
        self.assertEqual(rows["$.partial"]["final_status"], "UNKNOWN", rows["$.partial"])
        self.assertEqual(rows["$.both"]["final_status"], "PRUNE", rows["$.both"])

    def test_repeated_calls_and_unrelated_source_columns(self):
        sql = "SELECT f(t.j), f(t.j), other_fn(t.k) FROM db.t t"
        f = exclusion("f(t.j)")
        first, second = (dict(f, start=offset) for offset in (sql.index("f(t.j)"), sql.rindex("f(t.j)")))
        rows = self.review(sql, [claim("$.ambiguous", f), claim("$.partial", first),
                                 claim("$.both", first, second)])
        self.assertEqual(rows["$.ambiguous"]["final_status"], "UNKNOWN")
        self.assertEqual(rows["$.partial"]["final_status"], "UNKNOWN")
        self.assertEqual(rows["$.both"]["final_status"], "PRUNE", rows["$.both"])

    def test_conflict_outside_the_claim_anchor(self):
        sql = "SELECT f(t.j), g(t.j)\nFROM db.t t"
        rows = self.review(sql, [claim("$.conflict", exclusion("f(t.j)"), exclusion("g(t.j)"))],
                           [dict(path="$.conflict", decision="KEEP", basis="output_or_control", line=2)])
        self.assertEqual(rows["$.conflict"]["final_status"], "UNKNOWN")
        self.assertIn("conflicting_keep", {g["kind"] for g in rows["$.conflict"]["consumer_gaps"]})

    def test_unresolved_binding_and_case_variants(self):
        f = exclusion("f(t.j)")
        for sql in ("SELECT f(t.j), g(t.J) FROM db.t t",
                    "SELECT f(t.j), g(e.x) FROM db.t t JOIN db.t e(k,x) ON e.k=t.id"):
            with self.subTest(sql=sql):
                rows = self.review(sql, [claim("$.snippet", f),
                                         claim("$.probe", dict(f, verifier="sqlglot", probe_sql=sql))])
                for key in ("$.snippet", "$.probe"):
                    self.assertEqual(rows[key]["final_status"], "UNKNOWN", rows[key])
        schema = {"db.t": {"columns": ["id","j"], "complete": True, "version": "v1", "evidence": "fixture",
                           "select_star_order": {"profile": "SPARK_VISIBLE_INPUT_ORDER", "version": "v1",
                           "column_count": 2, "members": [{"name":"id","source_ordinal":1},
                                                           {"name":"j","source_ordinal":2}]}}}
        sql = "SELECT f(t.j), g(e.x) FROM db.t t JOIN db.t e(k,x) ON e.k=t.id"
        rows = self.review(sql, [claim("$.partial", f), claim("$.both", f, exclusion("g(e.x)"))], schema=schema)
        self.assertEqual(rows["$.partial"]["final_status"], "UNKNOWN", rows["$.partial"])
        self.assertEqual(rows["$.both"]["final_status"], "PRUNE", rows["$.both"])

    def test_probe_cannot_comment_out_a_consumer(self):
        sql = "SELECT f(t.j), g(t.j)\nFROM db.t t"
        probe = sql.replace("f(t.j)", "get_json_object(t.j,'$.a') -- f uses a")
        rows = self.review(sql, [claim("$.b", exclusion("f(t.j)", probe_sql=probe))])
        self.assertEqual(rows["$.b"]["final_status"], "UNKNOWN", rows["$.b"])

    def test_export_labels_cannot_hide_order_by(self):
        body = "SELECT get_json_object(t.j,'$.a') FROM db.t t"
        clause = "ORDER BY j LIMIT 2"
        sql = "@export@\n"+body+"\n"+clause
        marker = dict(line=1, snippet="@export@", context_only=True, source="format/v1")
        tokens = [dict(marker, line=3, snippet=token) for token in clause.split()]
        rows = self.review(sql, [
            claim("$.partial", exclusion(body, 2, probe_sql=True), marker, *tokens),
            claim("$.full", exclusion(body+"\n"+clause, 2, probe_sql=True), marker),
        ], blocked=True)
        self.assertEqual(rows["$.partial"]["final_status"], "UNKNOWN", rows["$.partial"])
        self.assertEqual(rows["$.full"]["final_status"], "KEEP", rows["$.full"])
        inline = self.review("@export@ "+body, [claim("$.inline", exclusion(body, probe_sql=True), marker)],
                             blocked=True)
        self.assertEqual(inline["$.inline"]["final_status"], "PRUNE", inline["$.inline"])

    def test_inner_text_probe_preserves_outer_consumption(self):
        body = "SELECT get_json_object(t.j,'$.a') AS a FROM db.t t"
        sql = "@export@\nWITH dead AS ("+body+") SELECT t.id FROM db.t t"
        marker = dict(line=1, snippet="@export@", context_only=True, source="format/v1")
        item = dict(exclusion("get_json_object(t.j,'$.a')", 2, probe_sql=body), basis="output_or_control")
        rows = self.review(sql, [claim("$.a", item, marker, decision="KEEP")], blocked=True)
        self.assertEqual(rows["$.a"]["final_status"], "PRUNE", rows["$.a"])

    def test_detached_positive_probe_and_limited_replay(self):
        sql = "SELECT f(t.j,t.j) FROM db.t t WHERE t.id > 0"
        body = "SELECT get_json_object(t.j,'$.a') FROM db.t t"
        call = exclusion("f(t.j,t.j)", probe_sql=body+" WHERE t.id > 0")
        first, second = (dict(call, consumer_start=offset) for offset in (sql.index("t.j"), sql.rindex("t.j")))
        rows = self.review(sql, [
            claim("$.a", dict(call, probe_sql=body, basis="output_or_control"), decision="KEEP"),
            claim("$.partial", first), claim("$.both", first, second), claim("$.full", call),
        ])
        self.assertEqual(rows["$.a"]["final_status"], "UNKNOWN", rows["$.a"])
        self.assertEqual(rows["$.partial"]["final_status"], "UNKNOWN", rows["$.partial"])
        self.assertEqual(rows["$.both"]["final_status"], "PRUNE", rows["$.both"])
        self.assertEqual(rows["$.full"]["final_status"], "PRUNE", rows["$.full"])

    def test_opaque_star_consumer(self):
        sql = "SELECT f(t.j), h(t.*) FROM db.t t"
        f = exclusion("f(t.j)")
        rows = self.review(sql, [claim("$.partial", f),
                                 claim("$.probe", dict(f, verifier="sqlglot", probe_sql=sql))])
        self.assertEqual(rows["$.partial"]["final_status"], "UNKNOWN", rows["$.partial"])
        self.assertEqual(rows["$.probe"]["final_status"], "UNKNOWN", rows["$.probe"])

    def test_failed_binding_probe_keeps_unknown(self):
        sys.path.insert(0, str(REVIEW.parent))
        import review
        sql = "SELECT f(t.j) FROM db.t t"
        item = exclusion("f(t.j)", verifier="sqlglot", probe_sql=sql, verified_start=sql.index("f(t.j)"))
        with TemporaryDirectory() as td:
            positive = claim("$.a", dict(item, basis="output_or_control"), decision="KEEP")
            probes = review.verify_probes({"claims": [claim("$.b", item), positive]}, sql, "db.t", "spark", {}, [],
                                           lambda *args: {}, review.save, Path(td))
        self.assertEqual(probes["j", "$.b"]["status"], "UNKNOWN")
        self.assertEqual(probes["j", "$.a"]["status"], "UNKNOWN")

    def test_failed_explicit_replay_cannot_use_local_binding_to_prune(self):
        sys.path.insert(0, str(REVIEW.parent))
        import review
        sql = "SELECT f(t.j) FROM db.t t"
        with TemporaryDirectory() as td:
            base = Path(td)
            src = base / "task.sql"
            src.write_text(sql, encoding="utf-8")
            def run(name, *extra):
                out = base / name
                out.mkdir()
                args = ["review.py", "--sql", str(src), "--table", "db.t", "--dialect", "spark",
                        "--column", "j", "--out-dir", str(out), *extra]
                with patch.object(sys, "argv", args):
                    return review.build(review.options(), out)[0]

            self.assertEqual(run("prep", "--prepare-only"), 0)
            request = review.read_json(base / "prep/assessment-request.json")
            request["claims"] = [claim("$.b", exclusion("f(t.j)", verifier="sqlglot", probe_sql=sql))]
            review.save(base / "agent.json", request)
            execute = subprocess.run
            def inject(cmd, **kwargs):
                if "explicit-001.json" in cmd:
                    return subprocess.CompletedProcess(cmd, 9, "", "worker failed")
                return execute(cmd, **kwargs)

            with patch.object(subprocess, "run", inject):
                self.assertNotEqual(run("check", "--assessment", str(base / "agent.json")), 0)
            row, = review.read_json(base / "check/comparison.json")
            self.assertEqual(row["final_status"], "UNKNOWN", row)
            self.assertIn("engine_record_missing", {gap["kind"] for gap in row["consumer_gaps"]})


if __name__ == "__main__":
    unittest.main()
