#!/usr/bin/env bash
# 在 workspace 的临时副本里注入隐藏测试并运行。不修改原 workspace。
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
WS="${1:-$HERE/../public}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
cp -R "$WS/." "$TMP/"
mkdir -p "$TMP/tests"
cp "$HERE/hidden/tests/test_registration_keyword_args.py" "$TMP/tests/"
cd "$TMP"
export PYTHONPATH="$TMP/src"
UV=(uv run --no-project --python 3.11
  --with pytest --with httpx --with pyyaml --with python-dotenv --with markdown-it-py
  python -m pytest)
# 1) 目标行为
timeout 300 "${UV[@]}" tests/test_registration_keyword_args.py -q -k "not dry_run_accepts"
# 2) 登记相关既有行为回归
timeout 600 "${UV[@]}" tests/test_candidate_cli.py tests/test_identity.py \
  tests/test_design_space.py tests/test_datafields.py -q \
  -k "not boundary_reads_real_repo and not boundary_allows_ignored_file_in_repo"
