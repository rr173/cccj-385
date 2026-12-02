"""Schema normalization and alias tolerance tests."""
import json
import unittest
from pathlib import Path

from typeworkshop.schema import parse_instance, natural_sort_key, rank_blocks
from typeworkshop import InstanceError

ROOT = Path(__file__).resolve().parent.parent


class TestSchema(unittest.TestCase):
    def test_small_box_fixture_parses(self):
        raw = json.loads((ROOT / "examples" / "small_box.json").read_text("utf-8"))
        inst = parse_instance(raw)
        self.assertEqual(inst.plate.rows, 5)
        self.assertEqual(inst.plate.cols, 10)
        self.assertIn((0, 8), inst.plate.forbidden)
        self.assertIn((3, 7), inst.plate.forbidden)  # catalog rect
        self.assertIn((4, 9), inst.plate.forbidden)
        self.assertIn((1, 6), inst.plate.forbidden)
        self.assertEqual({b.bid for b in inst.blocks}, {"B-TITLE", "B-BODY"})
        self.assertEqual(inst.blocks[0].role, "title")
        self.assertIn("T099", inst.mounted)
        # implicit title/body same-page pair
        self.assertIn(("B-TITLE", "B-BODY"), inst.same_page_pairs)
        # glyph resolution of the mounted-only preferred 照
        zhao = inst.char_candidates["照"]
        self.assertEqual({g.gid for g in zhao}, {"G-ZHAO", "G-ZHAO-V"})
        t99 = next(t for t in inst.type_blocks if t.bid == "T099")
        self.assertIn("G-ZHAO", t99.gids)
        t008 = next(t for t in inst.type_blocks if t.bid == "T008")
        self.assertIn("G-ZHAO-V", t008.gids)

    def test_chinese_alias_keys(self):
        raw = {
            "印版": {"行数": 4, "列数": 9,
                     "印章剧目": [{"id": "印一", "kind": "seal",
                                   "rect": {"row": 0, "col": 0, "rows": 1, "cols": 2}}],
                     "不可用格": [[3, 8]]},
            "文本块": [{"编号": "A", "类别": "标题", "文本": "题", "指定列": 5}],
            "允许折行的分隔符": "，。",
            "同义字形候选": [{"编号": "g1", "字": "题", "格宽": 1, "首选": True}],
            "活字盒": [{"编号": "字一", "允许字形": ["g1"]},
                       {"编号": "字二", "允许字形": ["g1"]}],
            "已上机": ["字二"],
        }
        inst = parse_instance(raw)
        self.assertEqual(inst.plate.rows, 4)
        self.assertEqual(inst.plate.cols, 9)
        self.assertIn((0, 0), inst.plate.forbidden)
        self.assertIn((0, 1), inst.plate.forbidden)
        self.assertIn((3, 8), inst.plate.forbidden)
        self.assertEqual(inst.blocks[0].role, "title")
        self.assertEqual(inst.blocks[0].col, 5)
        self.assertEqual(inst.separators, {"，", "。"})
        self.assertIn("字二", inst.mounted)
        self.assertEqual(inst.glyphs["g1"].preferred, True)

    def test_glyph_dict_keyed_by_char(self):
        raw = {
            "plate": {"rows": 2, "cols": 4},
            "blocks": [{"id": "B", "text": "山", "column": 0}],
            "glyphs": {"山": [
                {"id": "a", "width": 1, "preferred": True},
                {"id": "b", "width": 2}]},
            "type_box": [{"id": "T1", "glyphs": ["a", "b"]}],
        }
        inst = parse_instance(raw)
        gs = inst.char_candidates["山"]
        self.assertEqual([g.gid for g in gs], ["a", "b"])
        self.assertTrue(gs[0].preferred)
        self.assertFalse(gs[1].preferred)

    def test_coordinate_shapes(self):
        raw = {
            "plate": {"rows": 6, "cols": 6,
                      "blocked_cells": [[1, 2], {"row": 3, "col": 4},
                                        [0, 0, 2, 2]]},
            "blocks": [{"id": "B", "text": "x", "column": 0}],
            "type_box": [],
        }
        inst = parse_instance(raw)
        self.assertIn((1, 2), inst.plate.forbidden)
        self.assertIn((3, 4), inst.plate.forbidden)
        # flat rect [row,col,rows,cols] = (0,0)..(1,1)
        self.assertIn((0, 0), inst.plate.forbidden)
        self.assertIn((1, 1), inst.plate.forbidden)

    def test_duplicate_block_ids_rejected(self):
        raw = {"plate": {"rows": 2, "cols": 4},
               "blocks": [{"id": "X", "text": "a", "column": 0},
                          {"id": "X", "text": "b", "column": 1}]}
        with self.assertRaises(InstanceError):
            parse_instance(raw)

    def test_mounted_unknown_rejected(self):
        raw = {"plate": {"rows": 2, "cols": 4},
               "blocks": [{"id": "B", "text": "a", "column": 0}],
               "type_box": [{"id": "T1", "glyphs": []}],
               "mounted": ["GHOST"]}
        with self.assertRaises(InstanceError):
            parse_instance(raw)

    def test_natural_sort(self):
        self.assertLess(natural_sort_key("T2"), natural_sort_key("T10"))
        self.assertLess(natural_sort_key("T01"), natural_sort_key("T02"))
        ranks = rank_blocks(["T10", "T2", "T1"])
        self.assertEqual(sorted(["T10", "T2", "T1"], key=natural_sort_key),
                         ["T1", "T2", "T10"])
        self.assertEqual(ranks["T1"], 0)


if __name__ == "__main__":
    unittest.main()
