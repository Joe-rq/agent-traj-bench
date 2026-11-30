#!/usr/bin/env bash
# 在 workspace 的临时副本里注入隐藏测试并运行。不修改原 workspace。
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
WS="${1:-$HERE/../public}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
cp -R "$WS/." "$TMP/"
cp "$HERE/hidden/src/analysis/test_shift_analysis.py" "$TMP/src/analysis/test_shift_analysis.py"
cd "$TMP"
export PYTHONPATH="$TMP"
timeout 600 uv run --no-project --python 3.12 --with numpy \
  python -m unittest src.analysis.test_shift_analysis
