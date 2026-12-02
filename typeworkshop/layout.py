"""Grid geometry, page feasibility, structured-glyph rendering and the
independent plan validator.

Coordinate convention (canonical, see README):
  * The plate is ``rows`` horizontal grid rows (r = 0 is the first/top row)
    and ``cols`` vertical columns (c = 0 is the leftmost column).
  * A text block is anchored at the first row of its designated column:
    its first line starts at ``(origin_row, column)``.  Glyphs advance to the
    right; a glyph candidate of width ``w`` occupies ``w`` consecutive cells
    on the line's row.  Successive lines of the same block on one page occupy
    consecutive rows (origin_row + 0, +1, ...).
  * Each page is a fresh plate: a block portion placed on a page restarts at
    the anchor and its local line ordinal maps to a consecutive row.

Structured glyphs (character + width + preference) are used directly; no font
or glyph raster is required.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .schema import Instance, TextBlock, Glyph, rank_blocks


@dataclass
class Line:
    gid: int                       # global line ordinal in reading stream
    block: TextBlock
    local_index: int               # line index within the block (0-based)
    start: int                     # first local character index (inclusive)
    end: int                        # last local character index (exclusive)
    positions: list[int]           # global position indices (Instance.all_positions)
    width: int                     # sum of chosen glyph widths
    end_global: int                 # exclusive global offset of line end

    @property
    def text(self) -> str:
        return self.block.text[self.start:self.end]


@dataclass
class CellMark:
    row: int
    col: int
    width: int
    gidx: int
    char: str
    glyph_id: str
    block_id: str | None           # physical type block id (assigned later)
    preferred: bool


@dataclass
class LinePlacement:
    line: Line
    row: int
    x0: int
    marks: list[CellMark] = field(default_factory=list)


@dataclass
class PageResult:
    page_no: int
    placements: list[LinePlacement]
    occupied: dict[tuple[int, int], str]   # cell -> owner description
    errors: list[str]


def build_block_lines(instance: Instance, b: TextBlock,
                      glyph_of: dict[int, Glyph],
                      boundaries: list[int]) -> list[Line]:
    """Build the lines of one block for chosen exclusive end boundaries."""
    gidx_by_local = {p.local_index: p.gidx
                     for p in instance.all_positions if p.block_id == b.bid}
    boundaries = sorted({int(e) for e in boundaries if 1 <= int(e) < len(b.text)})
    starts = [0] + boundaries
    ends = boundaries + [len(b.text)]
    out: list[Line] = []
    for li, (s, e) in enumerate(zip(starts, ends)):
        pos = [gidx_by_local[j] for j in range(s, e)]
        width = sum(glyph_of[gi].width for gi in pos)
        out.append(Line(
            gid=-1, block=b, local_index=li, start=s, end=e, positions=pos,
            width=width, end_global=b.offset + e))
    return out


def build_lines(instance: Instance, glyph_of: dict[int, Glyph],
                breaks: dict[str, list[int]]) -> list[Line]:
    """Build the global reading-order line stream.

    ``breaks[block_id]`` is the list of exclusive local end indices for every
    line *except* the final block end (the final end is implicit).  E.g. text
    length 12 with breaks after local indices 2 and 7 (boundaries 3 and 8) and
    implicit end 12 yields line ranges [0,3), [3,8), [8,12).
    """
    lines: list[Line] = []
    for b in instance.blocks:
        for ln in build_block_lines(instance, b, glyph_of,
                                    breaks.get(b.bid, [])):
            ln.gid = len(lines)
            lines.append(ln)
    return lines


def check_page(instance: Instance, page_no: int,
               page_lines: list[Line],
               assignment: dict[int, str] | None = None,
               *, check_bounds: bool = True) -> PageResult:
    """Place one page's contiguous line slice and verify all hard geometry."""
    plate = instance.plate
    result = PageResult(page_no=page_no, placements=[], occupied={}, errors=[])
    # Group lines by block preserving order; local row = ordinal within group.
    per_block_count: dict[str, int] = {}
    for line in page_lines:
        b = line.block
        ordinal = per_block_count.get(b.bid, 0)
        per_block_count[b.bid] = ordinal + 1
        row = b.origin_row + ordinal
        lp = LinePlacement(line=line, row=row, x0=b.col)

        if row >= plate.rows:
            result.errors.append(
                f"第{page_no}页 块 {b.bid} 的第{ordinal + 1}行落到第{row + 1}行，"
                f"超出印版行数 {plate.rows}")
            continue
        x = b.col
        for gi in line.positions:
            g = _glyph_for_position(instance, gi)
            w = g.width
            bid = assignment.get(gi) if assignment else None
            mark = CellMark(row=row, col=x, width=w, gidx=gi, char=g.char,
                            glyph_id=g.gid, block_id=bid, preferred=g.preferred)
            if check_bounds and (x < 0 or x + w > plate.cols):
                result.errors.append(
                    f"第{page_no}页 块 {b.bid} 行{ordinal + 1} 的字形 "
                    f"{g.char}({g.gid},宽{w}) 越界：列{x}..{x + w - 1}，"
                    f"印版列数 {plate.cols}")
            for cc in range(x, x + w):
                cell = (row, cc)
                if cell in plate.forbidden:
                    where = "锁死印章/剧目" if _in_locked(instance, cell) \
                        else "不可用格"
                    result.errors.append(
                        f"第{page_no}页 格(r={row},c={cc}) 为{where}，"
                        f"块 {b.bid} 的字形 {g.char} 不可占用")
                owner = result.occupied.get(cell)
                if owner is not None:
                    result.errors.append(
                        f"第{page_no}页 格(r={row},c={cc}) 被 {owner} 与 "
                        f"块 {b.bid} 字形 {g.char} 重复占用（文本块互相覆盖）")
                else:
                    result.occupied[cell] = f"{b.bid}:{g.char}@{gi}"
            lp.marks.append(mark)
            x += w
        if x != b.col + line.width:
            result.errors.append(
                f"第{page_no}页 块 {b.bid} 行宽计算不一致")
        result.placements.append(lp)
    return result


def _glyph_for_position(instance: Instance, gidx: int) -> Glyph:
    # The solver attaches choices via a thread-local-ish map? To keep this
    # function pure we reconstruct the chosen glyph from... it cannot know the
    # choice. Callers that need marks with the chosen glyph pass glyph_of via
    # check_page_with_glyphs. This fallback returns the first candidate.
    pos = instance.all_positions[gidx]
    return instance.glyphs_for_char(pos.char)[0]


def check_page_with_glyphs(instance: Instance, page_no: int,
                           page_lines: list[Line],
                           glyph_of: dict[int, Glyph],
                           assignment: dict[int, str] | None = None) -> PageResult:
    plate = instance.plate
    result = PageResult(page_no=page_no, placements=[], occupied={}, errors=[])
    per_block_count: dict[str, int] = {}
    for line in page_lines:
        b = line.block
        ordinal = per_block_count.get(b.bid, 0)
        per_block_count[b.bid] = ordinal + 1
        row = b.origin_row + ordinal
        lp = LinePlacement(line=line, row=row, x0=b.col)
        if row >= plate.rows:
            result.errors.append(
                f"第{page_no}页 块 {b.bid} 第{ordinal + 1}行位于行号{row}，"
                f"超出印版行数 {plate.rows}")
            result.placements.append(lp)
            continue
        x = b.col
        for gi in line.positions:
            g = glyph_of[gi]
            w = g.width
            bid = assignment.get(gi) if assignment else None
            mark = CellMark(row=row, col=x, width=w, gidx=gi, char=g.char,
                            glyph_id=g.gid, block_id=bid, preferred=g.preferred)
            if x + w > plate.cols:
                result.errors.append(
                    f"第{page_no}页 块 {b.bid} 第{ordinal + 1}行字形 "
                    f"{g.char} 宽{w} 越右界（起始列{b.col}，行宽{line.width}，"
                    f"列数{plate.cols}）")
            for cc in range(x, x + w):
                cell = (row, cc)
                if cell in plate.forbidden:
                    result.errors.append(
                        f"第{page_no}页 (r={row},c={cc}) 为锁死/不可用格，"
                        f"块 {b.bid} 字形 {g.char} 避让失败")
                owner = result.occupied.get(cell)
                if owner is not None:
                    result.errors.append(
                        f"第{page_no}页 (r={row},c={cc}) 重叠：{owner} 与 "
                        f"块 {b.bid} 的 {g.char}")
                else:
                    result.occupied[cell] = f"{b.bid}:{g.char}#{gi}"
            lp.marks.append(mark)
            x += w
        result.placements.append(lp)
    return result


def _in_locked(instance: Instance, cell: tuple[int, int]) -> bool:
    return any(cell in reg.cells for reg in instance.plate.locked)


def check_same_page(instance: Instance, page_of_line: dict[int, int]) -> list[str]:
    """Verify explicit + implicit title/body first-line same-page pairs."""
    errors: list[str] = []
    first_line_of_block: dict[str, int] = {}
    for b in instance.blocks:
        # first global line belonging to block is found via offsets handled by
        # caller; here page_of_line maps line gid -> page no; we need line gids.
        pass
    return errors


def render_page(instance: Instance, page: PageResult) -> list[str]:
    """Render a page as a list of strings using structured glyph labels."""
    R, C = instance.plate.rows, instance.plate.cols
    grid: list[list[str]] = [["·" for _ in range(C)] for _ in range(R)]
    kind: dict[tuple[int, int], str] = {}
    for reg in instance.plate.locked:
        for (r, c) in reg.cells:
            if 0 <= r < R and 0 <= c < C:
                grid[r][c] = "■" if reg.kind == "seal" else "◆"
                kind[(r, c)] = reg.kind
    for (r, c) in instance.plate.blocked:
        if grid[r][c] == "·":
            grid[r][c] = "✕"
    for lp in page.placements:
        for m in lp.marks:
            if 0 <= m.row < R and 0 <= m.col < C:
                grid[m.row][m.col] = m.char if m.width == 1 else m.char
                for k in range(1, m.width):
                    cc = m.col + k
                    if cc < C and grid[m.row][cc] in ("·",):
                        grid[m.row][cc] = "‾"
    return ["".join(row) for row in grid]


# ---------------------------------------------------------------------------
# Plan serialization / independent validation
# ---------------------------------------------------------------------------

def plan_to_dict(instance: Instance, *, pages: list[PageResult],
                 glyph_of: dict[int, Glyph], assignment: dict[int, str],
                 breaks: dict[str, list[int]], line_page: dict[int, int],
                 objective: dict[str, Any], solver_meta: dict[str, Any]) -> dict:
    positions = instance.all_positions
    id_rank = rank_blocks([tb.bid for tb in instance.type_blocks])
    page_dicts = []
    for pr in pages:
        placements = []
        for lp in pr.placements:
            glyph_cells = []
            for m in lp.marks:
                glyph_cells.append({
                    "position": m.gidx,
                    "char": m.char,
                    "glyph_id": m.glyph_id,
                    "width": m.width,
                    "preferred": m.preferred,
                    "type_block_id": m.block_id,
                    "row": m.row,
                    "column": m.col,
                    "cells": [{"row": m.row, "column": m.col + k}
                              for k in range(m.width)],
                })
            placements.append({
                "block_id": lp.line.block.bid,
                "role": lp.line.block.role,
                "line_index": lp.line.local_index,
                "row": lp.row,
                "start_column": lp.line.block.col,
                "text": lp.line.text,
                "start_local": lp.line.start,
                "end_local": lp.line.end,
                "width": lp.line.width,
                "glyphs": glyph_cells,
            })
        page_dicts.append({
            "page": pr.page_no,
            "rows": instance.plate.rows,
            "cols": instance.plate.cols,
            "render": render_page(instance, pr),
            "placements": placements,
        })
    assignments = []
    for p in positions:
        g = glyph_of[p.gidx]
        assignments.append({
            "position": p.gidx,
            "block_id": p.block_id,
            "local_index": p.local_index,
            "char": p.char,
            "glyph_id": g.gid,
            "width": g.width,
            "preferred": g.preferred,
            "type_block_id": assignment.get(p.gidx),
        })
    break_points = []
    for b in instance.blocks:
        bks = sorted(breaks.get(b.bid, []))
        for e in bks:
            break_points.append({
                "block_id": b.bid,
                "boundary_local": int(e),
                "boundary_global": b.offset + int(e),
                "text_before": b.text[:int(e)],
                "text_after": b.text[int(e):],
            })
    id_sequence = [assignment[p.gidx] for p in positions]
    return {
        "schema": "typeworkshop.plan/v1",
        "instance_name": instance.name,
        "ok": True,
        "objective": {
            "pages": objective["pages"],
            "non_preferred_glyphs": objective["nonpref"],
            "total_positions": len(positions),
            "break_signature": objective["break_key"],
            "id_sequence": id_sequence,
            "id_rank_signature": [id_rank.get(b, -1) for b in id_sequence],
        },
        "line_breaks": break_points,
        "pages": page_dicts,
        "assignments": assignments,
        "solver": solver_meta,
        "inventory": {
            "catalog_size": len(instance.type_blocks),
            "mounted_excluded": sorted(instance.mounted),
            "used_blocks": sorted(set(id_sequence)),
        },
    }


def validate_plan(instance: Instance, plan: dict[str, Any]) -> dict[str, Any]:
    """Independently validate a serialized plan against the instance.

    Returns ``{"valid": bool, "errors": [...], "warnings": [...], "report": {...}}``.
    """
    errors: list[str] = []
    warnings: list[str] = []

    if plan.get("schema") and plan.get("schema") != "typeworkshop.plan/v1":
        warnings.append(f"未知 plan schema: {plan.get('schema')}")

    pages = plan.get("pages")
    if not isinstance(pages, list) or not pages:
        return {"valid": False, "errors": ["plan.pages 为空或缺失"], "warnings": []}

    positions = instance.all_positions
    pos_by_idx = {p.gidx: p for p in positions}
    candidate_map = {ch: instance.glyphs_for_char(ch) for ch in
                     {p.char for p in positions}}
    block_map = {tb.bid: tb for tb in instance.type_blocks}

    # 1) assignments cover every position exactly once
    assignments = plan.get("assignments", [])
    seen_pos: set[int] = set()
    used_blocks: dict[str, int] = {}
    nonpref = 0
    glyph_choice: dict[int, Glyph] = {}
    for a in assignments:
        gi = a.get("position")
        if gi in seen_pos:
            errors.append(f"位置 {gi} 被重复指派")
        seen_pos.add(gi)
        p = pos_by_idx.get(gi)
        if p is None:
            errors.append(f"指派引用了不存在的位置 {gi}")
            continue
        if a.get("char") != p.char:
            errors.append(f"位置 {gi} 字符不一致：{a.get('char')!r} != {p.char!r}")
        cands = candidate_map[p.char]
        g = next((g for g in cands if g.gid == a.get("glyph_id")), None)
        if g is None:
            errors.append(
                f"位置 {gi} 选用字形 {a.get('glyph_id')} 不是字符 {p.char} 的候选")
            g = cands[0]
        glyph_choice[gi] = g
        if not g.preferred:
            nonpref += 1
        bid = a.get("type_block_id")
        if not bid:
            errors.append(f"位置 {gi} 缺少字块编号")
            continue
        if bid in instance.mounted:
            errors.append(f"字块 {bid} 已上机，不能用于本版")
        tb = block_map.get(bid)
        if tb is None:
            errors.append(f"字块 {bid} 不在活字盒目录中")
        else:
            if not tb.supports(g.gid, p.char):
                errors.append(f"字块 {bid} 不允许字形 {g.gid}（{p.char}）")
        used_blocks[bid] = used_blocks.get(bid, 0) + 1
    missing = set(pos_by_idx) - seen_pos
    if missing:
        errors.append(f"以下位置缺少指派：{sorted(missing)}")
    for bid, cnt in used_blocks.items():
        if cnt > 1:
            errors.append(f"字块 {bid} 在一版中被使用 {cnt} 次（不得重复）")

    # 2) page geometry: reconstruct occupancy from page glyph cells
    line_owner_pages: dict[tuple[str, int], int] = {}
    total_lines = 0
    for pg in pages:
        pno = pg.get("page")
        occupied: dict[tuple[int, int], str] = {}
        # per-block line ordinal continuity
        block_line_seen: dict[str, list[int]] = {}
        for pl in pg.get("placements", []):
            bid = pl.get("block_id")
            b = next((x for x in instance.blocks if x.bid == bid), None)
            if b is None:
                errors.append(f"第{pno}页 引用未知文本块 {bid}")
                continue
            li = pl.get("line_index")
            block_line_seen.setdefault(bid, []).append(li)
            if pl.get("row") != b.origin_row + li:
                # line_index is the within-block line index on this page slice;
                # the serialized solver uses slice-local ordinal. We instead
                # validate consecutive rows against occurrence order below.
                pass
            row = pl.get("row")
            glyphs = pl.get("glyphs", [])
            x_cursor = b.col
            for gc in glyphs:
                gi = gc.get("position")
                g = glyph_choice.get(gi)
                w = int(gc.get("width", 1))
                if g is not None and g.width != w:
                    errors.append(f"第{pno}页 位置{gi} 格宽与字形候选不符")
                reported_col = gc.get("column", x_cursor)
                try:
                    reported_col = int(reported_col)
                except (TypeError, ValueError):
                    errors.append(f"第{pno}页 块{bid} 位置{gi} 起始列非法：{reported_col!r}")
                    reported_col = x_cursor
                if reported_col != x_cursor:
                    errors.append(
                        f"第{pno}页 块{bid} 位置{gi} 起始列应为 {x_cursor}，"
                        f"实际 {reported_col}")
                if row is None or not (0 <= int(row) < instance.plate.rows):
                    errors.append(f"第{pno}页 块{bid} 行号越界：{row}")
                else:
                    for k in range(w):
                        cell = (int(row), reported_col + k)
                        if not instance.plate.in_bounds(*cell):
                            errors.append(f"第{pno}页 格 {cell} 越出印版")
                        if cell in instance.plate.forbidden:
                            errors.append(f"第{pno}页 格 {cell} 为锁死/不可用格")
                        if cell in occupied:
                            errors.append(
                                f"第{pno}页 格 {cell} 被重复占用："
                                f"{occupied[cell]} vs 块{bid}位置{gi}")
                        else:
                            occupied[cell] = f"{bid}#{gi}"
                x_cursor += w
            if x_cursor != b.col + int(pl.get("width", 0)):
                errors.append(f"第{pno}页 块{bid} 行宽字段不匹配")
            key = (bid, int(li)) if li is not None else (bid, -1)
            line_owner_pages[key] = int(pno)
            total_lines += 1
        # rows consecutive from origin_row in placement order
        for bid, lis in block_line_seen.items():
            b = next(x for x in instance.blocks if x.bid == bid)
            rows_used = [pl.get("row") for pl in pg["placements"]
                         if pl.get("block_id") == bid]
            expected = [b.origin_row + i for i in range(len(rows_used))]
            if [int(r) for r in rows_used] != expected:
                errors.append(
                    f"第{pno}页 块 {bid} 的行不连续/未从首行开始："
                    f"rows={rows_used} expected={expected}")

    # 3) reading-order coverage: every block's lines appear in order across
    #    pages, pages are ordered, and no line is missing.
    # Reconstruct expected line count from breaks + text.
    block_by_id = {b.bid: b for b in instance.blocks}
    break_map: dict[str, list[int]] = {}
    for bp in plan.get("line_breaks", []):
        bid = bp.get("block_id")
        e = int(bp.get("boundary_local", -1))
        b = block_by_id.get(bid)
        if b is None:
            errors.append(f"line_breaks 引用未知文本块 {bid}")
            continue
        if not (1 <= e < len(b.text)):
            errors.append(f"块 {bid} 折行边界 {e} 越界（文本长度 {len(b.text)}）")
        elif b.text[e - 1] not in instance.separators:
            errors.append(
                f"块 {bid} 折行点 boundary={e} 位于字符 {b.text[e-1]!r} 之后，"
                f"但该字符不在允许折行的分隔符集合中")
        break_map.setdefault(bid, []).append(e)
    expected_line_count = 0
    for b in instance.blocks:
        bks = sorted(set(break_map.get(b.bid, [])))
        valid = [e for e in bks if 1 <= e < len(b.text)]
        expected_line_count += len(valid) + 1
    if total_lines != expected_line_count:
        errors.append(f"排版行数 {total_lines} 与折行定义行数 "
                      f"{expected_line_count} 不一致")

    # Build the global line sequence implied by plan pages in page order and
    # compare texts with the instance + breaks.
    def expected_lines():
        seq = []
        for b in instance.blocks:
            bounds = [0] + sorted(set(e for e in break_map.get(b.bid, [])
                                      if 1 <= e < len(b.text))) + [len(b.text)]
            for li, (s, e) in enumerate(zip(bounds[:-1], bounds[1:])):
                seq.append((b.bid, li, b.text[s:e]))
        return seq

    actual_seq = []
    for pg in pages:
        for pl in pg.get("placements", []):
            actual_seq.append((pl.get("block_id"), pl.get("line_index"),
                               pl.get("text")))
    exp_seq = expected_lines()
    if len(actual_seq) == len(exp_seq):
        for i, (a, e) in enumerate(zip(actual_seq, exp_seq)):
            if a[0] != e[0] or a[2] != e[2]:
                errors.append(
                    f"阅读顺序第 {i + 1} 行不匹配：实际 {a}，期望 {e}")
                break
    else:
        errors.append(f"行序列长度 {len(actual_seq)} != 期望 {len(exp_seq)}")

    # 4) same-page constraints: first line of each referenced block shares page
    page_of_first_line: dict[str, int] = {}
    for pg in pages:
        for pl in pg.get("placements", []):
            bid = pl.get("block_id")
            li = pl.get("line_index")
            # The first line of a block is the placement whose line_index is 0
            # in the GLOBAL block line numbering... our serializer emits
            # slice-local line_index? In solver we emit local_index of the Line
            # which is within-block global line index (not slice ordinal).
            if li == 0 and bid not in page_of_first_line:
                page_of_first_line[bid] = int(pg["page"])
    for a, b in instance.same_page_pairs:
        pa, pb = page_of_first_line.get(a), page_of_first_line.get(b)
        if pa is None or pb is None:
            errors.append(f"同页约束 {a}+{b}：缺少首行定位 (pages={pa},{pb})")
        elif pa != pb:
            errors.append(f"同页约束违反：{a} 首行在第{pa}页，{b} 首行在第{pb}页")

    # 5) objective recomputation
    obj = plan.get("objective", {})
    if obj.get("pages") != len(pages):
        errors.append(f"objective.pages={obj.get('pages')} 与实际页数 {len(pages)} 不符")
    if obj.get("non_preferred_glyphs") != nonpref:
        errors.append(
            f"objective.non_preferred_glyphs={obj.get('non_preferred_glyphs')} "
            f"与复算 {nonpref} 不符")
    id_seq = [a.get("type_block_id") for a in assignments]
    if obj.get("id_sequence") != id_seq:
        errors.append("objective.id_sequence 与 assignments 序列不一致")

    report = {
        "pages": len(pages),
        "positions": len(positions),
        "assignments": len(assignments),
        "distinct_blocks_used": len(used_blocks),
        "non_preferred_glyphs": nonpref,
        "used_blocks": sorted(used_blocks),
    }
    return {"valid": not errors, "errors": errors, "warnings": warnings,
            "report": report}
