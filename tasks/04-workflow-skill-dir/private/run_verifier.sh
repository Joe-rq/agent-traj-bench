#!/usr/bin/env bash
# 在 workspace 的临时副本里还原测试、注入隐藏测试并运行。不修改原 workspace。
# 退出码：0 = 通过；1 = 测试失败/数量不符；2 = 用法或目录错误；3 = 环境/依赖准备失败。
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
WS="${1:-$HERE/../public}"
META="$HERE/../meta.json"
[ -f "$META" ] || { echo "missing meta.json: $META" >&2; exit 2; }
PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || PY=python
# 父进程若由 `uv run` 启动，会留下 UV=<uv 二进制路径>；沿用它，避免 PATH 里
# 另一个 uv 版本的离线缓存不一致（04 的 --offline 依赖最敏感）。
UV_BIN="${UV:-uv}"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
cp -R "$WS/." "$TMP/"

check_expect() {
  "$PY" - "$META" "$1" "$2" <<'PY'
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
if expect.get("runner") == "pytest":
  matches = re.findall(r"(\d+) passed(?:, (\d+) deselected)?", log)
  if not matches:
    print("✗ 认不出 pytest 摘要", file=sys.stderr)
    sys.exit(1)
  passed, deselected = matches[-1]
  passed, deselected = int(passed), int(deselected or 0)
  if passed != expect.get("passed") or deselected != expect.get("deselected", 0):
    print(f"✗ {section}: 期望 {expect}，实际 passed={passed} deselected={deselected}", file=sys.stderr)
    sys.exit(1)
else:
  print(f"✗ 未知 runner: {expect.get('runner')}", file=sys.stderr)
  sys.exit(1)
print(f"✓ {section}: {expect}")
PY
}

# 拒绝工作区新增的评分器影子文件（在还原 test_paths 之后、注入 hidden 之前执行）。
# pristine public 已有的同名文件（如 backend/pyproject.toml、既有 __init__.py）放行。
guard_shadow() {
  "$PY" - "$TMP" "$HERE/../public" <<'PY'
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
"$PY" - "$META" > "$TMP/.test_paths" <<'PY'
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

mkdir -p "$TMP/backend/tests"
cp "$HERE/hidden/conftest.py" "$TMP/backend/tests/conftest.py"
cp "$HERE/hidden/test_hidden_skill_dir.py" "$TMP/backend/tests/test_hidden_skill_dir.py"
cd "$TMP/backend" || exit 3
unset PYTHONPATH

UV_ARGS=(--no-project --python 3.11 --offline
  --with pytest==9.0.2
  --with pytest-asyncio==1.3.0
  --with pyyaml==6.0.3
  --with filelock==3.20.3
  --with pydantic==2.12.5
  --with simpleeval==1.0.3)

# 环境准备单独判：装不起来就 exit 3，不能算成题目失败。
if ! timeout 120 "$UV_BIN" run "${UV_ARGS[@]}" python -c \
  "import pytest, pytest_asyncio, yaml, filelock, pydantic, simpleeval" >/dev/null 2>&1; then
  echo "SETUP FAILED: uv 离线依赖不可用（先在评分环境热一次缓存）" >&2
  exit 3
fi

run_tests() {
  timeout 600 "$UV_BIN" run "${UV_ARGS[@]}" python -P -m pytest "$@" \
    -c "$TMP/backend/pyproject.toml" --confcutdir=tests -o addopts="" -q -p no:warnings
}

# 1) 目标行为
LOG_H="$TMP/.hidden.log"
set +e
run_tests tests/test_hidden_skill_dir.py >"$LOG_H" 2>&1
rc=$?
set -e
cat "$LOG_H"
[ $rc -ne 0 ] && exit $rc
check_expect hidden "$LOG_H" || exit 1

# 2) 相邻回归（技能节点 / LLM 节点）
LOG_R="$TMP/.regression.log"
set +e
run_tests tests/test_workflow_skill_node.py tests/test_llm_node_skill.py >"$LOG_R" 2>&1
rc=$?
set -e
cat "$LOG_R"
[ $rc -ne 0 ] && exit $rc
check_expect regression "$LOG_R" || exit 1

exit 0
