"""Command line interface: ``python -m typeworkshop <command>``."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from . import NoSolution
from .schema import parse_instance
from .solver import solve, exhaustive_report
from .layout import validate_plan


def _load_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _dump(obj, out: str | None):
    text = json.dumps(obj, ensure_ascii=False, indent=2)
    if out:
        Path(out).write_text(text + "\n", encoding="utf-8")
        print(f"written -> {out}", file=sys.stderr)
    else:
        print(text)


def cmd_solve(args) -> int:
    raw = _load_json(args.input)
    inst = parse_instance(raw)
    try:
        plan = solve(inst, exhaustive=args.exhaustive,
                     time_limit_ms=args.time_limit, max_nodes=args.max_nodes)
    except NoSolution as e:
        _dump(e.to_dict(), args.out)
        print(f"无解 [{e.code}]: {e}", file=sys.stderr)
        return 2 if args.strict else 0
    _dump(plan, args.out)
    obj = plan["objective"]
    print(f"pages={obj['pages']} non_preferred={obj['non_preferred_glyphs']} "
          f"engine={plan['solver'].get('engine')} optimal="
          f"{plan['solver'].get('optimal')}", file=sys.stderr)
    return 0


def cmd_exhaust(args) -> int:
    raw = _load_json(args.input)
    inst = parse_instance(raw)
    report = exhaustive_report(inst)
    _dump(report, args.out)
    if report.get("ok"):
        k = report["optimal_key"]
        print(f"EXHAUSTIVE OK: elapsed={report['elapsed_ms']}ms "
              f"feasible={report['stats']['feasible']} "
              f"glyph_configs={report['stats']['glyph_configs']} "
              f"break_configs={report['stats']['break_configs']} "
              f"partitions={report['stats']['partitions']}", file=sys.stderr)
        print(f"optimal key: pages={k['pages']} "
              f"nonpref={k['non_preferred_glyphs']} "
              f"break={k['break_signature']} "
              f"id_rank={k['id_rank_signature']}", file=sys.stderr)
        return 0
    print(f"EXHAUSTIVE NO-SOLUTION: {report.get('reason_code')}", file=sys.stderr)
    return 2


def cmd_verify(args) -> int:
    inst = parse_instance(_load_json(args.instance))
    plan = _load_json(args.plan)
    report = validate_plan(inst, plan)
    _dump(report, args.out)
    return 0 if report["valid"] else 3


def cmd_serve(args) -> int:
    from .server import main as serve_main
    argv = ["--host", args.host, "--port", str(args.port), "--db", args.db]
    return serve_main(argv)


def cmd_selftest(args) -> int:
    root = Path(__file__).resolve().parent.parent
    tests = root / "tests"
    pythonpath = str(root) + os.pathsep + os.environ.get("PYTHONPATH", "")
    env = dict(os.environ, PYTHONPATH=pythonpath)
    proc = subprocess.run([sys.executable, "-m", "unittest", "discover",
                           "-s", str(tests), "-v"], cwd=str(root), env=env)
    return proc.returncode


def cmd_demo(args) -> int:
    root = Path(__file__).resolve().parent.parent
    fixture = root / "examples" / "small_box.json"
    print(f"== 小字盒穷举复跑: {fixture} ==", file=sys.stderr)
    raw = _load_json(str(fixture))
    inst = parse_instance(raw)
    report = exhaustive_report(inst)
    out = root / "state" / "small_box.plan.json"
    out.parent.mkdir(exist_ok=True)
    _dump(report["plan"], str(out))
    if not report.get("ok"):
        print("demo fixture unexpectedly unsolvable", file=sys.stderr)
        return 1
    k = report["optimal_key"]
    print(json.dumps({"optimal_key": k,
                      "stats": report["stats"],
                      "plan_written": str(out)}, ensure_ascii=False, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m typeworkshop",
                              description="书院数字工房木活字排印系统")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("solve", help="求解一个实例 JSON")
    ps.add_argument("input")
    ps.add_argument("--out")
    ps.add_argument("--exhaustive", action="store_true")
    ps.add_argument("--time-limit", type=int, default=15000)
    ps.add_argument("--max-nodes", type=int, default=4_000_000)
    ps.add_argument("--strict", action="store_true",
                    help="无解时退出码 2")
    ps.set_defaults(func=cmd_solve)

    pe = sub.add_parser("exhaust", help="小字盒全枚举穷举复跑")
    pe.add_argument("input")
    pe.add_argument("--out")
    pe.set_defaults(func=cmd_exhaust)

    pv = sub.add_parser("verify", help="校验方案 JSON")
    pv.add_argument("instance")
    pv.add_argument("plan")
    pv.add_argument("--out")
    pv.set_defaults(func=cmd_verify)

    pd = sub.add_parser("serve", help="启动 HTTP 服务")
    pd.add_argument("--host", default="0.0.0.0")
    pd.add_argument("--port", type=int,
                    default=int(os.environ.get("PORT") or 8000))
    pd.add_argument("--db", default=os.environ.get(
        "TYPEWORKSHOP_DB", "/workspace/state/workshop.db"))
    pd.set_defaults(func=cmd_serve)

    pt = sub.add_parser("selftest", help="运行内置 unittest 套件")
    pt.set_defaults(func=cmd_selftest)

    pdemo = sub.add_parser("demo", help="复跑 examples/small_box.json 穷举")
    pdemo.set_defaults(func=cmd_demo)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
