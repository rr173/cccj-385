"""Independent validator tests: tampered plans must be rejected."""
import copy
import json
import unittest
from pathlib import Path

from typeworkshop.layout import validate_plan
from typeworkshop.schema import parse_instance
from typeworkshop.solver import solve

ROOT = Path(__file__).resolve().parent.parent


class TestValidator(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        raw = json.loads((ROOT / "examples" / "small_box.json").read_text("utf-8"))
        cls.inst = parse_instance(raw)
        cls.plan = solve(parse_instance(raw))

    def test_clean_plan_valid(self):
        rep = validate_plan(self.inst, self.plan)
        self.assertTrue(rep["valid"], rep["errors"])

    def test_duplicate_block_use_rejected(self):
        p = copy.deepcopy(self.plan)
        # Point the last position at T001, already used by position 0.
        last = p["assignments"][-1]
        last["type_block_id"] = "T001"
        for pg in p["pages"]:
            for pl in pg["placements"]:
                for g in pl["glyphs"]:
                    if g["position"] == last["position"]:
                        g["type_block_id"] = "T001"
        rep = validate_plan(self.inst, p)
        self.assertFalse(rep["valid"])
        self.assertTrue(any("T001" in e and "重复" in e for e in rep["errors"]),
                        rep["errors"])

    def test_mounted_block_rejected(self):
        p = copy.deepcopy(self.plan)
        p["assignments"][0]["type_block_id"] = "T099"
        for pg in p["pages"]:
            for pl in pg["placements"]:
                for g in pl["glyphs"]:
                    if g["position"] == 0:
                        g["type_block_id"] = "T099"
        rep = validate_plan(self.inst, p)
        self.assertFalse(rep["valid"])
        self.assertTrue(any("已上机" in e for e in rep["errors"]), rep["errors"])

    def test_locked_cell_overlap_rejected(self):
        p = copy.deepcopy(self.plan)
        # Move the title's first glyph onto seal cell (0,8).
        for pg in p["pages"]:
            for pl in pg["placements"]:
                if pl["block_id"] == "B-TITLE":
                    pl["glyphs"][0]["column"] = 8
                    pl["glyphs"][0]["cells"] = [{"row": 0, "column": 8}]
        rep = validate_plan(self.inst, p)
        self.assertFalse(rep["valid"])
        self.assertTrue(any("锁死" in e or "不可用" in e for e in rep["errors"]),
                        rep["errors"])

    def test_objective_tamper_rejected(self):
        p = copy.deepcopy(self.plan)
        p["objective"]["pages"] = 99
        rep = validate_plan(self.inst, p)
        self.assertFalse(rep["valid"])
        self.assertTrue(any("pages" in e for e in rep["errors"]))

    def test_wrong_glyph_rejected(self):
        p = copy.deepcopy(self.plan)
        p["assignments"][0]["glyph_id"] = "G-LIU-W"  # not a 山 candidate
        rep = validate_plan(self.inst, p)
        self.assertFalse(rep["valid"])


if __name__ == "__main__":
    unittest.main()
