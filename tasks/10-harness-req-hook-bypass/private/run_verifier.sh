#!/usr/bin/env bash
# 在 workspace 的临时副本里还原测试并运行 Node 隐藏测试。不修改原 workspace。
# 退出码：0 = 通过；1 = 测试失败/数量不符；2 = 用法或目录错误；3 = 环境/编译准备失败。
set -uo pipefail
HERE="$(cd "$(dirname "$0")" && pwd)"
WS="${1:-$HERE/../public}"
META="$HERE/../meta.json"
[ -f "$META" ] || { echo "missing meta.json: $META" >&2; exit 2; }
PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || PY=python
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
cp -R "$WS/." "$TMP/"

# 评分前从 pristine public 还原测试路径，防止 agent 掏空测试。
"$PY" -I - "$META" > "$TMP/.test_paths" <<'PY'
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

for bin in node git bash; do
  if ! command -v "$bin" >/dev/null 2>&1; then
    echo "SETUP FAILED: 找不到 $bin（隐藏测试需要 Node 18+、Git、Bash）" >&2
    exit 3
  fi
done

LOG="$TMP/.node-tests.log"
node "$HERE/hidden/run_hidden.mjs" "$TMP" >"$LOG" 2>&1
rc=$?
cat "$LOG"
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
