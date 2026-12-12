"""Verify sandbox scan bindings and whole-column facts against pinned engine data."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import review  # Bootstrap the same bundled dependencies as the sandbox.
from scan_sql import scan, analyze_subfields
from column_facts import column_facts


class ScanBindings(unittest.TestCase):
    def audit(self, query, dialect="spark"):
        result = scan(query, dialect, "db.t", review_columns=("id", "payload"))
        self.assertFalse(result["errors"])
        return result

    def test_qualified_star_tracks_only_its_relation(self):
        for dialect in ("hive", "spark"):
            for alias, expected in (("t", "db.t"), ("u", "db.u")):
                with self.subTest(dialect=dialect, alias=alias):
                    sql = (f"WITH a AS (SELECT {alias}.*, u.id AS other FROM db.t t "
                           "JOIN db.u u ON t.id=u.id) SELECT get_json_object(a.payload,'$.k') FROM a")
                    row, = self.audit(sql, dialect)["occurrences"]
                    self.assertEqual((row["source"], row["column"], row["path"]), (expected, "payload", "$.k"))

    def test_no_star_binding_for_ambiguous_or_modified_outputs(self):
        for output in ("t.*, u.*", "t.*, u.payload", "t.* EXCEPT (payload)",
                       "t.*, json_tuple(u.payload,'k') AS (payload)", "missing.*"):
            with self.subTest(output=output):
                sql = (f"WITH a AS (SELECT {output} FROM db.t t JOIN db.u u ON t.id=u.id) "
                       "SELECT get_json_object(a.payload,'$.outer') FROM a")
                self.assertIsNone(self.audit(sql)["occurrences"][-1]["source"])

    def test_output_alias_precedence_in_sorting_clauses(self):
        for clause in ("ORDER", "SORT", "DISTRIBUTE", "CLUSTER"):
            with self.subTest(clause=clause):
                sql = (f"SELECT t.payload AS id FROM db.t t {clause} BY get_json_object(id,'$.k')")
                result = self.audit(sql)
                row, = result["occurrences"]
                self.assertEqual((row["column"], row["role"]), ("payload", clause))
                self.assertEqual([a["column"] for a in result["source_anchors"] if a["sql"] == "id"], ["payload"])

    def test_alias_does_not_override_qualified_or_window_input(self):
        for query in ("SELECT t.payload AS id FROM db.t t SORT BY get_json_object(t.id,'$.k')",
                      "SELECT t.payload AS id, rank() OVER (ORDER BY get_json_object(id,'$.k')) FROM db.t t"):
            with self.subTest(query=query):
                row, = self.audit(query)["occurrences"]
                self.assertEqual(row["column"], "id")

    def test_derived_sort_alias_is_not_a_physical_column(self):
        sql = "SELECT upper(t.payload) AS id FROM db.t t SORT BY get_json_object(id,'$.k')"
        result = self.audit(sql)
        self.assertIsNone(result["occurrences"][0]["source"])
        self.assertFalse(any(a["column"] == "id" for a in result["source_anchors"]))

    def test_generator_sort_alias_cannot_anchor_a_physical_homonym(self):
        sql = ("SELECT json_tuple(t.payload,'k','v') AS (id,j) FROM db.t t "
               "ORDER BY get_json_object(id,'$.outer'), get_json_object(t.id,'$.physical')")
        uses = analyze_subfields(sql, "spark")["uses"]
        self.assertEqual([u["path"] for u in uses if u.get("column") == "id"], ["$.physical"])
        result = self.audit(sql)
        self.assertEqual([r["column"] for r in result["occurrences"]], ["payload", "payload", None, "id"])
        self.assertEqual([a["sql"] for a in result["source_anchors"] if a["column"] == "id"], ["t.id"])

    def test_same_line_retains_distinct_consumer_roles(self):
        sql = "SELECT t.payload FROM db.t t WHERE length(t.payload)>2 ORDER BY t.payload"
        records = [
            {"kind": "WHOLE_OUTPUT", "reason": "final_projection", "line": 1, "status": "KEEP"},
            {"kind": "WHOLE_VALUE_READ", "reason": "where_control", "line": 1, "status": "KEEP"},
            {"kind": "WHOLE_VALUE_READ", "reason": "order_control", "line": 1, "status": "KEEP"},
        ]
        facts = column_facts(sql, "spark", "db.t", native={"payload": records * 2})["facts"]
        self.assertCountEqual([(r["kind"], r.get("reason")) for r in facts],
                              [("whole_output", None), ("whole_usage", "where_control"),
                               ("whole_usage", "order_control")])


if __name__ == "__main__":
    unittest.main()
