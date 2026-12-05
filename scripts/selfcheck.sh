#!/usr/bin/env bash
# 批量自检：每题在 public 上应失败，在 oracle 上应通过。
# 用法: selfcheck.sh [task-dir ...]    缺省为 tasks/ 下的全部题目
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[ $# -eq 0 ] && set -- "$ROOT"/tasks/*/
fail=0
for dir in "$@"; do
  echo "==================== $(basename "$dir") ===================="
  python3 "$ROOT/scripts/verify_meta.py" "$dir" || fail=1
  python3 "$ROOT/scripts/check_leaks.py" "$dir" || fail=1
  log="$(mktemp)"
  bash "$dir/private/run_verifier.sh" "$dir/public" >"$log" 2>&1
  rc=$?
  echo "prefix rc=$rc (expect non-zero)"
  tail -3 "$log" | sed 's/^/  /'
  [ $rc -eq 0 ] && fail=1

  tmp="$(mktemp -d)"
  cp -R "$dir/public/." "$tmp/"
  if ! ( cd "$tmp" && git apply -p1 "$dir/private/oracle.patch" ); then
    echo "oracle patch did not apply"
    fail=1
    rm -rf "$tmp"
    continue
  fi
  log2="$(mktemp)"
  bash "$dir/private/run_verifier.sh" "$tmp" >"$log2" 2>&1
  rc2=$?
  echo "oracle rc=$rc2 (expect 0)"
  tail -3 "$log2" | sed 's/^/  /'
  [ $rc2 -ne 0 ] && fail=1
  rm -rf "$tmp"
done
exit $fail
