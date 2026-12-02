#!/usr/bin/env python3
"""小字盒可复跑穷举入口。

直接运行：  python3 /workspace/exhaustive.py
会对 examples/small_box.json 执行完整枚举（字形 × 折行 × 分页 × 字块匹配），
打印最优键与枚举统计，并校验是否复现文档记载的标准答案。
"""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from typeworkshop.schema import parse_instance  # noqa: E402
from typeworkshop.solver import exhaustive_report  # noqa: E402

FIXTURE = ROOT / "examples" / "small_box.json"
EXPECTED = {"pages": 1, "non_preferred_glyphs": 1,
            "break_signature": [2, 5, 9, 12, 16],
            "id_rank_signature": [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15]}


def main() -> int:
    raw = json.loads(FIXTURE.read_text(encoding="utf-8"))
    report = exhaustive_report(parse_instance(raw))
    out = ROOT / "state" / "exhaust_report.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"ok": report["ok"], "elapsed_ms": report.get("elapsed_ms"),
                      "optimal_key": report.get("optimal_key"),
                      "stats": report.get("stats"),
                      "report_written": str(out)}, ensure_ascii=False, indent=2))
    if not report["ok"]:
        print(f"穷举结论：无解 {report.get('reason_code')}", file=sys.stderr)
        return 2
    key = report["optimal_key"]
    mismatch = {k: (key.get(k), v) for k, v in EXPECTED.items()
                if key.get(k) != v}
    if mismatch:
        print(f"与记载标准答案不一致：{mismatch}", file=sys.stderr)
        return 3
    print("\n复跑校验通过：小字盒最优键与 README 记载完全一致。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
