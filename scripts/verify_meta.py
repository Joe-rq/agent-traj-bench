#!/usr/bin/env python3
"""校验 meta.json 的断言映射、期望数量与发布定位。

用法: python3 scripts/verify_meta.py batch/<task>
退出码: 0 全部通过；1 有错误；2 参数或目录错误。
"""
import json
import pathlib
import re
import sys

CLASS_RE = re.compile(r"^(\s*)class\s+(\w+)")
DEF_RE = re.compile(r"^(\s*)(?:async\s+)?def\s+(test_\w+)\s*\(")
NODE_CHECK_RE = re.compile(
    r"\bcheck\(\s*(?:['\"]hidden['\"]|hidden)\s*,\s*(['\"])(.*?)\1\s*,"
)


def hidden_test_ids(task: pathlib.Path):
  """Returns workspace-style test ids for Python and Node hidden tests."""
  hidden = task / "private" / "hidden"
  if not hidden.is_dir():
    return []
  ids = []
  for path in sorted(hidden.rglob("*.py")):
    rel = path.relative_to(hidden).as_posix()
    current_class = None
    class_indent = -1
    for raw in path.read_text(encoding="utf-8").splitlines():
      class_match = CLASS_RE.match(raw)
      if class_match:
        # Only top-level test classes own IDs; local classes inside a test do not.
        if len(class_match.group(1)) == 0:
          current_class, class_indent = class_match.group(2), 0
        continue
      def_match = DEF_RE.match(raw)
      if not def_match:
        continue
      indent, name = len(def_match.group(1)), def_match.group(2)
      if current_class and indent > class_indent:
        ids.append(f"{rel}::{current_class}::{name}")
      else:
        current_class = None
        ids.append(f"{rel}::{name}")
  for path in sorted(hidden.rglob("*.mjs")):
    rel = path.relative_to(hidden).as_posix()
    for raw in path.read_text(encoding="utf-8").splitlines():
      match = NODE_CHECK_RE.search(raw)
      if match:
        ids.append(f"{rel}::{match.group(2)}")
  return ids


def task_lines(task: pathlib.Path):
  return (task / "TASK.md").read_text(encoding="utf-8").splitlines()


def check_line(task: pathlib.Path, line, where: str, errors: list[str]):
  lines = task_lines(task)
  if not isinstance(line, int) or isinstance(line, bool) or not (1 <= line <= len(lines)):
    errors.append(f"{where}: task_md_line 必须是 1..{len(lines)} 的整数，实际 {line!r}")
    return
  if not lines[line - 1].strip():
    errors.append(f"{where}: TASK.md 第 {line} 行是空行")


def check_requirement(req, where: str, errors: list[str]):
  if not isinstance(req, str) or not req.strip():
    errors.append(f"{where}: requirement 不能为空")


def check_expect(expect, where: str, errors: list[str]):
  if not isinstance(expect, dict):
    errors.append(f"{where}: 必须是对象")
    return
  runner = expect.get("runner")
  if runner == "pytest":
    passed, deselected = expect.get("passed"), expect.get("deselected", 0)
    if not isinstance(passed, int) or isinstance(passed, bool) or passed < 0:
      errors.append(f"{where}.passed: 必须是非负整数")
    if not isinstance(deselected, int) or isinstance(deselected, bool) or deselected < 0:
      errors.append(f"{where}.deselected: 必须是非负整数")
  elif runner == "unittest":
    ran, status, max_skips = expect.get("ran"), expect.get("status"), expect.get("max_skips", 0)
    if not isinstance(ran, int) or isinstance(ran, bool) or ran < 0:
      errors.append(f"{where}.ran: 必须是非负整数")
    if status != "OK":
      errors.append(f"{where}.status: 必须是 'OK'")
    if not isinstance(max_skips, int) or isinstance(max_skips, bool) or max_skips < 0:
      errors.append(f"{where}.max_skips: 必须是非负整数")
  else:
    errors.append(f"{where}.runner: 必须是 pytest 或 unittest")


def check_paths(task: pathlib.Path, paths, where: str, errors: list[str]):
  if not isinstance(paths, list) or not paths:
    errors.append(f"{where}: 必须是非空列表")
    return
  public = task / "public"
  for item in paths:
    if not isinstance(item, str) or not item.strip():
      errors.append(f"{where}: 路径必须是非空字符串")
      continue
    pure = pathlib.PurePosixPath(item)
    if pure.is_absolute() or ".." in pure.parts:
      errors.append(f"{where}: 拒绝绝对路径或 ..：{item}")
      continue
    if not (public / item).exists():
      errors.append(f"{where}: public/{item} 不存在")


def verify(task: pathlib.Path) -> list[str]:
  errors = []
  meta_path = task / "meta.json"
  if not meta_path.is_file():
    return [f"{task}: 没有 meta.json"]
  try:
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
  except ValueError as exc:
    return [f"{task}: meta.json 不是合法 JSON：{exc}"]

  ids = hidden_test_ids(task)
  if not ids:
    errors.append(f"{task}: private/hidden 下没有可识别的 hidden 测试")

  amap = meta.get("assertion_map")
  if not isinstance(amap, list):
    errors.append("assertion_map: 必须是列表")
    amap = []
  seen = set()
  for i, item in enumerate(amap):
    where = f"assertion_map[{i}]"
    if not isinstance(item, dict):
      errors.append(f"{where}: 必须是对象")
      continue
    test = item.get("test")
    if test not in ids:
      errors.append(f"{where}.test: 不是 hidden 测试 id：{test!r}")
    if test in seen:
      errors.append(f"{where}.test: 重复映射：{test!r}")
    seen.add(test)
    check_line(task, item.get("task_md_line"), where, errors)
    check_requirement(item.get("requirement"), where, errors)

  default = meta.get("assertion_default")
  if default is not None:
    if not isinstance(default, dict):
      errors.append("assertion_default: 必须是对象")
    else:
      check_line(task, default.get("task_md_line"), "assertion_default", errors)
      check_requirement(default.get("requirement"), "assertion_default", errors)

  missing = sorted(set(ids) - seen)
  if missing and default is None:
    errors.append(
        "assertion_map: 以下 hidden 测试没有映射，也没有 assertion_default："
        + ", ".join(missing[:5]) + (" ..." if len(missing) > 5 else ""))

  verifier = meta.get("verifier")
  if not isinstance(verifier, dict):
    errors.append("verifier: 必须是对象")
    verifier = {}
  expect = verifier.get("expect")
  if not isinstance(expect, dict) or "hidden" not in expect:
    errors.append("verifier.expect: 必须包含 hidden")
  else:
    for section, value in expect.items():
      if section not in ("hidden", "regression"):
        errors.append(f"verifier.expect.{section}: 只允许 hidden / regression")
      else:
        check_expect(value, f"verifier.expect.{section}", errors)

  check_paths(task, verifier.get("test_paths"), "verifier.test_paths", errors)
  cheat = verifier.get("cheat_path")
  if cheat is not None:
    if not isinstance(cheat, str) or not cheat.strip():
      errors.append("verifier.cheat_path: 必须是非空字符串")
    elif not (task / "public" / cheat).is_file():
      errors.append(f"verifier.cheat_path: public/{cheat} 不存在")

  evaluation = meta.get("evaluation")
  if not isinstance(evaluation, dict):
    errors.append("evaluation: 必须是对象")
  else:
    if not isinstance(evaluation.get("rankable"), bool):
      errors.append("evaluation.rankable: 必须是布尔值")
    if evaluation.get("rankable") is False and not str(evaluation.get("reason", "")).strip():
      errors.append("evaluation.reason: rankable=false 时必须写明原因")

  return errors


def main(argv: list[str]) -> int:
  if len(argv) != 2:
    print("用法: verify_meta.py <task-dir>", file=sys.stderr)
    return 2
  task = pathlib.Path(argv[1]).resolve()
  if not task.is_dir():
    print(f"✗ 不是目录: {task}", file=sys.stderr)
    return 2
  errors = verify(task)
  if errors:
    for line in errors:
      print(f"✗ {line}", file=sys.stderr)
    print(f"✗ {task.name}: {len(errors)} 处 meta 问题", file=sys.stderr)
    return 1
  ids = hidden_test_ids(task)
  print(f"✓ {task.name}: {len(ids)} 个 hidden 测试，assertion_map 覆盖完整")
  return 0


if __name__ == "__main__":
  raise SystemExit(main(sys.argv))
