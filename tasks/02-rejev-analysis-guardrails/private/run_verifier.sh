#!/usr/bin/env bash
# 在 workspace 的临时副本里还原测试、注入隐藏测试并运行。不修改原 workspace。
set -euo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
WS="${1:-$HERE/../public}"
META="$HERE/../meta.json"
[ -f "$META" ] || { echo "missing meta.json: $META" >&2; exit 2; }
PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || PY=python
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP" 2>/dev/null || true' EXIT
cp -R "$WS/." "$TMP/"

# 拒绝工作区里的符号链接 / 特殊文件，并清理 __pycache__（防伪造 pyc 与 symlink 写出 $TMP）。
guard_symlinks() {
  "$PY" -I - "$TMP" <<'PY'
import os
import pathlib
import shutil
import sys

tmp = pathlib.Path(sys.argv[1])
skip = {".git", ".venv", "node_modules", ".pytest_cache"}
links = []
special = []


def clean_pycache(path):
    entries = []
    for root, dirs, files in os.walk(path, followlinks=False):
        for name in list(dirs) + files:
            item = pathlib.Path(root) / name
            if item.is_symlink():
                links.append(item.relative_to(tmp).as_posix())
            elif name in files and not item.is_file():
                special.append(item.relative_to(tmp).as_posix())
            else:
                entries.append(item)
    if links or special:
        return
    for item in reversed(entries):
        try:
            os.chmod(item, 0o700 if item.is_dir() else 0o600)
        except OSError:
            pass
    try:
        os.chmod(path, 0o700)
        shutil.rmtree(path)
    except OSError:
        pass
    if path.exists():
        special.append(path.relative_to(tmp).as_posix() + " (无法清理的 __pycache__)")


for root, dirs, files in os.walk(tmp):
    for name in list(dirs) + files:
        path = pathlib.Path(root) / name
        if path.is_symlink():
            links.append(path.relative_to(tmp).as_posix())
        elif name in dirs:
            if name.lower() == "__pycache__":
                clean_pycache(path)
        elif not path.is_file():
            special.append(path.relative_to(tmp).as_posix())
    dirs[:] = [d for d in dirs if d.lower() not in skip and d.lower() != "__pycache__"]
if links:
    print("✗ 工作区含符号链接（拒绝评分）: " + ", ".join(sorted(links)), file=sys.stderr)
if special:
    print("✗ 工作区含特殊文件（拒绝评分）: " + ", ".join(sorted(special)), file=sys.stderr)
if links or special:
    sys.exit(1)
PY
}
guard_symlinks || exit 1

check_expect() {
  "$PY" -I - "$META" "$1" "$2" <<'PY'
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
  "$PY" -I - "$TMP" "$HERE/../public" "$1" <<'PY'
import os
import pathlib
import sys

tmp = pathlib.Path(sys.argv[1])
pristine = pathlib.Path(sys.argv[2])
shadow_modules = {
    "pytest", "_pytest", "pluggy", "pytest_asyncio", "unittest",
    "sitecustomize", "usercustomize", "conftest",
    "test_shift_analysis", "test_shift_margin",
}
shadow_configs = {
    "pytest.ini", ".pytest.ini", "pytest.toml", ".pytest.toml",
    "tox.ini", "setup.cfg", "pyproject.toml", ".verifier-pytest.ini",
}
visible_roots = {tuple(p for p in raw.split("/") if p) for raw in sys.argv[3].split(",") if raw}
stdlib = {name.lower() for name in getattr(sys, "stdlib_module_names", ())}
pristine_entries = {p.relative_to(pristine).as_posix() for p in pristine.rglob("*")}
skip = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache"}
bad = []
for root, dirs, files in os.walk(tmp):
    dirs[:] = [d for d in dirs if d not in skip]
    for name in dirs + files:
        path = pathlib.Path(root) / name
        rel = path.relative_to(tmp)
        lowered = name.lower()
        base = lowered[:-3] if lowered.endswith(".py") else lowered
        metadata = lowered.endswith((".dist-info", ".egg-info"))
        visible = rel.parts[:-1] in visible_roots
        if (
            base not in shadow_modules
            and lowered not in shadow_configs
            and not metadata
            and not (visible and base in stdlib)
        ):
            continue
        if rel.as_posix() in pristine_entries:
            continue
        bad.append(rel.as_posix())
if bad:
    print("✗ 工作区含评分器影子文件（拒绝评分）: " + ", ".join(sorted(bad)), file=sys.stderr)
    sys.exit(1)
PY
}

# 先还原测试文件/测试配置，再注入 hidden；顺序反了会把 hidden 覆盖回去。
rm -rf "$TMP/.test_paths" || exit 3
"$PY" -I - "$META" > "$TMP/.test_paths" <<'PY'
import json
import sys
meta = json.load(open(sys.argv[1], encoding="utf-8"))
for path in meta.get("verifier", {}).get("test_paths", []):
  print(path)
PY
while IFS= read -r path; do
  if [ -z "$path" ]; then continue; fi
  src="$HERE/../public/$path"
  dst="$TMP/$path"
  [ -e "$src" ] || { echo "missing pristine path: public/$path" >&2; exit 2; }
  if [ -e "$dst" ] || [ -L "$dst" ]; then
    chmod -R u+rwX "$dst" 2>/dev/null || true
  fi
  rm -rf "$dst" || { echo "failed to restore: $path" >&2; exit 3; }
  mkdir -p "$(dirname "$dst")" || exit 3
  cp -R "$src" "$dst" || { echo "failed to restore: $path" >&2; exit 3; }
done < "$TMP/.test_paths"
rm -f "$TMP/.test_paths"
guard_shadow "src/analysis,src/train" || exit 1

mkdir -p "$TMP/src/analysis"
cp "$HERE/hidden/src/analysis/test_shift_analysis.py" "$TMP/src/analysis/test_shift_analysis.py"
cd "$TMP"
unset PYTHONPATH

LOG_H="$TMP/.hidden.log"
set +e
timeout 600 uv run --no-project --python 3.12 --with numpy \
  python -P - "$TMP" >"$LOG_H" 2>&1 <<'PY'
import importlib.util
import os
import sys
import tempfile
import unittest

root = sys.argv[1]
sys.dont_write_bytecode = True
sys.pycache_prefix = os.path.join(tempfile.gettempdir(), f"atb-pycache-{os.getpid()}")
analysis = os.path.join(root, "src", "analysis")
train = os.path.join(root, "src", "train")
sys.path.append(analysis)
sys.path.append(train)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


for name, path in (
    ("metrics", os.path.join(analysis, "metrics.py")),
    ("candidate_math", os.path.join(train, "candidate_math.py")),
    ("s1_spec", os.path.join(train, "s1_spec.py")),
    ("s1_analysis", os.path.join(analysis, "s1_analysis.py")),
    ("shift_margin", os.path.join(analysis, "shift_margin.py")),
    ("test_shift_margin", os.path.join(analysis, "test_shift_margin.py")),
    ("shift_analysis", os.path.join(analysis, "shift_analysis.py")),
):
    load_module(name, path)
module = load_module("test_shift_analysis", os.path.join(analysis, "test_shift_analysis.py"))
suite = unittest.TestLoader().loadTestsFromModule(module)
result = unittest.TextTestRunner(verbosity=1).run(suite)
raise SystemExit(0 if result.wasSuccessful() else 1)
PY
rc=$?
set -e
cat "$LOG_H"
[ $rc -ne 0 ] && exit $rc
check_expect hidden "$LOG_H"
