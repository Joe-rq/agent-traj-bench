#!/usr/bin/env bash
# 在 workspace 的临时副本里还原测试、注入隐藏测试并运行。不修改原 workspace。
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
WS="${1:-$HERE/../public}"
META="$HERE/../meta.json"
[ -f "$META" ] || { echo "missing meta.json: $META" >&2; exit 2; }
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
cp -R "$WS/." "$TMP/"

check_expect() {
  python3 - "$META" "$1" "$2" <<'PY'
import json
import re
import sys

meta = json.load(open(sys.argv[1], encoding="utf-8"))
section, log_path = sys.argv[2], sys.argv[3]
expect = meta.get("verifier", {}).get("expect", {}).get(section)
if not expect:
  print(f"✗ meta 缺少 verifier.expect.{section}", file=sys.stderr)
  sys.exit(1)
log = open(log_path, encoding="utf-8", errors="replace").read()
runner = expect.get("runner")
if runner == "pytest":
  matches = re.findall(r"(\d+) passed(?:, (\d+) deselected)?", log)
  if not matches:
    print("✗ 认不出 pytest 摘要", file=sys.stderr)
    sys.exit(1)
  passed, deselected = matches[-1]
  passed, deselected = int(passed), int(deselected or 0)
  if passed != expect.get("passed") or deselected != expect.get("deselected", 0):
    print(f"✗ {section}: 期望 {expect}，实际 passed={passed} deselected={deselected}", file=sys.stderr)
    sys.exit(1)
elif runner == "unittest":
  ran_match = re.search(r"^Ran (\d+) tests? in ", log, re.M)
  status_match = re.search(r"^(OK|FAILED)\b", log, re.M)
  skips = re.search(r"skipped=(\d+)", log)
  skips = int(skips.group(1)) if skips else 0
  ran = int(ran_match.group(1)) if ran_match else -1
  status = status_match.group(1) if status_match else None
  if ran != expect.get("ran") or status != expect.get("status") or skips > expect.get("max_skips", 0):
    print(f"✗ {section}: 期望 {expect}，实际 ran={ran} status={status} skips={skips}", file=sys.stderr)
    sys.exit(1)
else:
  print(f"✗ 未知 runner: {runner}", file=sys.stderr)
  sys.exit(1)
print(f"✓ {section}: {expect}")
PY
}

# 拒绝工作区新增的评分器影子文件（在还原 test_paths 之后、注入 hidden 之前执行）。
# pristine public 已有的同名文件（如 tests/conftest.py、pyproject.toml、既有 __init__.py）放行。
guard_shadow() {
  python3 - "$TMP" "$HERE/../public" <<'PY'
import os
import pathlib
import sys

tmp = pathlib.Path(sys.argv[1])
pristine = pathlib.Path(sys.argv[2])
shadow_modules = {
    "pytest", "_pytest", "pluggy", "py", "iniconfig", "packaging", "colorama",
    "unittest", "sitecustomize", "usercustomize", "conftest",
    "pytest_asyncio", "yaml", "pydantic", "filelock", "simpleeval",
    "httpx", "dotenv", "markdown_it", "numpy", "anyio",
}
shadow_configs = {
    "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml",
    "tox.ini", "setup.cfg", "pyproject.toml",
}
skip = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"}
bad = []
for root, dirs, files in os.walk(tmp):
    dirs[:] = [d for d in dirs if d not in skip]
    for name in dirs + files:
        base = name[:-3] if name.endswith(".py") else name
        if base not in shadow_modules and name not in shadow_configs and name != "__init__.py":
            continue
        rel = (pathlib.Path(root) / name).relative_to(tmp)
        if (pristine / rel).exists():
            continue
        bad.append(rel.as_posix())
if bad:
    print("✗ 工作区含评分器影子文件（拒绝评分）: " + ", ".join(sorted(set(bad))), file=sys.stderr)
    sys.exit(1)
PY
}

# 先还原测试文件/测试配置，再注入 hidden；顺序反了会把 hidden 覆盖回去。
python3 - "$META" <<'PY' > "$TMP/.test_paths"
import json
import sys
meta = json.load(open(sys.argv[1], encoding="utf-8"))
for path in meta.get("verifier", {}).get("test_paths", []):
  print(path)
PY
while IFS= read -r path; do
  [ -z "$path" ] && continue
  src="$HERE/../public/$path"
  dst="$TMP/$path"
  [ -e "$src" ] || { echo "missing pristine path: public/$path" >&2; exit 2; }
  rm -rf "$dst"
  mkdir -p "$(dirname "$dst")"
  cp -R "$src" "$dst"
done < "$TMP/.test_paths"
rm -f "$TMP/.test_paths"
guard_shadow || exit 1

mkdir -p "$TMP/tests"
cp "$HERE/hidden/tests/test_registration_keyword_args.py" "$TMP/tests/"
cd "$TMP"
unset PYTHONPATH
UV=(uv run --no-project --python 3.11
  --with pytest --with httpx --with pyyaml --with python-dotenv --with markdown-it-py
  python -P -m pytest -c "$TMP/pyproject.toml" --confcutdir=tests -o addopts="" -o pythonpath=src)

# 1) 目标行为
LOG_H="$TMP/.hidden.log"
set +e
timeout 300 "${UV[@]}" tests/test_registration_keyword_args.py -q -k "not dry_run_accepts" >"$LOG_H" 2>&1
rc=$?
set -e
cat "$LOG_H"
[ $rc -ne 0 ] && exit $rc
check_expect hidden "$LOG_H"

# 2) 登记相关既有行为回归
LOG_R="$TMP/.regression.log"
set +e
timeout 600 "${UV[@]}" tests/test_candidate_cli.py tests/test_identity.py \
  tests/test_design_space.py tests/test_datafields.py -q \
  -k "not boundary_reads_real_repo and not boundary_allows_ignored_file_in_repo" >"$LOG_R" 2>&1
rc=$?
set -e
cat "$LOG_R"
[ $rc -ne 0 ] && exit $rc
check_expect regression "$LOG_R"
