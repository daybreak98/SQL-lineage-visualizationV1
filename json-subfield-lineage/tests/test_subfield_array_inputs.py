"""Regression checks for Hive projection offsets and partially proven input paths."""
import unittest

from pathlib import Path
import sys

CLI = Path(__file__).resolve().parents[1] / "scripts" / "cli"
sys.path[:0] = [str(CLI / "vendor"), str(CLI / "engine")]

from app.services.subfield_pruning import assess_pruning


def assess(expr, paths=None, dialect="hive", inventory=None):
    target = {"source": "db.t", "column": "j", "paths": paths}
    result = assess_pruning(f"SELECT {expr} FROM db.t t", dialect, [target], {}, inventory or {}, [])
    return {row["path"]: row for row in result["entries"]}


def states(rows):
    return {path: row["status"] for path, row in rows.items()}


class TestProjectedArrays(unittest.TestCase):
    def test_wildcard_selects_aggregated_objects(self):
        # With items=[{"info":{"id":1}},{"info":{"id":2}}], Hive projects info
        # into a list first. The second wildcard can select those objects.
        for base, prefix in (("t.j", "$"), ("get_json_object(t.j,'$.box')", "$.box::json")):
            expr = f"get_json_object({base},'$.items[*].info[*].id')"
            key = prefix + ".items[0].info.id"
            other = prefix + ".items[0].info.peer"
            with self.subTest(expr=expr):
                rows = assess(expr, [key, other, "$.spare"])
                self.assertEqual(states(rows), {key: "UNKNOWN", other: "PRUNE", "$.spare": "PRUNE"})
                self.assertEqual(rows[key]["gaps"], ["JSON_SHAPE_UNVERIFIED"])
                self.assertEqual(assess(expr, [key])[key], rows[key])
                self.assertEqual(states(assess(expr, [key], "spark")), {key: "PRUNE"})

    def test_terminal_selection_can_return_the_entire_encoded_value(self):
        for base, prefix in (("t.j", "$"), ("get_json_object(t.j,'$.box')", "$.box::json")):
            key = prefix + ".items[0].info::json.id"
            other = prefix + ".items[0].peer::json.id"
            for selector in ("[0]", "[*]"):
                raw = f"get_json_object({base},'$.items[*].info{selector}')"
                for expr in (raw, f"opaque({raw})", f"get_json_object({raw},t.runtime_path)"):
                    with self.subTest(expr=expr):
                        self.assertEqual(states(assess(expr, [key, other])), {key: "UNKNOWN", other: "PRUNE"})
                        self.assertEqual(states(assess(expr, [key], "spark")), {key: "PRUNE"})

    def test_projected_value_can_also_supply_a_split_input(self):
        expr = "get_json_object(t.j,'$.items[*].info[1]')"
        key = '$.items[0].info::split("[|]")[1]::json.id'
        other = '$.items[0].peer::split("[|]")[1]::json.id'
        self.assertEqual(states(assess(expr, [key, other])), {key: "UNKNOWN", other: "PRUNE"})

    def test_partial_wildcard_and_dynamic_lookup_preserve_concrete_inputs(self):
        scenarios = [
            ("get_json_object(t.j,'$.items[*].id[-1]')", ["$.items"], "PATH_LITERAL_UNVERIFIED"),
            ("get_json_object(get_json_object(t.j,'$.box'),'$.items[*].id[-1]')",
             ["$.box", "$.box::json.items"], "PATH_LITERAL_UNVERIFIED"),
            ("get_json_object(get_json_object(get_json_object(t.j,'$.box'),'$.items'),t.runtime_path)",
             ["$.box", "$.box::json.items"], "DYNAMIC_PATH"),
        ]
        for dialect in ("hive", "spark"):
            for expr, expected, code in scenarios:
                with self.subTest(dialect=dialect, expr=expr):
                    rows = assess(expr, dialect=dialect)
                    self.assertEqual(states(rows), dict.fromkeys(expected, "UNKNOWN"))
                    self.assertEqual(rows, assess(expr, expected, dialect))
                    self.assertTrue(all(code in row["gaps"] for row in rows.values()))
                    self.assertEqual(assess(expr, [], dialect), {})
                    self.assertEqual(set(assess(expr, None, dialect, {"db.t": {"j": ["$.spare"]}})), {"$.spare"})
                    self.assertEqual(states(assess(expr, ["$.spare"], dialect)), {"$.spare": "PRUNE"})
            self.assertEqual(assess("get_json_object(t.j,'$[*].id[-1]')", dialect=dialect), {})


if __name__ == "__main__":
    unittest.main()
