#!/usr/bin/env python3
"""校验 dataset/tasks.jsonl 与 tasks/ 下的 meta / verifier / hidden / public / fingerprint 同步。

用法: python3 scripts/check_dataset.py
退出码: 0 同步；1 不一致；2 读取/格式错误。
"""
import json
import pathlib
import sys

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
DATASET = ROOT / "dataset" / "tasks.jsonl"
TASKS = ROOT / "tasks"
sys.path.insert(0, str(SCRIPT_DIR))

import build_dataset  # noqa: E402
import task_fingerprint  # noqa: E402


def task_dirs():
  return sorted(
      p.name for p in TASKS.iterdir()
      if p.is_dir() and (p / "meta.json").is_file()
  )


def main():
  if not DATASET.is_file():
    print(f"✗ 缺少 {DATASET}", file=sys.stderr)
    return 2
  try:
    rows = [
        json.loads(line)
        for line in DATASET.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
  except ValueError as exc:
    print(f"✗ dataset/tasks.jsonl 不是合法 JSONL：{exc}", file=sys.stderr)
    return 2
  tasks = task_dirs()
  errors = []
  if [row.get("id") for row in rows] != tasks:
    errors.append(f"行序/题号与 tasks/ 不一致：{ [r.get('id') for r in rows] } vs {tasks}")
  for row in rows:
    task_id = row.get("id")
    if task_id not in tasks:
      errors.append(f"{task_id}: 不在 tasks/")
      continue
    task_dir = TASKS / task_id
    try:
      meta = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
    except ValueError as exc:
      errors.append(f"{task_id}: meta.json 非法：{exc}")
      continue
    verifier = (task_dir / "private" / "run_verifier.sh").read_text(encoding="utf-8")
    if row.get("verifier") != verifier:
      errors.append(f"{task_id}: verifier 字段与 private/run_verifier.sh 不一致")
    if row.get("verifier_expect") != meta.get("verifier", {}).get("expect"):
      errors.append(f"{task_id}: verifier_expect 与 meta.json 不一致")
    test_paths = row.get("verifier_test_paths")
    if test_paths != meta.get("verifier", {}).get("test_paths") or not test_paths:
      errors.append(f"{task_id}: verifier_test_paths 缺失或与 meta.json 不一致")
    if row.get("verifier_cheat_path") != meta.get("verifier", {}).get("cheat_path"):
      errors.append(f"{task_id}: verifier_cheat_path 与 meta.json 不一致")
    if row.get("workspace") != build_dataset.tree(task_dir / "public"):
      errors.append(f"{task_id}: workspace 与 public/ 内容不一致")
    if row.get("hidden_tests") != build_dataset.tree(
        task_dir / "private" / "hidden", "hidden/"
    ):
      errors.append(f"{task_id}: hidden_tests 与 private/hidden 内容不一致")
    if row.get("oracle_patch") != build_dataset.read(task_dir / "private" / "oracle.patch")["content"]:
      errors.append(f"{task_id}: oracle_patch 内容不一致")
    instruction = (task_dir / "TASK.md").read_text(encoding="utf-8")
    if row.get("instruction") != instruction:
      errors.append(f"{task_id}: instruction 与 TASK.md 不一致")
    extra_docs = {
        p.name: p.read_text(encoding="utf-8")
        for p in sorted(task_dir.glob("REVIEW-*.md"))
    }
    if row.get("extra_docs") != extra_docs:
      errors.append(f"{task_id}: extra_docs 与 REVIEW-*.md 不一致")
    if row.get("assertion_map") != meta.get("assertion_map", []):
      errors.append(f"{task_id}: assertion_map 与 meta.json 不一致")
    if row.get("evaluation") != meta.get("evaluation"):
      errors.append(f"{task_id}: evaluation 与 meta.json 不一致")
    if row.get("pass_criteria") != meta.get("verifier", {}).get("pass_criteria"):
      errors.append(f"{task_id}: pass_criteria 与 meta.json 不一致")
    if row.get("baseline") != meta.get("baseline"):
      errors.append(f"{task_id}: baseline 与 meta.json 不一致")
    if row.get("source") != meta.get("source"):
      errors.append(f"{task_id}: source 与 meta.json 不一致")
    expected_fp = task_fingerprint.fingerprint(task_dir)
    if meta.get("fingerprint", {}).get("value") != expected_fp:
      errors.append(f"{task_id}: meta.json fingerprint 与当前任务内容不一致")
  if errors:
    for line in errors:
      print(f"✗ {line}", file=sys.stderr)
    return 1
  print(
      f"✓ dataset/tasks.jsonl: {len(rows)} 行与 tasks/ 同步"
      "（verifier / expect / test_paths / cheat_path / workspace / hidden / oracle / fingerprint）"
  )
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
