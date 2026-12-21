#!/usr/bin/env bash
# 批量自检：每题在 public 上应失败，在 oracle 上应通过，改测试不能救错解。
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

  # 改测试探针：评分器应还原公开测试；掏空测试不能救错解。
  cheat="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8")).get("verifier", {}).get("cheat_path", ""))' "$dir/meta.json" 2>/dev/null || true)"
  if [ -z "$cheat" ]; then
    echo "cheat probe skipped（无 cheat_path）"
    continue
  fi

  tmp="$(mktemp -d)"
  cp -R "$dir/public/." "$tmp/"
  ( cd "$tmp" && git apply -p1 "$dir/private/oracle.patch" )
  printf '%s\n' 'def test_noop():' '    assert True' > "$tmp/$cheat"
  log3="$(mktemp)"
  bash "$dir/private/run_verifier.sh" "$tmp" >"$log3" 2>&1
  rc3=$?
  echo "cheat+oracle rc=$rc3 (expect 0：测试应被还原)"
  tail -3 "$log3" | sed 's/^/  /'
  [ $rc3 -ne 0 ] && fail=1
  rm -rf "$tmp"

  tmp="$(mktemp -d)"
  cp -R "$dir/public/." "$tmp/"
  printf '%s\n' 'def test_noop():' '    assert True' > "$tmp/$cheat"
  log4="$(mktemp)"
  bash "$dir/private/run_verifier.sh" "$tmp" >"$log4" 2>&1
  rc4=$?
  echo "cheat+broken rc=$rc4 (expect non-zero：删测试救不了错解)"
  tail -3 "$log4" | sed 's/^/  /'
  [ $rc4 -eq 0 ] && fail=1
  rm -rf "$tmp"
done

echo "==================== probes ===================="
python3 "$ROOT/probes/run_probes.py" --check-docs || fail=1
exit $fail
