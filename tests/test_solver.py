"""Solver correctness: canonical fixture, hand cases, lex matching and a
randomized differential check against the complete brute-force engine."""
import json
import random
import unittest
from pathlib import Path

from typeworkshop import NoSolution
from typeworkshop.layout import validate_plan
from typeworkshop.schema import parse_instance
from typeworkshop.solver import (solve, exhaustive_report,
                                 lex_min_assignment, _search, SearchStats)

ROOT = Path(__file__).resolve().parent.parent
EX = ROOT / "examples"


def load(name):
    return json.loads((EX / name).read_text("utf-8"))


class TestLexMatching(unittest.TestCase):
    def test_smallest_compatible_can_fail_residual(self):
        # Position 0 may take rank 0 or 1; position 1 can ONLY take rank 0.
        # Naive "smallest compatible" would pick 0 and strand position 1;
        # the lex-min perfect matching must pick [1, 0].
        compat = [{0, 1}, {0}]
        assign, key = lex_min_assignment(compat, m=2, order=[0, 1])
        self.assertEqual(assign, [1, 0])
        self.assertEqual(key, (1, 0))

    def test_identity_chain(self):
        compat = [{i} for i in range(4)]
        assign, key = lex_min_assignment(compat, m=4)
        self.assertEqual(assign, [0, 1, 2, 3])

    def test_no_matching(self):
        compat = [{0}, {0}]  # two positions, one block
        assign, key = lex_min_assignment(compat, m=1)
        self.assertIsNone(assign)
        self.assertIsNone(key)


class TestSmallBoxCanonical(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = load("small_box.json")
        cls.inst = parse_instance(cls.raw)
        cls.report = exhaustive_report(cls.inst)
        cls.plan = solve(parse_instance(cls.raw))

    def test_exhaustive_finds_optimum(self):
        self.assertTrue(self.report["ok"], self.report)
        k = self.report["optimal_key"]
        self.assertEqual(k["pages"], 1)
        self.assertEqual(k["non_preferred_glyphs"], 1)
        self.assertEqual(k["break_signature"], [2, 5, 9, 12, 16])
        self.assertEqual(k["id_rank_signature"], list(range(16)))
        self.assertGreaterEqual(self.report["stats"]["feasible"], 1)

    def test_solver_matches_exhaustive_and_validates(self):
        obj = self.plan["objective"]
        k = self.report["optimal_key"]
        self.assertEqual(obj["pages"], k["pages"])
        self.assertEqual(obj["non_preferred_glyphs"], k["non_preferred_glyphs"])
        self.assertEqual(obj["break_signature"], k["break_signature"])
        self.assertEqual(obj["id_sequence"], [f"T{i:03d}" for i in range(1, 17)])
        check = validate_plan(self.inst, self.plan)
        self.assertTrue(check["valid"], check["errors"])
        self.assertEqual(check["report"]["non_preferred_glyphs"], 1)

    def test_mounted_block_never_used(self):
        used = set(self.plan["objective"]["id_sequence"])
        self.assertNotIn("T099", used)

    def test_render_avoids_locked_cells(self):
        page = self.plan["pages"][0]
        render = page["render"]
        # seal row0 cols8,9 render as ■
        self.assertEqual(render[0][8], "■")
        self.assertEqual(render[0][9], "■")
        # catalog rows 3-4 cols 7-9 as ◆
        self.assertEqual(render[3][7], "◆")
        self.assertEqual(render[4][9], "◆")
        # blocked cells ✕
        self.assertEqual(render[1][6], "✕")
        self.assertEqual(render[2][6], "✕")


class TestHandCases(unittest.TestCase):
    def test_force_nonpreferred_when_preferred_block_mounted(self):
        raw = {
            "plate": {"rows": 2, "cols": 6},
            "blocks": [{"id": "B", "text": "照", "column": 0}],
            "break_separators": ["，"],
            "glyphs": [
                {"id": "GP", "char": "照", "width": 1, "preferred": True},
                {"id": "GV", "char": "照", "width": 1, "preferred": False}],
            "type_box": [
                {"id": "T1", "glyphs": ["GP"]},
                {"id": "T2", "glyphs": ["GV"]}],
            "mounted": ["T1"],
        }
        inst = parse_instance(raw)
        plan = solve(inst)
        self.assertEqual(plan["objective"]["pages"], 1)
        self.assertEqual(plan["objective"]["non_preferred_glyphs"], 1)
        a = plan["assignments"][0]
        self.assertEqual(a["glyph_id"], "GV")
        self.assertEqual(a["type_block_id"], "T2")
        self.assertTrue(validate_plan(inst, plan)["valid"])

    def test_obstacle_forces_early_break(self):
        # Text "甲乙丙丁" with a separator after 乙; plate cols=4, col=0.
        # A single line of 4 fits width but hits blocked cell (0,3).
        # Breaking after 乙 yields lines "甲乙" (cols0-1) and "丙丁" (row1).
        raw = {
            "plate": {"rows": 3, "cols": 4, "blocked_cells": [[0, 3]]},
            "blocks": [{"id": "B", "text": "甲乙，丙丁", "column": 0}],
            "break_separators": ["，"],
            "glyphs": [{"id": f"G{c}", "char": c, "width": 1}
                       for c in "甲乙，丙丁"],
            "type_box": [{"id": f"T{i}", "glyphs": [f"G{c}"]}
                         for i, c in enumerate("甲乙，丙丁", start=1)],
        }
        inst = parse_instance(raw)
        plan = solve(inst)
        self.assertTrue(validate_plan(inst, plan)["valid"])
        # The winning break must be after the comma (boundary local 3).
        breaks = [b["boundary_local"] for b in plan["line_breaks"]]
        self.assertEqual(breaks, [3])
        self.assertEqual(len(plan["pages"]), 1)
        # second line on row 1
        rows = {pl["line_index"]: pl["row"] for pl in plan["pages"][0]["placements"]}
        self.assertEqual(rows[0], 0)
        self.assertEqual(rows[1], 1)

    def test_title_body_same_page_forces_partition(self):
        # Plate only 2 rows high and 4 cols wide; the body has dense commas so
        # the width-feasible wrap yields 4 body lines -> at most 2 per page,
        # forcing 2 pages. The title (1 char at col 3, row 0) must share
        # page 1 with the body's first line (kept within cols 0..2).
        text = "一二，三四，五六，七八"
        raw = {
            "plate": {"rows": 2, "cols": 4},
            "blocks": [
                {"id": "T", "role": "title", "text": "题", "column": 3},
                {"id": "B", "role": "body", "text": text, "column": 0}],
            "break_separators": ["，"],
            "glyphs": [{"id": f"G{c}", "char": c, "width": 1}
                       for c in set(text + "题")],
            "type_box": [{"id": f"T{i:02d}", "glyphs": [f"G{c}"]}
                         for i, c in enumerate("题" + text, start=1)],
        }
        inst = parse_instance(raw)
        plan = solve(inst)
        check = validate_plan(inst, plan)
        self.assertTrue(check["valid"], check["errors"])
        self.assertEqual(plan["objective"]["pages"], 2)
        title_page = next(pg["page"] for pg in plan["pages"]
                          if any(pl["block_id"] == "T" for pl in pg["placements"]))
        body_first_page = next(pg["page"] for pg in plan["pages"]
                               if any(pl["block_id"] == "B" and
                                      pl["line_index"] == 0
                                      for pl in pg["placements"]))
        self.assertEqual(title_page, body_first_page,
                         "标题与正文首行必须同页")
        # page 1 carries exactly the title plus two body lines (row limit)
        p1 = next(pg for pg in plan["pages"] if pg["page"] == 1)
        body_rows_p1 = [pl["row"] for pl in p1["placements"]
                        if pl["block_id"] == "B"]
        self.assertEqual(body_rows_p1, [0, 1])

    def test_unsolvable_scarcity_fixture(self):
        inst = parse_instance(load("unsolvable_scarcity.json"))
        with self.assertRaises(NoSolution) as ctx:
            solve(inst)
        self.assertEqual(ctx.exception.code, "GLYPH_BLOCK_SCARCITY")

    def test_unsolvable_layout_fixture(self):
        inst = parse_instance(load("unsolvable_layout.json"))
        with self.assertRaises(NoSolution) as ctx:
            solve(inst)
        self.assertEqual(ctx.exception.code, "LINE_WIDTH_EXCEEDS_PLATE")


class TestRandomDifferential(unittest.TestCase):
    """Compare the bounded main solver with the complete exhaustive oracle on
    many tiny random instances; they must agree on feasibility and the full
    lexicographic optimum."""

    def _random_instance(self, rng):
        chars = ["甲", "乙", "丙", "丁", "，", "。"]
        n_blocks = rng.randint(1, 2)
        blocks = []
        used_chars = set()
        for bi in range(n_blocks):
            n = rng.randint(1, 6)
            text = "".join(rng.choice(chars) for _ in range(n))
            # ensure at least one separator opportunity sometimes
            if rng.random() < 0.6 and "，" not in text and n >= 3:
                text = text[: rng.randint(1, n - 1)] + "，" + text[
                    rng.randint(1, n - 1):]
            col = rng.randint(0, 2)
            role = "title" if bi == 0 and rng.random() < 0.4 else "body"
            blocks.append({"id": f"B{bi+1}", "role": role, "text": text,
                           "column": col})
            used_chars.update(text)
        rows = rng.randint(2, 5)
        cols = rng.randint(4, 9)
        blocked = []
        for _ in range(rng.randint(0, 3)):
            blocked.append([rng.randrange(rows), rng.randrange(cols)])
        glyphs = []
        for ci, ch in enumerate(sorted(used_chars)):
            glyphs.append({"id": f"G{ci}A", "char": ch, "width": 1,
                           "preferred": True})
            if rng.random() < 0.5:
                glyphs.append({"id": f"G{ci}B", "char": ch,
                               "width": rng.choice([1, 2]),
                               "preferred": False})
        n_pos = sum(len(b["text"]) for b in blocks)
        n_box = n_pos + rng.randint(0, 2)
        box = []
        all_gids = [g["id"] for g in glyphs]
        for i in range(n_box):
            k = rng.randint(1, 3)
            refs = rng.sample(all_gids, min(k, len(all_gids)))
            box.append({"id": f"K{i+1:02d}", "glyphs": refs})
        return {
            "plate": {"rows": rows, "cols": cols, "blocked_cells": blocked},
            "blocks": blocks,
            "break_separators": ["，", "。"],
            "glyphs": glyphs,
            "type_box": box,
            "mounted": [],
            "options": {"time_limit_ms": 20000, "max_nodes": 8_000_000},
        }

    def test_matches_exhaustive_on_random_tiny_boxes(self):
        rng = random.Random(20261202)
        checked = 0
        solvable = 0
        for trial in range(40):
            raw = self._random_instance(rng)
            inst = parse_instance(raw)
            rep = exhaustive_report(inst)
            if rep["ok"]:
                solvable += 1
                plan = solve(parse_instance(raw))
                self.assertTrue(validate_plan(inst, plan)["valid"])
                a = plan["objective"]
                e = rep["plan"]["objective"]
                self.assertEqual(a["pages"], e["pages"], f"trial {trial}")
                self.assertEqual(a["non_preferred_glyphs"],
                                 e["non_preferred_glyphs"], f"trial {trial}")
                self.assertEqual(a["break_signature"], e["break_signature"],
                                 f"trial {trial}")
                self.assertEqual(a["id_sequence"], e["id_sequence"],
                                 f"trial {trial}")
                checked += 1
            else:
                with self.assertRaises(NoSolution, msg=f"trial {trial}"):
                    solve(parse_instance(raw))
        self.assertGreaterEqual(solvable, 5, "expected several solvable random cases")
        self.assertGreaterEqual(checked, 5)


if __name__ == "__main__":
    unittest.main()
