#!/usr/bin/env bash
# 在 workspace 的临时副本里还原测试并运行 Node 隐藏测试。不修改原 workspace。
# 退出码：0 = 通过；1 = 测试失败/数量不符；2 = 用法或目录错误；3 = 环境/编译准备失败。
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

# 评分前从 pristine public 还原测试路径，防止 agent 掏空测试。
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

for bin in node git bash; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "SETUP FAILED: 找不到 $bin（隐藏测试需要 Node 18+、Git、Bash）" >&2
    exit 3
  fi
done

LOG="$TMP/.node-tests.log"
run_node() {
  "$PY" -I - "$HERE/hidden/run_hidden.mjs" "$TMP" "$LOG" <<'PY'
import os
import signal
import subprocess
import sys

script, workspace, log_path = sys.argv[1], sys.argv[2], sys.argv[3]
with open(log_path, "w", encoding="utf-8") as log:
    proc = subprocess.Popen(
        ["node", script, workspace],
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        rc = proc.wait(timeout=600)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        rc = 124
raise SystemExit(rc)
PY
}
set +e
run_node
rc=$?
set -e
cat "$LOG"
[ $rc -eq 124 ] && { echo "SETUP FAILED: 隐藏测试超时（600s）" >&2; exit 3; }
[ $rc -eq 3 ] && exit 3
[ $rc -ne 0 ] && exit $rc

check_expect() {
  "$PY" -I - "$META" "$1" "$LOG" <<'PY'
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
matches = re.findall(r"(\d+) passed(?:, (\d+) deselected)?", log)
index = {"hidden": 0, "regression": 1}.get(section)
if index is None or len(matches) <= index:
  print(f"✗ 认不出 {section} 摘要", file=sys.stderr)
  sys.exit(1)
passed, deselected = matches[index]
passed, deselected = int(passed), int(deselected or 0)
if expect.get("runner") != "pytest":
  print(f"✗ 未知 runner: {expect.get('runner')}", file=sys.stderr)
  sys.exit(1)
if passed != expect.get("passed") or deselected != expect.get("deselected", 0):
  print(f"✗ {section}: 期望 {expect}，实际 passed={passed} deselected={deselected}", file=sys.stderr)
  sys.exit(1)
print(f"✓ {section}: {expect}")
PY
}

check_expect hidden || exit 1
check_expect regression || exit 1
exit 0
