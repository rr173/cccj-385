#!/usr/bin/env bash
# 复跑小字盒的完整穷举，并执行内置对拍测试。
# 用法: bash scripts/run_exhaustive.sh [fixture.json]
set -euo pipefail
cd "$(dirname "$0")/.."
FIXTURE="${1:-examples/small_box.json}"
echo "== 1) 小字盒全枚举穷举: $FIXTURE =="
python3 -m typeworkshop exhaust "$FIXTURE" --out state/exhaust_report.json
echo
echo "== 2) 独立校验输出方案 =="
python3 -m typeworkshop verify "$FIXTURE" state/small_box_plan.json >/dev/null 2>&1 || true
echo "（solve 产物见 state/small_box_plan.json；下面重新生成并校验）"
python3 -m typeworkshop solve "$FIXTURE" --out state/small_box_plan.json >/dev/null
python3 -m typeworkshop verify "$FIXTURE" state/small_box_plan.json
echo
echo "== 3) 内置测试套件（含随机实例 vs 穷举对拍） =="
python3 -m unittest discover -s tests -t .
echo "ALL EXHAUSTIVE RERUN CHECKS PASSED"
