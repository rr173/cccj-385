"""Input normalization and validation.

The canonical protocol is documented in README.md.  The parser is deliberately
tolerant: it accepts the canonical English keys as well as common Chinese keys
and several natural shapes (glyph dictionaries keyed by character, rectangles
for locked regions, coordinate pairs, ...).  Everything is reduced to the
normalized dataclasses below, which the solver and the validator consume.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from . import InstanceError

# ---------------------------------------------------------------------------
# Alias tables (lower-cased keys, with Chinese keys kept verbatim)
# ---------------------------------------------------------------------------

def _pick(d: dict, *keys, default=None):
    """Return the first present key (exact match, then case-insensitive)."""
    if not isinstance(d, dict):
        return default
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    lower = {str(k).lower(): v for k, v in d.items()}
    for k in keys:
        lk = str(k).lower()
        if lk in lower and lower[lk] is not None:
            return lower[lk]
    return default


_TRUE = {"true", "1", "yes", "y", "是", "真", "首选", "t"}


def _as_bool(v: Any, default: bool = False) -> bool:
    if v is None:
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    s = str(v).strip().lower()
    return s in _TRUE


def _as_int(v: Any, field_name: str, *, default: int | None = None,
            minimum: int | None = None) -> int:
    if v is None:
        if default is not None:
            return default
        raise InstanceError(f"缺少整数字段 {field_name}")
    if isinstance(v, bool):
        iv = int(v)
    elif isinstance(v, int):
        iv = v
    elif isinstance(v, float):
        if abs(v - round(v)) > 1e-9:
            raise InstanceError(f"字段 {field_name} 必须是整数格数，得到 {v!r}")
        iv = int(round(v))
    else:
        m = re.search(r"-?\d+", str(v))
        if not m:
            raise InstanceError(f"字段 {field_name} 无法解析为整数：{v!r}")
        iv = int(m.group(0))
    if minimum is not None and iv < minimum:
        raise InstanceError(f"字段 {field_name}={iv} 小于最小值 {minimum}")
    return iv


def _coord(v: Any) -> tuple[int, int]:
    """Parse a coordinate as [row, col] or {'row':..,'col':..}."""
    if isinstance(v, (list, tuple)) and len(v) >= 2:
        return _as_int(v[0], "row"), _as_int(v[1], "col")
    if isinstance(v, dict):
        r = _pick(v, "row", "r", "top", "行", "行号", default=0)
        c = _pick(v, "col", "column", "c", "x", "列", "列号", default=0)
        return _as_int(r, "row"), _as_int(c, "col")
    raise InstanceError(f"无法解析坐标：{v!r}")


def _rect_cells(v: Any) -> list[tuple[int, int]]:
    """Expand a rectangle descriptor (or a list of coords) into cells."""
    if isinstance(v, (list, tuple)):
        numeric = [isinstance(x, (int, float)) and not isinstance(x, bool)
                   for x in v]
        # Flat rectangle [row, col, rows, cols]
        if len(v) == 4 and all(numeric):
            r, c, h, w = (_as_int(x, "rect") for x in v)
            return [(rr, cc) for rr in range(r, r + h) for cc in range(c, c + w)]
        # Single coordinate pair [row, col]
        if len(v) == 2 and all(numeric):
            return [(_as_int(v[0], "row"), _as_int(v[1], "col"))]
        # List of coordinate pairs / descriptors
        return [_coord(x) for x in v]
    if isinstance(v, dict):
        if "cells" in v or "coords" in v or "positions" in v:
            return _rect_cells(_pick(v, "cells", "coords", "positions"))
        nested = _pick(v, "rect", "region", "box", "bounds", "rectangle",
                       default=None)
        if isinstance(nested, (dict, list, tuple)):
            return _rect_cells(nested)
        r = _pick(v, "row", "r", "top", "行", default=0)
        c = _pick(v, "col", "c", "column", "x", "列", default=0)
        h = _pick(v, "rows", "height", "h", "row_count", "行数", "高", default=1)
        w = _pick(v, "cols", "width", "w", "col_count", "列数", "宽", default=1)
        r, c = _as_int(r, "row"), _as_int(c, "col")
        h = max(1, _as_int(h, "rows", minimum=1))
        w = max(1, _as_int(w, "cols", minimum=1))
        return [(rr, cc) for rr in range(r, r + h) for cc in range(c, c + w)]
    raise InstanceError(f"无法解析矩形/格位：{v!r}")


# ---------------------------------------------------------------------------
# Normalized data model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Glyph:
    gid: str
    char: str
    width: int
    preferred: bool
    label: str = ""

    def to_dict(self) -> dict:
        return {"id": self.gid, "char": self.char, "width": self.width,
                "preferred": self.preferred, "label": self.label}


@dataclass
class TypeBlock:
    bid: str
    refs: list[str] = field(default_factory=list)   # raw allowed-glyph refs
    gids: set[str] = field(default_factory=set)      # resolved glyph ids
    chars: set[str] = field(default_factory=set)      # refs that are characters

    def supports(self, gid: str, char: str) -> bool:
        return gid in self.gids or char in self.chars


@dataclass
class LockedRegion:
    lid: str
    kind: str
    cells: list[tuple[int, int]]


@dataclass
class TextBlock:
    bid: str
    text: str
    col: int
    role: str                 # "title" | "body"
    origin_row: int = 0
    offset: int = 0          # global character offset in reading stream

    @property
    def is_title(self) -> bool:
        return self.role == "title"


@dataclass
class Plate:
    rows: int
    cols: int
    forbidden: set[tuple[int, int]]
    locked: list[LockedRegion]
    blocked: list[tuple[int, int]]

    def in_bounds(self, r: int, c: int) -> bool:
        return 0 <= r < self.rows and 0 <= c < self.cols


@dataclass
class Instance:
    name: str
    plate: Plate
    blocks: list[TextBlock]
    separators: set[str]
    glyphs: dict[str, Glyph]
    char_candidates: dict[str, list[Glyph]]
    type_blocks: list[TypeBlock]
    mounted: set[str]
    same_page_pairs: list[tuple[str, str]]
    options: dict[str, Any]
    raw: dict[str, Any]

    # -- convenience -------------------------------------------------------
    @property
    def all_positions(self) -> list["Position"]:
        out: list[Position] = []
        for b in self.blocks:
            for j, ch in enumerate(b.text):
                out.append(Position(len(out), b.bid, j, ch, b.offset + j))
        return out

    def glyphs_for_char(self, ch: str) -> list[Glyph]:
        if ch in self.char_candidates:
            return self.char_candidates[ch]
        g = Glyph(gid=f"auto:{ch}", char=ch, width=1, preferred=True,
                  label="结构化默认字形")
        self.char_candidates[ch] = [g]
        self.glyphs[g.gid] = g
        return [g]

    def available_type_blocks(self) -> list[TypeBlock]:
        return [tb for tb in self.type_blocks if tb.bid not in self.mounted]


@dataclass(frozen=True)
class Position:
    gidx: int          # global position index in reading order
    block_id: str
    local_index: int
    char: str
    global_offset: int


# ---------------------------------------------------------------------------
# Parsing pieces
# ---------------------------------------------------------------------------

def _parse_glyph_list(raw_glyphs: Any) -> tuple[dict[str, Glyph], dict[str, list[Glyph]]]:
    glyphs: dict[str, Glyph] = {}
    by_char: dict[str, list[Glyph]] = {}

    def add(g: Glyph):
        if g.gid in glyphs:
            # Keep first definition but allow merging? Duplicate ids are an error
            # only if contradictory; here last wins for mutable fields.
            glyphs[g.gid] = g
        else:
            glyphs[g.gid] = g
        by_char.setdefault(g.char, [])
        if g not in by_char[g.char]:
            by_char[g.char].append(g)

    if raw_glyphs is None:
        return glyphs, by_char

    glyph_field_keys = {"id", "glyph_id", "gid", "char", "character", "text",
                        "width", "w", "cell_width", "格宽", "preferred",
                        "首选", "label", "variant", "编号", "字", "宽度"}

    # Shape 0: a single glyph object
    if isinstance(raw_glyphs, dict) and set(raw_glyphs.keys()) & glyph_field_keys \
            and not any(isinstance(v, (dict, list)) for v in raw_glyphs.values()):
        raw_glyphs = [raw_glyphs]

    # Shape A: dict keyed by character -> candidate list / single candidate
    if isinstance(raw_glyphs, dict) and not (set(raw_glyphs.keys()) &
                                              {"id", "glyph_id", "gid"}):
        for ch, forms in raw_glyphs.items():
            ch = str(ch)
            if isinstance(forms, (dict, list)):
                flist = forms if isinstance(forms, list) else [forms]
            else:
                flist = [forms]
            for idx, f in enumerate(flist):
                if isinstance(f, dict):
                    gid = str(_pick(f, "id", "glyph_id", "gid", "编号",
                                    default=f"g::{ch}::{idx}"))
                    gchar = str(_pick(f, "char", "character", "text", "字",
                                      "字形", default=ch))
                    if len(gchar) > 1 and gchar != ch:
                        # A label-like text field; the dictionary key is the char.
                        gchar = ch
                    width = _as_int(_pick(f, "width", "w", "cell_width", "格宽",
                                          "宽度", default=1), "glyph.width",
                                    minimum=1)
                    pref = _as_bool(_pick(f, "preferred", "prefer", "primary",
                                          "首选", "首选字形", "主选",
                                          default=None), default=False)
                    label = str(_pick(f, "label", "variant", "name", "别名",
                                      default="") or "")
                    add(Glyph(gid, gchar or ch, width, pref, label))
                else:
                    add(Glyph(f"g::{ch}::{idx}", ch, 1, idx == 0, str(f)))
        _mark_first_preferred(by_char)
        return glyphs, by_char

    # Shape B: flat list of candidate glyphs
    if isinstance(raw_glyphs, list):
        for idx, f in enumerate(raw_glyphs):
            if isinstance(f, str):
                # Bare character string -> one width-1 preferred glyph
                ch = f
                add(Glyph(f"g::{ch}::{idx}", ch, 1, True, ""))
                continue
            if not isinstance(f, dict):
                raise InstanceError(f"字形候选必须是对象或字符：{f!r}")
            gid = str(_pick(f, "id", "glyph_id", "gid", "编号",
                            default=f"g{idx:03d}"))
            gchar = _pick(f, "char", "character", "字", "字形")
            text = _pick(f, "text", "content", "文本")
            if gchar is None and text is not None:
                gchar = str(text)
            gchar = str(gchar if gchar is not None else "")
            if not gchar:
                raise InstanceError(f"字形 {gid} 缺少所属字符 char")
            if len(gchar) > 1:
                # e.g. {"char": "山", "variant": "宽式"} handled via label;
                # a multi-char char field is likely a label -> take first char
                gchar = gchar[0]
            width = _as_int(_pick(f, "width", "w", "cell_width", "格宽",
                                  "宽度", default=1), "glyph.width", minimum=1)
            pref = _as_bool(_pick(f, "preferred", "prefer", "primary", "首选",
                                  "首选字形", "主选", default=False), default=False)
            label = str(_pick(f, "label", "variant", "name", "alias", "别名",
                              default="") or "")
            add(Glyph(gid, gchar, width, pref, label))
        _mark_first_preferred(by_char)
        return glyphs, by_char

    raise InstanceError("glyphs 必须是列表或以字符为键的字典")


def _mark_first_preferred(by_char: dict[str, list[Glyph]]):
    for ch, gs in list(by_char.items()):
        if not any(g.preferred for g in gs):
            by_char[ch] = [Glyph(g.gid, g.char, g.width, True, g.label)
                           if i == 0 else g for i, g in enumerate(gs)]


def _parse_type_box(raw_box: Any, glyphs: dict[str, Glyph],
                    by_char: dict[str, list[Glyph]]) -> list[TypeBlock]:
    if raw_box is None:
        return []
    if isinstance(raw_box, dict):
        # {"blocks": [...]} or id->refs map
        if "blocks" in raw_box or "type_blocks" in raw_box:
            raw_box = _pick(raw_box, "blocks", "type_blocks", "type_box",
                            "字块", "活字盒")
        else:
            out: list[TypeBlock] = []
            for bid, refs in raw_box.items():
                out.append(_make_block(str(bid), refs, glyphs, by_char))
            return out
    if not isinstance(raw_box, list):
        raise InstanceError("type_box 必须是字块列表")
    out = []
    for i, tb in enumerate(raw_box):
        if isinstance(tb, str):
            out.append(_make_block(tb, [], glyphs, by_char))
            continue
        if not isinstance(tb, dict):
            raise InstanceError(f"字块必须是对象：{tb!r}")
        bid = str(_pick(tb, "id", "block_id", "bid", "number", "编号", "字块编号",
                        default=f"T{i+1:03d}"))
        refs = _pick(tb, "glyphs", "allowed_glyphs", "allowed", "glyph_ids",
                     "允许的字形", "允许字形", "字形", default=[])
        if isinstance(refs, str):
            refs = [refs]
        refs = list(refs or [])
        out.append(_make_block(bid, refs, glyphs, by_char))
    ids = [tb.bid for tb in out]
    if len(set(ids)) != len(ids):
        dup = next(x for x in ids if ids.count(x) > 1)
        raise InstanceError(f"活字盒中字块编号重复：{dup}")
    return out


def _make_block(bid: str, refs: Iterable[Any], glyphs: dict[str, Glyph],
                by_char: dict[str, list[Glyph]]) -> TypeBlock:
    tb = TypeBlock(bid=bid)
    for ref in refs:
        if isinstance(ref, dict):
            rid = _pick(ref, "id", "glyph_id", "gid", "编号", default=None)
            rchar = _pick(ref, "char", "character", "字", default=None)
            if rid is not None:
                tb.refs.append(str(rid))
                if str(rid) in glyphs:
                    tb.gids.add(str(rid))
            if rchar is not None:
                rchar = str(rchar)
                tb.refs.append(rchar)
                if rchar in by_char:
                    tb.gids.update(g.gid for g in by_char[rchar])
                elif len(rchar) == 1:
                    tb.chars.add(rchar)
        else:
            s = str(ref)
            tb.refs.append(s)
            if s in glyphs:
                tb.gids.add(s)
            elif s in by_char:
                tb.gids.update(g.gid for g in by_char[s])
            elif len(s) == 1:
                # A bare character reference: the block can carry that character
                # in any of its structured candidate forms.
                tb.chars.add(s)
            else:
                # Could be a glyph label / key like "山@宽式" or "g-shan-1".
                matched = [g.gid for g in glyphs.values()
                           if g.label == s or f"{g.char}#{g.label}" == s
                           or f"{g.char}@{g.gid}" == s]
                tb.gids.update(matched)
    return tb


def _parse_separators(raw: Any) -> set[str]:
    if raw is None:
        return set(" 　\t，。、；：？！,.;:!?·—-…")
    if isinstance(raw, str):
        return set(raw)
    if isinstance(raw, (list, tuple, set)):
        out: set[str] = set()
        for x in raw:
            s = str(x)
            if len(s) == 1:
                out.add(s)
            else:
                out.update(s)
        return out
    raise InstanceError("break_separators 必须是字符串或字符列表")


def _parse_mounted(raw: Any) -> set[str]:
    if not raw:
        return set()
    if isinstance(raw, str):
        return {x.strip() for x in re.split(r"[,\s]+", raw) if x.strip()}
    out: set[str] = set()
    for x in raw:
        if isinstance(x, str):
            out.add(x)
        elif isinstance(x, dict):
            bid = _pick(x, "id", "block_id", "bid", "编号", "block", default=None)
            if bid is not None:
                out.add(str(bid))
        else:
            out.add(str(x))
    return out


def _parse_same_page(raw: Any, blocks: list[TextBlock]) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    by_id = {b.bid: b for b in blocks}
    if not raw:
        return pairs
    if isinstance(raw, dict) and ("pairs" in raw or "constraints" in raw):
        raw = _pick(raw, "pairs", "constraints", "same_page")
    for item in raw or []:
        if isinstance(item, dict):
            a = _pick(item, "a", "first", "title", "block_a", "from", "标题",
                      default=None)
            b = _pick(item, "b", "second", "body", "block_b", "to", "正文",
                      default=None)
            ids = _pick(item, "blocks", "pairs", "constraints", default=None)
            if ids and isinstance(ids, (list, tuple)) and len(ids) >= 2:
                a, b = ids[0], ids[1]
            if a is not None and b is not None:
                pairs.append((str(a), str(b)))
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            pairs.append((str(item[0]), str(item[1])))
    for a, b in pairs:
        if a not in by_id:
            raise InstanceError(f"same_page 引用了不存在的文本块：{a}")
        if b not in by_id:
            raise InstanceError(f"same_page 引用了不存在的文本块：{b}")
    return pairs


# ---------------------------------------------------------------------------
# Top-level parsing
# ---------------------------------------------------------------------------

def parse_instance(raw: dict[str, Any]) -> Instance:
    if not isinstance(raw, dict):
        raise InstanceError("求解输入必须是 JSON 对象")

    name = str(_pick(raw, "name", "title", "job", "job_name", "任务名",
                     "名称", default="未命名印版"))

    plate_raw = _pick(raw, "plate", "platen", "layout", "grid", "印版", "版面",
                      "印版规格", default=None)
    if plate_raw is None:
        # Flat plate fields at top level
        plate_raw = {k: raw[k] for k in
                     ("rows", "cols", "height", "width", "行数", "列数",
                      "locked", "blocked_cells", "unavailable") if k in raw}
    if not isinstance(plate_raw, dict):
        raise InstanceError("plate 必须是对象，包含 rows/cols")

    rows = _as_int(_pick(plate_raw, "rows", "row_count", "height", "R", "行数",
                         "高", default=None), "plate.rows", minimum=1)
    cols = _as_int(_pick(plate_raw, "cols", "col_count", "width", "C", "列数",
                         "宽", default=None), "plate.cols", minimum=1)

    forbidden: set[tuple[int, int]] = set()
    locked_regions: list[LockedRegion] = []

    locked_raw = _pick(plate_raw, "locked", "locked_items", "locked_regions",
                       "seals", "seal_items", "catalog", "印章剧目", "锁死",
                       default=[])
    if isinstance(locked_raw, dict) and not isinstance(
            _pick(locked_raw, "items", "regions", "locked"), (list, dict)):
        locked_raw = [locked_raw]
    elif isinstance(locked_raw, dict) and isinstance(
            _pick(locked_raw, "items", "regions", "locked"), list):
        locked_raw = _pick(locked_raw, "items", "regions", "locked")
    for i, item in enumerate(locked_raw or []):
        if isinstance(item, (list, tuple)) and item and all(
                isinstance(x, (int, float, list, tuple, dict)) for x in item):
            # Could be a list of coords directly
            cells = _rect_cells(item)
            lid = f"LOCK{i+1}"
            kind = "locked"
        else:
            lid = str(_pick(item, "id", "lid", "name", "编号", default=f"LOCK{i+1}"))
            kind = str(_pick(item, "kind", "type", "category", "类别",
                             default="locked"))
            if kind in ("印章", "seal", "stamp"):
                kind = "seal"
            elif kind in ("剧目", "catalog", "repertoire", "title_plate"):
                kind = "catalog"
            cells = _rect_cells(item)
        cells = [(r, c) for (r, c) in cells if 0 <= r < rows and 0 <= c < cols]
        locked_regions.append(LockedRegion(lid, kind, cells))
        forbidden.update(cells)

    blocked_raw = _pick(plate_raw, "blocked_cells", "unavailable_cells",
                        "blocked", "unavailable", "dead_cells", "不可用格",
                        "禁用格", default=[])
    blocked_cells: list[tuple[int, int]] = []
    for item in blocked_raw or []:
        blocked_cells.extend(_rect_cells(item))
    blocked_cells = sorted(set((r, c) for (r, c) in blocked_cells
                               if 0 <= r < rows and 0 <= c < cols))
    forbidden.update(blocked_cells)

    blocks_raw = _pick(raw, "blocks", "text_blocks", "texts", "paragraphs",
                       "文本块", "文本", default=None)
    if blocks_raw is None:
        # A single inline text block
        text = _pick(raw, "text", "content", "正文", default=None)
        if text is not None:
            blocks_raw = [{"id": "B1", "text": text,
                           "column": _pick(raw, "column", "col", "指定列",
                                           default=0),
                           "role": _pick(raw, "role", "type", default="body")}]
        else:
            raise InstanceError("缺少 blocks 文本块列表（或顶层 text）")
    if isinstance(blocks_raw, dict):
        blocks_raw = [dict(id=bid, **(v if isinstance(v, dict) else {"text": v}))
                      for bid, v in blocks_raw.items()]
    if not isinstance(blocks_raw, list) or not blocks_raw:
        raise InstanceError("blocks 必须是非空列表")

    separators = _parse_separators(_pick(raw, "break_separators", "separators",
                                         "break_chars", "wrap_separators",
                                         "允许折行的分隔符", "折行分隔符",
                                         "分隔符", default=None))

    glyphs, by_char = _parse_glyph_list(
        _pick(raw, "glyphs", "glyph_candidates", "glyph_options",
              "synonym_glyphs", "同义字形候选", "字形候选", "字形", default=[]))

    type_blocks = _parse_type_box(
        _pick(raw, "type_box", "type_blocks", "box", "movable_types",
              "活字盒", "字块盒", "字块", default=[]), glyphs, by_char)

    mounted = _parse_mounted(_pick(raw, "mounted", "mounted_ids", "in_use",
                                   "occupied_blocks", "已上机", "已上机字块",
                                   "占用字块", default=[]))
    # mounted ids must exist in the box catalog when catalog is non-empty
    catalog_ids = {tb.bid for tb in type_blocks}
    unknown_mounted = [m for m in mounted if catalog_ids and m not in catalog_ids]
    if unknown_mounted:
        raise InstanceError(
            f"mounted 引用了活字盒中不存在的字块编号：{unknown_mounted}")

    blocks: list[TextBlock] = []
    offset = 0
    for i, b in enumerate(blocks_raw):
        if isinstance(b, str):
            b = {"text": b}
        if not isinstance(b, dict):
            raise InstanceError(f"文本块必须是对象：{b!r}")
        bid = str(_pick(b, "id", "bid", "block_id", "编号", "块编号",
                        default=f"B{i+1}"))
        text = _pick(b, "text", "content", "body", "文本", "内容", default=None)
        if isinstance(text, list):
            text = "".join(str(x) for x in text)
        if text is None:
            raise InstanceError(f"文本块 {bid} 缺少 text")
        text = str(text)
        col = _as_int(_pick(b, "column", "col", "start_column", "x", "列",
                            "指定列", "起始列", default=0), f"block {bid}.column",
                      minimum=0)
        if col >= cols:
            raise InstanceError(
                f"文本块 {bid} 的指定列 column={col} 超出印版列数 cols={cols}")
        role_raw = str(_pick(b, "role", "type", "kind", "category", "类别",
                             default="body")).strip().lower()
        if role_raw in ("title", "heading", "h1", "标题", "题目", "题名"):
            role = "title"
        else:
            role = "body"
        origin_row = _as_int(_pick(b, "origin_row", "start_row", "row", "top",
                                   "起始行", default=0), f"block {bid}.row",
                             minimum=0)
        blocks.append(TextBlock(bid=bid, text=text, col=col, role=role,
                                origin_row=origin_row, offset=offset))
        offset += len(text)
    block_ids = [b.bid for b in blocks]
    if len(set(block_ids)) != len(block_ids):
        dup = next(x for x in block_ids if block_ids.count(x) > 1)
        raise InstanceError(f"文本块编号重复：{dup}")

    # same-page constraints: explicit + implicit title/body rule
    pairs = _parse_same_page(
        _pick(raw, "same_page", "same_page_constraints", "keep_together",
              "同页约束", default=[]), blocks)
    options = dict(_pick(raw, "options", "solver_options", "求解选项",
                         default={}) or {})
    if not isinstance(options, dict):
        raise InstanceError("options 必须是对象")
    if _as_bool(_pick(raw, "title_body_same_page", default=None), default=True):
        options.setdefault("title_body_same_page", True)
    if _as_bool(options.get("title_body_same_page"), default=True):
        titles = [b for b in blocks if b.is_title]
        bodies = [b for b in blocks if b.role == "body"]
        for t in titles:
            following = [b for b in bodies if blocks.index(b) > blocks.index(t)]
            target = following[0] if following else (bodies[0] if bodies else None)
            if target is not None:
                pair = (t.bid, target.bid)
                if pair not in pairs:
                    pairs.append(pair)

    max_pages = _as_int(options.get("max_pages")
                        or _pick(raw, "max_pages", "max_page", "最大页数",
                                 default=0) or 0, "max_pages", default=0,
                        minimum=0)
    options["max_pages"] = max_pages  # 0 = unlimited (bounded by line count)
    options.setdefault("exhaustive", False)
    options.setdefault("time_limit_ms", 15000)
    options.setdefault("max_nodes", 4_000_000)

    return Instance(name=name, plate=Plate(rows=rows, cols=cols,
                                           forbidden=forbidden,
                                           locked=locked_regions,
                                           blocked=blocked_cells),
                    blocks=blocks, separators=separators, glyphs=glyphs,
                    char_candidates=by_char, type_blocks=type_blocks,
                    mounted=mounted, same_page_pairs=pairs, options=options,
                    raw=raw)


def natural_sort_key(bid: str) -> tuple:
    """Natural ordering key for block ids: T2 < T10, 2 < 10."""
    parts = re.split(r"(\d+)", str(bid))
    key: list[tuple] = []
    for p in parts:
        if p.isdigit():
            key.append((1, int(p), ""))
        else:
            key.append((0, 0, p.lower()))
    return tuple(key)


def rank_blocks(bids: list[str]) -> dict[str, int]:
    ordered = sorted(bids, key=natural_sort_key)
    return {b: i for i, b in enumerate(ordered)}


def extract_catalog_ids(raw: dict[str, Any]) -> list[str]:
    """Best-effort extraction of type-block ids from a raw payload."""
    box = _pick(raw, "type_box", "type_blocks", "box", "movable_types",
                "活字盒", "字块盒", "字块", default=[])
    ids: list[str] = []
    if isinstance(box, dict) and not _pick(box, "blocks", "type_blocks",
                                           "type_box"):
        ids.extend(str(k) for k in box.keys())
        return ids
    if isinstance(box, dict):
        box = _pick(box, "blocks", "type_blocks", "type_box", "字块", default=[])
    if isinstance(box, list):
        for i, tb in enumerate(box):
            if isinstance(tb, str):
                ids.append(tb)
            elif isinstance(tb, dict):
                ids.append(str(_pick(tb, "id", "block_id", "bid", "number",
                                     "编号", "字块编号", default=f"T{i+1:03d}")))
    return ids
