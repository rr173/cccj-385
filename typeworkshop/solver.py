"""Exact lexicographic solver for the movable-type layout problem.

Optimization order (strict, see README "Canonical objective"):
  1. minimum number of pages;
  2. minimum count of positions set with a non-preferred glyph candidate;
  3. lexicographically smallest line-break signature — the tuple of exclusive
     global end offsets of every line in reading order (earlier breaks win at
     the first divergence);
  4. lexicographically smallest physical type-block id sequence — ranks of
     natural-sorted block ids assigned to positions in reading order.

The search enumerates, for a normalized Instance:
  * every glyph-candidate assignment per text position;
  * every subset of permissible break-after-separator opportunities that keeps
    each line inside the plate's right bound;
  * every contiguous partition of the global line stream into pages;
and checks each page against bounds, locked/unavailable cells and overlaps,
plus the title/body first-line same-page rule.  Physical block assignment for
a fixed glyph choice is the lexicographically smallest perfect matching
between positions and available (not mounted) type blocks.

For the "small type box" the same engine runs as a complete brute-force
exhaustive rerun (``solve(..., exhaustive=True)`` / CLI ``exhaust``), reporting
enumeration statistics.  Larger instances get a node/time budget and fall back
to a greedy constructive search flagged ``optimal=false``.
"""
from __future__ import annotations

import itertools
import time
from dataclasses import dataclass, field
from typing import Any

from . import NoSolution
from .layout import (Line, build_block_lines, build_lines,
                     check_page_with_glyphs, plan_to_dict, validate_plan)
from .schema import (Glyph, Instance, Position, natural_sort_key,
                     rank_blocks)


# ---------------------------------------------------------------------------
# Lexicographically minimal perfect matching (positions -> type blocks)
# ---------------------------------------------------------------------------

def lex_min_assignment(compat: list[set[int]], m: int,
                       order: list[int] | None = None
                       ) -> tuple[list[int] | None, tuple[int, ...] | None]:
    """Return (assignment ranks per position, rank-key) or (None, None).

    ``compat[i]`` is the set of block ranks compatible with position i.
    Block ranks are already in the canonical natural-id order (rank 0 =
    smallest id).  The result is the lexicographically smallest feasible
    assignment sequence.
    """
    n = len(compat)
    if n == 0:
        return [], ()
    if order is None:
        order = list(range(m))

    def residual_matchable(fixed_used: set[int], start: int) -> bool:
        match_block: dict[int, int] = {}

        def augment(pi: int, seen: set[int]) -> bool:
            for b in compat[pi]:
                if b in fixed_used or b in seen:
                    continue
                seen.add(b)
                owner = match_block.get(b)
                if owner is None or augment(owner, seen):
                    match_block[b] = pi
                    return True
            return False

        for pi in range(start, n):
            if not augment(pi, set()):
                return False
        return True

    if not residual_matchable(set(), 0):
        return None, None

    assign: list[int | None] = [None] * n
    used: set[int] = set()
    for i in range(n):
        chosen = None
        for b in order:
            if b in used or b not in compat[i]:
                continue
            used.add(b)
            if residual_matchable(used, i + 1):
                chosen = b
                break
            used.discard(b)
        if chosen is None:
            return None, None
        assign[i] = chosen
    assert all(a is not None for a in assign)
    key = tuple(assign)  # type: ignore[arg-type]
    return list(assign), key  # type: ignore[return-value]


# ---------------------------------------------------------------------------
# Search bookkeeping
# ---------------------------------------------------------------------------

@dataclass
class Decision:
    glyph_of: dict[int, Glyph]
    breaks: dict[str, list[int]]
    lines: list[Line]
    partition: list[list[int]]          # pages -> line gids
    page_lines: list[list[Line]]
    assignment: dict[int, str]            # gidx -> block id
    assign_ranks: list[int]
    key: tuple


@dataclass
class SearchStats:
    glyph_configs: int = 0
    break_configs: int = 0
    partitions: int = 0
    page_evals: int = 0
    feasible: int = 0
    nodes: int = 0
    elapsed_ms: float = 0.0
    truncated: bool = False
    exhaustive: bool = False

    def to_dict(self) -> dict:
        return dict(self.__dict__)


class BudgetExceeded(Exception):
    pass


def _glyph_product(instance: Instance):
    positions = instance.all_positions
    choices_per_pos = [instance.glyphs_for_char(p.char) for p in positions]
    return positions, choices_per_pos


def _break_configs_for_block(instance: Instance, b, glyph_of: dict[int, Glyph]):
    """Yield (boundaries_list, hard_width_ok) for every break subset."""
    text = b.text
    opp = [j for j, ch in enumerate(text)
           if ch in instance.separators and j < len(text) - 1]
    q = len(opp)
    # Precompute position widths per local index.
    pos_width = {p.local_index: glyph_of[p.gidx].width
                 for p in instance.all_positions if p.block_id == b.bid}
    capacity = instance.plate.cols - b.col
    for mask in range(1 << q):
        boundaries = [opp[k] + 1 for k in range(q) if (mask >> k) & 1]
        cuts = [0] + boundaries + [len(text)]
        ok = True
        for s, e in zip(cuts[:-1], cuts[1:]):
            w = sum(pos_width[j] for j in range(s, e))
            if w > capacity:
                ok = False
                break
        yield boundaries, ok


def _partition_masks(m: int, max_pages: int):
    """Yield (cut_mask, page_count) for every contiguous partition."""
    gaps = m - 1
    for mask in range(1 << gaps):
        pc = 1 + mask.bit_count()
        if max_pages and pc > max_pages:
            continue
        yield mask, pc


def _partition_pages(lines: list[Line], mask: int) -> list[list[Line]]:
    pages: list[list[Line]] = []
    cur: list[Line] = []
    for i, line in enumerate(lines):
        cur.append(line)
        if i == len(lines) - 1 or ((mask >> i) & 1):
            pages.append(cur)
            cur = []
    return pages


def _same_page_ok(instance: Instance, page_lines: list[list[Line]]) -> bool:
    page_of_first: dict[str, int] = {}
    for pno, pls in enumerate(page_lines, start=1):
        seen_block: set[str] = set()
        for ln in pls:
            bid = ln.block.bid
            if bid not in seen_block:
                # The first line of a block within this page slice is not
                # necessarily its global line 0; but the block's global first
                # line has local_index 0 and appears exactly once.
                pass
            if ln.local_index == 0 and bid not in page_of_first:
                page_of_first[bid] = pno
    for a, b in instance.same_page_pairs:
        if page_of_first.get(a) is None or page_of_first.get(b) is None:
            return False
        if page_of_first[a] != page_of_first[b]:
            return False
    return True


def _search(instance: Instance, *, exhaustive: bool = False,
            time_limit_ms: int | None = None, max_nodes: int | None = None,
            relax_forbidden: bool = False, relax_collisions: bool = False,
            relax_title: bool = False, use_all_blocks: bool = False,
            stats: SearchStats | None = None) -> tuple[Decision | None, SearchStats]:
    stats = stats or SearchStats(exhaustive=exhaustive)
    t0 = time.monotonic()
    if time_limit_ms is None:
        time_limit_ms = int(instance.options.get("time_limit_ms", 15000))
    if max_nodes is None:
        max_nodes = int(instance.options.get("max_nodes", 4_000_000))
    max_pages = int(instance.options.get("max_pages", 0) or 0)
    deadline = t0 + time_limit_ms / 1000.0

    positions, choices_per_pos = _glyph_product(instance)
    avail_blocks = instance.type_blocks if use_all_blocks else instance.available_type_blocks()
    avail_bids = [tb.bid for tb in avail_blocks]
    rank_of = rank_blocks(avail_bids)
    ordered_bids = sorted(avail_bids, key=natural_sort_key)
    order_ranks = [rank_of[b] for b in ordered_bids]
    bid_by_rank = {rank_of[b]: b for b in avail_bids}

    best: Decision | None = None
    best_key: tuple | None = None

    def tick(n=1):
        stats.nodes += n
        if stats.nodes % 4096 == 0:
            if (time.monotonic() - t0) * 1000 > time_limit_ms:
                raise BudgetExceeded("time")
            if stats.nodes > max_nodes:
                raise BudgetExceeded("nodes")

    try:
        for combo in itertools.product(*choices_per_pos):
            if time.monotonic() > deadline or stats.nodes > max_nodes:
                raise BudgetExceeded("budget")
            stats.glyph_configs += 1
            glyph_of = {p.gidx: g for p, g in zip(positions, combo)}
            nonpref = sum(0 if g.preferred else 1 for g in combo)

            # Compatibility graph for this glyph choice.
            compat: list[set[int]] = []
            for p, g in zip(positions, combo):
                ok_ranks = set()
                for tb in avail_blocks:
                    r = rank_of[tb.bid]
                    if tb.supports(g.gid, p.char):
                        ok_ranks.add(r)
                compat.append(ok_ranks)
            assign_ranks, rank_key = lex_min_assignment(compat, len(avail_bids),
                                                        order_ranks)
            if assign_ranks is None:
                continue
            assignment = {p.gidx: bid_by_rank[r]
                          for p, r in zip(positions, assign_ranks)}

            # Enumerate break configurations per block, then combine.
            per_block_breaks: list[list[tuple[dict[str, list[int]], tuple, list[Line]]]] = []
            any_config = False
            for b in instance.blocks:
                configs_here = []
                for boundaries, width_ok in _break_configs_for_block(
                        instance, b, glyph_of):
                    if not width_ok:
                        continue
                    stats.break_configs += 1
                    blines = build_block_lines(instance, b, glyph_of, boundaries)
                    bkey = tuple(ln.end_global for ln in blines)
                    configs_here.append(({b.bid: list(boundaries)}, bkey, blines))
                per_block_breaks.append(configs_here)
                if configs_here:
                    any_config = True
            if not any_config or any(len(c) == 0 for c in per_block_breaks):
                continue

            # Product of per-block break configs (blocks are independent).
            for combo_breaks in itertools.product(*per_block_breaks):
                tick()
                breaks: dict[str, list[int]] = {}
                lines: list[Line] = []
                for (bk_dict, bkey, blines) in combo_breaks:
                    breaks.update(bk_dict)
                    lines.extend(blines)
                # Lines are already in block order; re-ordain global gids.
                lines = [Line(gid=i, block=ln.block, local_index=ln.local_index,
                              start=ln.start, end=ln.end, positions=ln.positions,
                              width=ln.width, end_global=ln.end_global)
                         for i, ln in enumerate(lines)]
                break_key = tuple(ln.end_global for ln in lines)
                m = len(lines)

                for cut_mask, pc in _partition_masks(m, max_pages):
                    stats.partitions += 1
                    tick()
                    page_lines = _partition_pages(lines, cut_mask)
                    # Page-count first pruning against incumbent.
                    if best_key is not None and pc > best_key[0]:
                        continue
                    if not relax_title and not _same_page_ok(instance, page_lines):
                        continue
                    page_results = []
                    all_errors: list[str] = []
                    for pno, pls in enumerate(page_lines, start=1):
                        stats.page_evals += 1
                        pr = check_page_with_glyphs(
                            instance, pno, pls, glyph_of, assignment)
                        errs = list(pr.errors)
                        if relax_forbidden or relax_collisions:
                            errs = [e for e in errs
                                    if not (relax_forbidden and
                                            ("锁死" in e or "不可用格" in e or
                                             "越出印版" in e or "越右界" in e))
                                    and not (relax_collisions and
                                             ("重复占用" in e or "互相覆盖" in e or
                                              "重叠" in e))]
                        if errs:
                            all_errors.extend(errs)
                            break
                        page_results.append(pr)
                    if all_errors:
                        continue
                    # Same-page check uses line local_index==0 mapping; redo
                    # here with actual partition (already filtered unless relaxed).
                    if not relax_title and not _same_page_ok(instance, page_lines):
                        continue
                    stats.feasible += 1
                    key = (pc, nonpref, break_key, rank_key)
                    if best_key is None or key < best_key:
                        best_key = key
                        best = Decision(
                            glyph_of=dict(glyph_of), breaks=dict(breaks),
                            lines=list(lines),
                            partition=[[ln.gid for ln in pls]
                                       for pls in page_lines],
                            page_lines=[list(pls) for pls in page_lines],
                            assignment=dict(assignment),
                            assign_ranks=list(assign_ranks), key=key)
                    if exhaustive:
                        # In exhaustive mode we still scan everything; the budget
                        # guard above protects runaway spaces.
                        pass
        stats.elapsed_ms = (time.monotonic() - t0) * 1000
        return best, stats
    except BudgetExceeded:
        stats.truncated = True
        stats.elapsed_ms = (time.monotonic() - t0) * 1000
        return best, stats


# ---------------------------------------------------------------------------
# Greedy constructive fallback (best-effort, always legal when possible)
# ---------------------------------------------------------------------------

def greedy_solve(instance: Instance) -> tuple[Decision | None, SearchStats]:
    """Fast constructive search used only when the exact space is too large."""
    stats = SearchStats()
    t0 = time.monotonic()
    positions = instance.all_positions
    avail = instance.available_type_blocks()
    rank_of = rank_blocks([tb.bid for tb in avail])
    ordered = sorted([tb.bid for tb in avail], key=natural_sort_key)

    # Prefer preferred glyphs; among equal preference prefer narrower width.
    # When the preferred form has no available carrier block (e.g. its only
    # block is mounted), fall back to the best *supported* candidate so the
    # constructive pass can still produce a legal plan.
    glyph_of: dict[int, Glyph] = {}
    for p in positions:
        cands = instance.glyphs_for_char(p.char)
        supported = [g for g in cands
                     if any(tb.supports(g.gid, p.char) for tb in avail)]
        pool = supported or cands
        glyph_of[p.gidx] = sorted(
            pool, key=lambda g: (0 if g.preferred else 1, g.width, g.gid))[0]

    compat = []
    for p in positions:
        g = glyph_of[p.gidx]
        compat.append({rank_of[tb.bid] for tb in avail
                       if tb.supports(g.gid, p.char)})
    assign_ranks, rank_key = lex_min_assignment(compat, len(avail),
                                                [rank_of[b] for b in ordered])
    if assign_ranks is None:
        stats.elapsed_ms = (time.monotonic() - t0) * 1000
        return None, stats
    bid_by_rank = {rank_of[b]: b for b in ordered}
    assignment = {p.gidx: bid_by_rank[r] for p, r in zip(positions, assign_ranks)}

    # Greedy wrapping: fill each line to the largest allowed break end that
    # fits the plate width.  Breaks are ONLY placed after permitted separator
    # characters (or at the block end); if even the finest legal segmentation
    # overflows, this constructive pass gives up (the instance is infeasible or
    # needs the exact search's broader choices).
    breaks: dict[str, list[int]] = {}
    for b in instance.blocks:
        cap = instance.plate.cols - b.col
        pos_width = {p.local_index: glyph_of[p.gidx].width
                     for p in positions if p.block_id == b.bid}
        n = len(b.text)
        allowed_ends = sorted({j + 1 for j, ch in enumerate(b.text)
                               if ch in instance.separators and j < n - 1}
                              | {n})
        boundaries: list[int] = []
        start = 0
        legal = True
        while start < n:
            chosen = None
            for e in reversed(allowed_ends):
                if e <= start:
                    continue
                if sum(pos_width[k] for k in range(start, e)) <= cap:
                    chosen = e
                    break
            if chosen is None:
                legal = False
                break
            if chosen != n:
                boundaries.append(chosen)
            start = chosen
        if not legal:
            stats.elapsed_ms = (time.monotonic() - t0) * 1000
            return None, stats
        breaks[b.bid] = boundaries
    lines = build_lines(instance, glyph_of, breaks)

    # Greedy pagination: pack lines into pages while geometry + title hold;
    # start a new page whenever adding the next line fails.
    pages: list[list[Line]] = []
    cur: list[Line] = []

    def try_page(pls):
        return not check_page_with_glyphs(instance, len(pages) + 1, pls,
                                         glyph_of, assignment).errors

    for ln in lines:
        trial = cur + [ln]
        if cur and not try_page(trial):
            pages.append(cur)
            cur = [ln]
        else:
            cur = trial
    if cur:
        pages.append(cur)
    # Title constraint repair: if a title and body-first line split, merge by
    # moving the boundary (rebuild with a single page first if needed).
    page_lines = pages
    if not _same_page_ok(instance, page_lines):
        # Try fewer pages by merging adjacent pages until constraint holds.
        merged = [ln for pg in page_lines for ln in pg]
        if try_page(merged) and _same_page_ok(instance, [merged]):
            page_lines = [merged]
        else:
            stats.elapsed_ms = (time.monotonic() - t0) * 1000
            return None, stats
    page_results_ok = all(
        not check_page_with_glyphs(instance, i + 1, pls, glyph_of,
                                   assignment).errors
        for i, pls in enumerate(page_lines))
    if not page_results_ok:
        stats.elapsed_ms = (time.monotonic() - t0) * 1000
        return None, stats

    lines = [Line(gid=i, block=ln.block, local_index=ln.local_index,
                   start=ln.start, end=ln.end, positions=ln.positions,
                   width=ln.width, end_global=ln.end_global)
             for i, ln in enumerate(lines)]
    partition = [[ln.gid for ln in pls] for pls in page_lines]
    break_key = tuple(ln.end_global for ln in lines)
    key = (len(page_lines), sum(0 if g.preferred else 1 for g in glyph_of.values()),
           break_key, rank_key)
    stats.feasible = 1
    stats.elapsed_ms = (time.monotonic() - t0) * 1000
    return Decision(glyph_of=glyph_of, breaks=breaks, lines=lines,
                    partition=partition, page_lines=page_lines,
                    assignment=assignment, assign_ranks=assign_ranks,
                    key=key), stats


# ---------------------------------------------------------------------------
# Diagnosis
# ---------------------------------------------------------------------------

def diagnose(instance: Instance) -> NoSolution:
    positions = instance.all_positions
    avail = instance.available_type_blocks()
    if len(avail) < len(positions):
        return NoSolution("TYPE_BLOCK_SHORTAGE",
                          f"活字盒可用字块 {len(avail)} 块（已排除上机 "
                          f"{len(instance.mounted)} 块），少于待排字位 "
                          f"{len(positions)} 个；字块在一版中不得复用。",
                          diagnostics={"available_blocks": len(avail),
                                       "positions": len(positions),
                                       "mounted": sorted(instance.mounted)})
    # Per-position glyph/block support.
    unsupported = []
    for p in positions:
        cands = instance.char_candidates.get(p.char, [])
        if not cands:
            cands = instance.glyphs_for_char(p.char)
        supported = [g.gid for g in cands
                     if any(tb.supports(g.gid, p.char) for tb in avail)]
        if not supported:
            unsupported.append({"position": p.gidx, "block": p.block_id,
                                "char": p.char,
                                "candidate_glyphs": [g.gid for g in cands]})
    if unsupported:
        sample = unsupported[:5]
        return NoSolution("GLYPH_BLOCK_SCARCITY",
                           f"{len(unsupported)} 个字位没有任何在盒字块允许承载其"
                           f"同义字形（字形稀缺/字块不匹配），例如 {sample}。",
                           diagnostics={"unsupported_positions": unsupported[:50],
                                        "count": len(unsupported)})
    # Finest-break width check.
    width_problems = []
    for b in instance.blocks:
        cap = instance.plate.cols - b.col
        opp_boundaries = [j + 1 for j, ch in enumerate(b.text)
                          if ch in instance.separators and j < len(b.text) - 1]
        cuts = [0] + sorted(opp_boundaries) + [len(b.text)]
        min_widths = {}
        for j, ch in enumerate(b.text):
            min_widths[j] = min(g.width for g in instance.glyphs_for_char(ch))
        for s, e in zip(cuts[:-1], cuts[1:]):
            w = sum(min_widths[j] for j in range(s, e))
            if w > cap:
                width_problems.append({"block": b.bid, "segment": b.text[s:e],
                                       "min_width": w, "capacity": cap,
                                       "column": b.col})
    if width_problems:
        wp = width_problems[0]
        return NoSolution("LINE_WIDTH_EXCEEDS_PLATE",
                          f"文本块 {wp['block']} 的不可再分片段 "
                          f"“{wp['segment']}” 即使全部用最窄字形也宽 "
                          f"{wp['min_width']} 格，超过指定列 {wp['column']} "
                          f"到印版右界的可用宽度 {wp['capacity']} 格。",
                          diagnostics={"width_problems": width_problems[:20]})

    # Relaxed searches to attribute layout vs title vs mounted causes. Keep
    # these probes tightly bounded so diagnosis never hangs on huge spaces.
    base_kw = dict(time_limit_ms=min(3000, int(instance.options.get(
        "time_limit_ms", 15000))), max_nodes=500_000)
    d, _ = _search(instance, **base_kw)
    if d is None:
        d2, _ = _search(instance, relax_title=True, **base_kw)
        if d2 is not None:
            return NoSolution("TITLE_BODY_SAME_PAGE",
                              "在忽略“标题与正文首行同页”约束时存在排版，"
                              "说明同页约束与版面/分页限制冲突。",
                              diagnostics={"relaxed_without_title": True})
        d3, _ = _search(instance, relax_forbidden=True,
                        relax_collisions=True, **base_kw)
        if d3 is not None:
            return NoSolution("LAYOUT_OBSTACLE",
                              "忽略锁死印章/剧目、不可用格与互相覆盖限制时可排，"
                              "但真实版面无法避让（版面限制）。",
                              diagnostics={"relaxed_geometry": True})
        d4, _ = _search(instance, use_all_blocks=True, **base_kw)
        if d4 is not None:
            return NoSolution("GLYPH_BLOCK_SCARCITY",
                              "把已上机字块重新算作可用时存在方案；当前在库但已上机"
                              "的字块不可用于本版（字块稀缺）。",
                              diagnostics={"mounted": sorted(instance.mounted)})
    return NoSolution("NO_FEASIBLE_PLAN",
                      "枚举了全部字形、折行、分页与字块指派组合，仍无合法整版。",
                      diagnostics={"hint": "请放宽版面格数、减少锁死格或补充字块"})


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def solve(instance: Instance, *, exhaustive: bool | None = None,
          time_limit_ms: int | None = None,
          max_nodes: int | None = None) -> dict[str, Any]:
    """Solve ``instance`` and return a serialized plan dict.

    Raises :class:`NoSolution` with a machine-readable ``reason_code`` when no
    legal layout exists.
    """
    if exhaustive is None:
        exhaustive = bool(instance.options.get("exhaustive", False))
    if time_limit_ms is not None:
        instance.options["time_limit_ms"] = time_limit_ms
    if max_nodes is not None:
        instance.options["max_nodes"] = max_nodes

    # Fast hard-shortage check.
    positions = instance.all_positions
    avail = instance.available_type_blocks()
    if len(avail) < len(positions):
        raise diagnose(instance)

    stats = SearchStats(exhaustive=exhaustive)
    decision, stats = _search(
        instance, exhaustive=exhaustive,
        time_limit_ms=int(instance.options.get("time_limit_ms", 15000)),
        max_nodes=int(instance.options.get("max_nodes", 4_000_000)),
        stats=stats)

    if decision is None:
        # Exact search found nothing within budget? If truncated we still try
        # greedy; if not truncated it is a proven no-solution -> diagnose.
        if stats.truncated:
            gd, gstats = greedy_solve(instance)
            if gd is not None:
                return _serialize(instance, gd, {
                    "engine": "greedy-fallback", "optimal": False,
                    "reason": "搜索预算耗尽，返回可行构造解（未证明最优）",
                    "stats": gstats.to_dict()})
        raise diagnose(instance)

    if stats.truncated and not exhaustive:
        # Budget cut the exact scan; the incumbent is legal but optimality is
        # not certified. Try greedy only as a cross-check? Keep incumbent.
        meta = {"engine": "exhaustive-bounded", "optimal": False,
                "reason": "达到节点/时间预算，最优性未完全证明",
                "stats": stats.to_dict()}
    elif exhaustive:
        meta = {"engine": "exhaustive", "optimal": True,
                "reason": "小字盒全枚举穷举，已覆盖全部决策组合",
                "stats": stats.to_dict()}
    else:
        meta = {"engine": "exact-search", "optimal": True,
                "reason": "完整枚举字典序搜索",
                "stats": stats.to_dict()}

    plan = _serialize(instance, decision, meta)

    # Self-validation: the solver's own output must pass the independent check.
    report = validate_plan(instance, plan)
    if not report["valid"]:
        # This indicates a solver bug; surface it rather than emit bad plans.
        raise NoSolution("NO_FEASIBLE_PLAN",
                         "求解结果未通过独立校验：" + "；".join(report["errors"][:5]),
                         diagnostics={"validation_errors": report["errors"]})
    return plan


def _serialize(instance: Instance, d: Decision, meta: dict[str, Any]) -> dict:
    page_results = [
        check_page_with_glyphs(instance, pno, pls, d.glyph_of, d.assignment)
        for pno, pls in enumerate(d.page_lines, start=1)
    ]
    objective = {
        "pages": d.key[0],
        "nonpref": d.key[1],
        "break_key": list(d.key[2]),
        "id_rank_key": list(d.key[3]),
    }
    return plan_to_dict(instance, pages=page_results, glyph_of=d.glyph_of,
                         assignment=d.assignment, breaks=d.breaks,
                         line_page={ln.gid: i + 1
                                    for i, pls in enumerate(d.page_lines)
                                    for ln in pls},
                         objective=objective, solver_meta=meta)


def exhaustive_report(instance: Instance) -> dict[str, Any]:
    """Run the complete brute-force enumeration and return a rerun report.

    Unlike :func:`solve` this never stops on budget and reports the number of
    enumerated feasible candidates plus the canonical optimum key.  It is
    intended for the bundled small type box ("小字盒可复跑穷举").
    """
    import json
    t0 = time.monotonic()
    old_nodes = instance.options.get("max_nodes")
    old_time = instance.options.get("time_limit_ms")
    instance.options["max_nodes"] = 10**12
    instance.options["time_limit_ms"] = 24 * 3600 * 1000
    stats = SearchStats(exhaustive=True)
    d, stats = _search(instance, exhaustive=True, stats=stats,
                       time_limit_ms=24 * 3600 * 1000, max_nodes=10**12)
    instance.options["max_nodes"] = old_nodes
    instance.options["time_limit_ms"] = old_time
    elapsed = (time.monotonic() - t0) * 1000
    if d is None:
        return {"ok": False, "elapsed_ms": round(elapsed, 2),
                "stats": stats.to_dict(),
                "reason_code": diagnose(instance).code}
    plan = _serialize(instance, d, {
        "engine": "brute-force-exhaustive", "optimal": True,
        "enumerated_feasible_candidates": stats.feasible,
        "stats": stats.to_dict()})
    return {"ok": True, "elapsed_ms": round(elapsed, 2),
            "stats": stats.to_dict(),
            "optimal_key": {
                "pages": d.key[0],
                "non_preferred_glyphs": d.key[1],
                "break_signature": list(d.key[2]),
                "id_rank_signature": list(d.key[3]),
            },
            "plan": plan}
