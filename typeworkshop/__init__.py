"""书院数字工房 — 模拟木活字整版排印系统.

Public modules:
    schema   : tolerant JSON -> normalized Instance + validation errors
    layout   : grid geometry, line placement, independent plan validator
    solver   : lexicographic exact solver (pages, non-preferred glyphs,
               break points, type-block id sequence)
    store    : SQLite-backed workshop state (box, impressions, receipts, events)
    service  : orchestration: solve / install / remove / reprint batches
    server   : stdlib HTTP/JSON API
    __main__ : CLI (solve / exhaust / verify / serve / selftest / demo)

The package uses only the Python standard library.
"""

__version__ = "1.0.0"

REASON_CODES = {
    "INVALID_INPUT": "输入结构或坐标非法",
    "GLYPH_SCARCITY": "字形稀缺：文本位置没有任何可用同义字形候选",
    "GLYPH_BLOCK_SCARCITY": "字形稀缺：没有任何在盒字块允许承载所需字形",
    "TYPE_BLOCK_SHORTAGE": "字块不足：可用字块数量少于待排字位",
    "LINE_WIDTH_EXCEEDS_PLATE": "版面限制：整行最小格宽超过印版可用列宽",
    "ROW_LIMIT_EXCEEDED": "版面限制：单个文本块的行数超过印版行数",
    "LAYOUT_OBSTACLE": "版面限制：锁死印章/剧目或不可用格无法避让",
    "OVERLAP_UNRESOLVED": "版面限制：文本块之间的覆盖无法通过分页/折行消解",
    "TITLE_BODY_SAME_PAGE": "版面限制：标题与正文首行无法同页",
    "SEARCH_SPACE_TOO_LARGE": "搜索空间超出穷举预算（请缩小小字盒或启用搜索模式）",
    "NO_FEASIBLE_PLAN": "不存在满足全部约束的排版",
    "BLOCK_ALREADY_MOUNTED": "字块已上机占用，不能重复确认",
    "RECEIPT_NOT_FOUND": "卸版回执不存在",
    "IMPRESSION_NOT_FOUND": "旧印张不存在",
    "SOLUTION_NOT_FOUND": "求解方案不存在",
    "CONFLICT": "状态冲突",
}


class WorkshopError(Exception):
    """Base class for expected, reportable workshop errors."""

    code = "WORKSHOP_ERROR"

    def __init__(self, message: str | None = None, *, code: str | None = None,
                 details: dict | None = None):
        super().__init__(message or REASON_CODES.get(self.code, self.code))
        if code:
            self.code = code
        self.details = details or {}

    def to_dict(self) -> dict:
        return {"ok": False, "code": self.code, "reason": str(self),
                "details": self.details}


class InstanceError(WorkshopError):
    code = "INVALID_INPUT"


class NoSolution(WorkshopError):
    code = "NO_FEASIBLE_PLAN"

    def __init__(self, code: str, reason: str, *, diagnostics: dict | None = None):
        super().__init__(reason, code=code, details=diagnostics or {})
        self.reason_code = code
        self.diagnostics = diagnostics or {}


class ConflictError(WorkshopError):
    code = "BLOCK_ALREADY_MOUNTED"
