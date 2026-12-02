#!/usr/bin/env bash
# 运行全部内置测试（含随机实例与穷举对拍、HTTP 并发争用）。
set -euo pipefail
cd "$(dirname "$0")/.."
exec python3 -m unittest discover -s tests -t . "$@"
