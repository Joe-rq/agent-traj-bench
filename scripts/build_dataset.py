#!/usr/bin/env python3
"""把 tasks/ 打成一行一题的数据集文件，供 HuggingFace datasets 加载。

用法: uv run --no-project python scripts/build_dataset.py
输出: dataset/tasks.jsonl（每行一道题，字段说明见 dataset/README.md）
"""
import base64
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
TASKS = ROOT / "tasks"
RESULTS = ROOT / "validation" / "results.json"
OUT = ROOT / "dataset" / "tasks.jsonl"
LICENSE = {"code": "MIT", "data": "CC-BY-4.0"}


def read(path):
  """Returns the file as text, or as base64 when it is not UTF-8."""
  data = path.read_bytes()
  try:
    return {"encoding": "utf-8", "content": data.decode("utf-8")}
  except UnicodeDecodeError:
    return {"encoding": "base64", "content": base64.b64encode(data).decode("ascii")}


def tree(root, prefix=""):
  out = []
  for p in sorted(x for x in root.rglob("*") if x.is_file()):
    out.append({"path": prefix + p.relative_to(root).as_posix(), **read(p)})
  return out


def row(task_dir, runs, metrics):
  meta = json.loads((task_dir / "meta.json").read_text(encoding="utf-8"))
  private = task_dir / "private"
  for run in runs:  # 补丁原文随行携带，数据集单独下载也能用
    run["agent_patch"] = (ROOT / run["agent_patch"]).read_text(encoding="utf-8")
  return {
      "id": meta["id"],
      "title": meta["title"],
      "category": meta["category"],
      "difficulty": meta["difficulty"],
      "instruction": (task_dir / "TASK.md").read_text(encoding="utf-8"),
      "extra_docs": {
          p.name: p.read_text(encoding="utf-8")
          for p in sorted(task_dir.glob("REVIEW-*.md"))
      },
      "workspace": tree(task_dir / "public"),
      "hidden_tests": tree(private / "hidden", "hidden/"),
      "oracle_patch": read(private / "oracle.patch")["content"],
      "verifier": read(private / "run_verifier.sh")["content"],
      "assertion_map": meta.get("assertion_map", []),
      "assertion_default": meta.get("assertion_default"),
      "verifier_expect": meta.get("verifier", {}).get("expect"),
      "verifier_test_paths": meta.get("verifier", {}).get("test_paths"),
      "verifier_cheat_path": meta.get("verifier", {}).get("cheat_path"),
      "evaluation": meta.get("evaluation"),
      "pass_criteria": meta["verifier"]["pass_criteria"],
      "baseline": meta["baseline"],
      "validation": runs,
      "metrics": metrics,
      "source": meta["source"],
      "license": meta.get("license", LICENSE),
  }


def main():
  runs, by_task = [], {}
  if RESULTS.exists():
    results = json.loads(RESULTS.read_text(encoding="utf-8"))
    runs = results["runs"]
    by_task = results.get("metrics", {}).get("by_task", {})
  OUT.parent.mkdir(parents=True, exist_ok=True)
  with OUT.open("w", encoding="utf-8") as fh:
    count = 0
    for task_dir in sorted(TASKS.iterdir()):
      if not (task_dir / "meta.json").exists():
        continue
      this = [r for r in runs if r["task"] == task_dir.name]
      fh.write(json.dumps(row(task_dir, this, by_task.get(task_dir.name)), ensure_ascii=False) + "\n")
      count += 1
  print(f"wrote {count} row(s) to {OUT}")


if __name__ == "__main__":
  main()
