#!/usr/bin/env python3
"""校验 dataset/tasks.jsonl 与 tasks/ 下可由任务重建的字段 / fingerprint 完全一致。

用法: python3 scripts/check_dataset.py
退出码: 0 同步；1 不一致；2 读取/格式错误。
"""
import json
import pathlib
import sys

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
DATASET = ROOT / "dataset" / "tasks.jsonl"
RESULTS = ROOT / "validation" / "results.json"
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
  runs, by_task = [], {}
  if RESULTS.is_file():
    try:
      results = json.loads(RESULTS.read_text(encoding="utf-8"))
      if not isinstance(results, dict):
        raise ValueError("顶层必须是对象")
      runs = results.get("runs", [])
      metrics = results.get("metrics", {})
      if not isinstance(runs, list) or not isinstance(metrics, dict):
        raise ValueError("runs 必须是列表、metrics 必须是对象")
      by_task = metrics.get("by_task", {})
      if not isinstance(by_task, dict):
        raise ValueError("metrics.by_task 必须是对象")
    except (ValueError, TypeError, AttributeError) as exc:
      print(f"✗ validation/results.json 非法：{exc}", file=sys.stderr)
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
      expected_runs = [dict(run) for run in runs if run.get("task") == task_id]
      expected = build_dataset.row(task_dir, expected_runs, by_task.get(task_id))
    except (OSError, ValueError, KeyError) as exc:
      errors.append(f"{task_id}: 重建期望行失败：{exc}")
      continue
    if set(row) != set(expected):
      errors.append(
          f"{task_id}: 字段集合不一致（缺少 {sorted(set(expected) - set(row))}，"
          f"未知 {sorted(set(row) - set(expected))}）"
      )
    for key in sorted(set(row) & set(expected)):
      if row[key] != expected[key]:
        errors.append(f"{task_id}: {key} 字段与 tasks/ 重建结果不一致")
    expected_fp = task_fingerprint.fingerprint(task_dir)
    if meta.get("fingerprint", {}).get("value") != expected_fp:
      errors.append(f"{task_id}: meta.json fingerprint 与当前任务内容不一致")
  if errors:
    for line in errors:
      print(f"✗ {line}", file=sys.stderr)
    return 1
  print(f"✓ dataset/tasks.jsonl: {len(rows)} 行与 tasks/ 全字段同步 + fingerprint 匹配")
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
