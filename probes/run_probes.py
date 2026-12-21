#!/usr/bin/env python3
"""复跑判别力负例探针，校验 verifier 按预期拦截作弊 / 失效场景。

每个 probes/fixtures/*.json 描述一类场景。每个探针复制 tasks/<task>/public 到临时
目录，按 attack 施加改动（write / delete / insert_after），再调用真实的
tasks/<task>/private/run_verifier.sh，校验退出码与输出：

- verdict = blocked：攻击必须被拦住，期望 rc == 1，且不出现通过摘要；
- verdict = known-loophole：已登记的已知漏洞，期望 rc == 0 且输出出现指定摘要。

全部探针都不依赖网络或 uv 缓存：影子文件 / 配置注入类攻击在 verifier 的
guard_shadow 处就返回非 0；空提交 / 已知漏洞探针只使用 Node、Bash、Git。

标准输出就是判别力表；--check-docs 额外核对 probes/README.md 的完整表、README.md 与
dataset/README.md 的汇总行和链接，并确认 known-loophole 探针 id 写入了三份文档的
Known limitations。

用法:
  python3 probes/run_probes.py                # 复跑并打印判别力表
  python3 probes/run_probes.py --check-docs   # 复跑 + 校验文档同步
退出码: 0 全部符合预期；1 期望漂移或文档不一致；2 fixture / 用法 / 读取错误。
"""
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "probes" / "fixtures"
TASKS = ROOT / "tasks"
TABLE_HEADER = "| # | 类别 | 探针 id | 任务 | 场景 | 预期 | 实测 | 拦住？ |"
DOC_SPECS = {
    ROOT / "probes" / "README.md": {
        "heading": "## 局限与已知问题（Known limitations）",
        "full_table": True,
        "links": (),
    },
    ROOT / "README.md": {
        "heading": "## 局限与已知问题（Known limitations）",
        "full_table": False,
        "links": ("probes/README.md", "docs/sources.md"),
    },
    ROOT / "dataset" / "README.md": {
        "heading": "## 局限（Known limitations）",
        "full_table": False,
        "links": ("probes/README.md",),
    },
}
CLASS_KEYS = ("number", "classId", "title", "probes")
PROBE_KEYS = ("id", "task", "scenario", "attack", "verdict", "expect")
EXPECT_KEYS = ("outputContains", "outputNotContains")
ATTACK_KEYS = {
    "write": ("op", "path", "content"),
    "delete": ("op", "path"),
    "insert_after": ("op", "path", "marker", "content"),
    "symlink": ("op", "path", "target"),
}
VERDICTS = ("blocked", "known-loophole")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
TASK_RE = re.compile(r"^\d{2}-[a-z0-9-]+$")
ENV_DROP_PREFIXES = ("PYTHON", "PYTEST", "UV_")
ENV_DROP_NAMES = {"NODE_OPTIONS", "NODE_PATH"}
TIMEOUT_SECONDS = 1500


class FixtureError(ValueError):
  pass


def _require(condition, message):
  if not condition:
    raise FixtureError(message)


def require_keys(obj, expected, where):
  keys = set(obj)
  expected = set(expected)
  if keys != expected:
    raise FixtureError(
        f"{where}: 字段不匹配（缺少 {sorted(expected - keys)}，未知 {sorted(keys - expected)}）"
    )


def validate_relative_path(value, where):
  _require(isinstance(value, str) and value.strip(), f"{where}: path 必须是非空字符串")
  _require(
      all(ord(ch) >= 32 for ch in value),
      f"{where}: path 不能含控制字符：{value!r}",
  )
  pure = pathlib.PurePosixPath(value)
  _require(
      not pure.is_absolute() and ".." not in pure.parts and str(pure) not in ("", "."),
      f"{where}: path 必须是工作区内相对路径：{value!r}",
  )
  return value


def validate_attack(attack, where):
  _require(isinstance(attack, list), f"{where}: attack 必须是列表")
  for index, op in enumerate(attack):
    at = f"{where}.attack[{index}]"
    _require(isinstance(op, dict), f"{at}: 必须是对象")
    kind = op.get("op")
    _require(kind in ATTACK_KEYS, f"{at}: op 只允许 {sorted(ATTACK_KEYS)}，实际 {kind!r}")
    require_keys(op, ATTACK_KEYS[kind], at)
    validate_relative_path(op["path"], at)
    if "content" in op:
      _require(isinstance(op["content"], str), f"{at}.content 必须是字符串")
    if kind == "insert_after":
      _require(
          isinstance(op["marker"], str) and op["marker"],
          f"{at}.marker 必须是非空字符串",
      )
    if kind == "symlink":
      _require(
          isinstance(op["target"], str) and op["target"],
          f"{at}.target 必须是非空字符串",
      )


def validate_expect(expect, verdict, where):
  _require(isinstance(expect, dict), f"{where}: expect 必须是对象")
  unknown = set(expect) - set(EXPECT_KEYS)
  _require(not unknown, f"{where}: expect 含未知字段 {sorted(unknown)}")
  lists = {}
  for key in EXPECT_KEYS:
    value = expect.get(key, [])
    _require(
        isinstance(value, list) and all(isinstance(item, str) and item for item in value),
        f"{where}.{key} 必须是字符串列表",
    )
    lists[key] = value
  _require(
      lists["outputContains"] or lists["outputNotContains"],
      f"{where}.expect: 至少需要 outputContains 或 outputNotContains 之一",
  )
  overlap = sorted(set(lists["outputContains"]) & set(lists["outputNotContains"]))
  _require(not overlap, f"{where}.expect: outputContains 与 outputNotContains 冲突：{overlap}")
  if verdict == "known-loophole":
    _require(
        lists["outputContains"],
        f"{where}.outputContains: known-loophole 探针必须声明实际出现的输出摘要",
    )
  else:
    pass_markers = [item for item in lists["outputContains"] if "✓ hidden" in item or "✓ regression" in item]
    _require(
        not pass_markers,
        f"{where}.outputContains: blocked 探针不能要求出现通过摘要：{pass_markers}",
    )


def validate_class_document(doc, filename):
  _require(isinstance(doc, dict), f"{filename}: 顶层必须是对象")
  require_keys(doc, CLASS_KEYS, filename)
  number = doc["number"]
  _require(
      isinstance(number, int) and not isinstance(number, bool) and number >= 1,
      f"{filename}: number 必须是正整数",
  )
  _require(filename.startswith(f"{number:02d}-"), f"{filename}: 文件名前缀必须是 {number:02d}-")
  _require(
      isinstance(doc["classId"], str) and ID_RE.match(doc["classId"]),
      f"{filename}: classId 必须匹配 {ID_RE.pattern}",
  )
  _require(isinstance(doc["title"], str) and doc["title"].strip(), f"{filename}: title 不能为空")
  probes = doc["probes"]
  _require(isinstance(probes, list) and probes, f"{filename}: probes 必须是非空列表")
  for index, probe in enumerate(probes):
    where = f"{filename}.probes[{index}]"
    _require(isinstance(probe, dict), f"{where}: 必须是对象")
    require_keys(probe, PROBE_KEYS, where)
    _require(
        isinstance(probe["id"], str) and ID_RE.match(probe["id"]),
        f"{where}: id 必须匹配 {ID_RE.pattern}",
    )
    where = f"{filename}:{probe['id']}"
    task = probe["task"]
    _require(
        isinstance(task, str) and TASK_RE.match(task),
        f"{where}: task 必须匹配 {TASK_RE.pattern}",
    )
    task_dir = TASKS / task
    _require(
        task_dir.resolve().parent == TASKS.resolve(),
        f"{where}: task 越出 tasks/：{task}",
    )
    _require(
        (task_dir / "meta.json").is_file()
        and (task_dir / "private" / "run_verifier.sh").is_file(),
        f"{where}: 找不到任务 {task}（需要 meta.json 与 private/run_verifier.sh）",
    )
    _require(
        isinstance(probe["scenario"], str) and probe["scenario"].strip(),
        f"{where}: scenario 不能为空",
    )
    validate_attack(probe["attack"], where)
    _require(probe["verdict"] in VERDICTS, f"{where}: verdict 只允许 {VERDICTS}")
    validate_expect(probe["expect"], probe["verdict"], where)


def load_classes():
  files = sorted(FIXTURES.glob("*.json"))
  _require(files, f"{FIXTURES}: 没有 fixture 文件")
  classes = []
  numbers = set()
  class_ids = set()
  probe_ids = set()
  for path in files:
    try:
      doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
      raise FixtureError(f"{path.name}: 读不了或不是合法 JSON：{exc}") from exc
    validate_class_document(doc, path.name)
    number = doc["number"]
    _require(number not in numbers, f"{path.name}: number 重复：{number}")
    _require(doc["classId"] not in class_ids, f"{path.name}: classId 重复：{doc['classId']}")
    numbers.add(number)
    class_ids.add(doc["classId"])
    for probe in doc["probes"]:
      _require(probe["id"] not in probe_ids, f"{path.name}: 探针 id 重复：{probe['id']}")
      probe_ids.add(probe["id"])
    classes.append(doc)
  classes.sort(key=lambda item: item["number"])
  expected_numbers = set(range(1, len(classes) + 1))
  _require(
      numbers == expected_numbers,
      f"fixtures: number 必须是 1..{len(classes)} 的连续整数，实际 {sorted(numbers)}",
  )
  return classes


def apply_attack(tmp, attack, where):
  root = tmp.resolve()
  for index, op in enumerate(attack):
    at = f"{where}.attack[{index}]"
    rel = op["path"]
    target = tmp / rel
    parent = target.parent.resolve()
    _require(
        parent == root or root in parent.parents,
        f"{at}: 路径越出临时工作区：{rel}",
    )
    kind = op["op"]
    if kind in ("write", "insert_after"):
      _require(not target.is_symlink(), f"{at}: 拒绝跟随符号链接：{rel}")
    if kind == "write":
      target.parent.mkdir(parents=True, exist_ok=True)
      target.write_text(op["content"], encoding="utf-8")
    elif kind == "delete":
      _require(target.exists() or target.is_symlink(), f"{at}: 目标不存在：public/{rel}")
      if target.is_dir() and not target.is_symlink():
        shutil.rmtree(target)
      else:
        target.unlink()
    elif kind == "insert_after":
      _require(target.is_file(), f"{at}: 目标不是文件：public/{rel}")
      text = target.read_text(encoding="utf-8")
      count = text.count(op["marker"])
      _require(count == 1, f"{at}: marker 必须出现 1 次，实际 {count} 次：{op['marker']!r}")
      target.write_text(
          text.replace(op["marker"], op["marker"] + op["content"], 1), encoding="utf-8"
      )
    elif kind == "symlink":
      target.parent.mkdir(parents=True, exist_ok=True)
      os.symlink(op["target"], target)


def check_expectation(probe, rc, output):
  problems = []
  if probe["verdict"] == "known-loophole":
    if rc != 0:
      problems.append(f"期望 rc=0，实际 rc={rc}")
  else:
    if rc != 1:
      problems.append(f"期望被拦住 rc=1，实际 rc={rc}")
    if "SETUP FAILED" in output or "隐藏测试超时" in output:
      problems.append("环境 / 超时失败不能算作被拦住")
    has_marker = any(line.strip().startswith("✗ ") for line in output.splitlines())
    if not probe["expect"].get("outputContains") and not has_marker:
      problems.append("输出没有拒绝标记（✗ 行或 outputContains）")
  for needle in probe["expect"].get("outputContains", []):
    if needle not in output:
      problems.append(f"输出缺少 {needle!r}")
  for needle in probe["expect"].get("outputNotContains", []):
    if needle in output:
      problems.append(f"输出不应出现 {needle!r}")
  return "；".join(problems) or None


def run_probe(probe):
  try:
    tmp = pathlib.Path(tempfile.mkdtemp(prefix="atb-probe-"))
  except OSError as exc:
    raise FixtureError(f"{probe['id']}: 无法创建临时目录：{exc}") from exc
  try:
    try:
      shutil.copytree(
          TASKS / probe["task"] / "public", tmp, dirs_exist_ok=True, symlinks=True
      )
      apply_attack(tmp, probe["attack"], probe["id"])
    except FixtureError:
      raise
    except (OSError, ValueError, UnicodeDecodeError) as exc:
      raise FixtureError(f"{probe['id']}: 准备临时工作区失败：{exc}") from exc
    verifier = TASKS / probe["task"] / "private" / "run_verifier.sh"
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in ENV_DROP_NAMES and not key.startswith(ENV_DROP_PREFIXES)
    }
    try:
      proc = subprocess.Popen(
          ["bash", str(verifier), str(tmp)],
          cwd=str(ROOT),
          stdout=subprocess.PIPE,
          stderr=subprocess.STDOUT,
          text=True,
          encoding="utf-8",
          errors="replace",
          env=env,
          start_new_session=True,
      )
    except OSError as exc:
      raise FixtureError(f"{probe['id']}: 启动 verifier 失败：{exc}") from exc
    try:
      output, _ = proc.communicate(timeout=TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
      try:
        os.killpg(proc.pid, signal.SIGKILL)
      except ProcessLookupError:
        pass
      proc.communicate()
      raise FixtureError(f"{probe['id']}: 超时（{TIMEOUT_SECONDS}s）") from None
    rc = proc.returncode
    if rc < 0:
      raise FixtureError(f"{probe['id']}: verifier 被信号终止（rc={rc}）")
    if rc == 3:
      raise FixtureError(f"{probe['id']}: verifier 退出码 3（环境/依赖准备失败）")
    return {
        "probe": probe,
        "rc": rc,
        "output": output,
        "problem": check_expectation(probe, rc, output),
    }
  finally:
    shutil.rmtree(tmp, ignore_errors=True)


def observed_text(rc, output):
  if rc != 0:
    for line in output.splitlines():
      stripped = line.strip()
      if stripped.startswith("✗ "):
        message = stripped[2:].split(":")[0].split("：")[0].strip()
        return f"rc={rc}，{message}"
    for line in reversed(output.splitlines()):
      stripped = line.strip()
      if re.match(r"^(FAILED\b|FAIL hidden\b|\d+ failed\b)", stripped):
        return f"rc={rc}，{stripped}"
    return f"rc={rc}，未通过"
  if "✓ hidden" in output and "✓ regression" in output:
    return "rc=0，hidden/regression 均 ✓"
  if "✓ hidden" in output:
    return "rc=0，hidden ✓"
  return "rc=0，verifier 通过"


def _cell(text):
  return str(text).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def _id_text(text):
  return "`" + str(text).replace("`", "'").replace("|", "\\|") + "`"


def render_table(classes, results):
  pairs = [(cls, probe) for cls in classes for probe in cls["probes"]]
  total = len(pairs)
  blocked = sum(1 for _, probe in pairs if probe["verdict"] == "blocked")
  loopholes = total - blocked
  lines = [
      f"判别力探针：{len(classes)} 类 {total} 个（{blocked} blocked / {loopholes} known-loophole）。",
      "",
      TABLE_HEADER,
      "|---|---|---|---|---|---|---|---|",
  ]
  for (cls, probe), result in zip(pairs, results):
    expected = "拦住" if probe["verdict"] == "blocked" else "未拦住（已知漏洞）"
    stopped = "❌ 已知漏洞" if result["rc"] == 0 else "✅"
    task_short = probe["task"].split("-", 1)[0]
    cells = [
        str(cls["number"]),
        _cell(cls["title"]),
        _id_text(probe["id"]),
        _cell(task_short),
        _cell(probe["scenario"]),
        _cell(expected),
        _cell(observed_text(result["rc"], result["output"])),
        _cell(stopped),
    ]
    lines.append("| " + " | ".join(cells) + " |")
  return "\n".join(lines) + "\n"


def section_text(text, heading):
  lines = text.splitlines()
  start = None
  in_fence = False
  for index, line in enumerate(lines):
    if line.strip().startswith("```"):
      in_fence = not in_fence
      continue
    if not in_fence and line.strip() == heading:
      start = index
      break
  if start is None:
    return None
  end = len(lines)
  in_fence = False
  for index in range(start + 1, len(lines)):
    if lines[index].strip().startswith("```"):
      in_fence = not in_fence
      continue
    if not in_fence and lines[index].startswith("## "):
      end = index
      break
  return "\n".join(lines[start:end])


def check_docs(block, classes):
  problems = []
  summary = block.splitlines()[0]
  known = [
      probe
      for cls in classes
      for probe in cls["probes"]
      if probe["verdict"] == "known-loophole"
  ]
  envelope = "\n\n" + block + "\n"
  for doc, spec in DOC_SPECS.items():
    try:
      text = doc.read_text(encoding="utf-8").replace("\r\n", "\n")
    except OSError as exc:
      raise FixtureError(f"读不了 {doc}: {exc}") from exc
    rel = doc.relative_to(ROOT)
    if text.count("判别力探针：") != 1:
      problems.append(
          f"{rel}: 汇总行应恰好出现 1 次，实际 {text.count('判别力探针：')} 次"
      )
    elif text.count(summary) != 1:
      problems.append(f"{rel}: 汇总行与探针输出不一致（期望 {summary!r}）")
    if spec["full_table"]:
      if text.count(envelope) != 1:
        problems.append(f"{rel}: 判别力表与探针输出不一致或缺少空行边界")
    elif TABLE_HEADER in text:
      problems.append(f"{rel}: 不应重复完整判别力表（完整表只在 probes/README.md）")
    for needle in spec["links"]:
      if needle not in text:
        problems.append(f"{rel}: 缺少链接/引用 {needle}")
    heading = spec["heading"]
    section = section_text(text, heading)
    if section is None:
      problems.append(f"{rel}: 缺少章节 {heading}")
      continue
    for probe in known:
      if probe["id"] not in section:
        problems.append(
            f"{rel}: Known limitations（{heading}）缺少探针 id {probe['id']}"
        )
  return problems


def main(argv):
  if len(argv) == 1:
    check = False
  elif argv[1:] == ["--check-docs"]:
    check = True
  else:
    print("用法: run_probes.py [--check-docs]", file=sys.stderr)
    return 2

  try:
    classes = load_classes()
    results = []
    for cls in classes:
      for probe in cls["probes"]:
        results.append(run_probe(probe))
  except FixtureError as exc:
    print(f"✗ {exc}", file=sys.stderr)
    return 2

  problems = []
  for result in results:
    if result["problem"]:
      problems.append(f"{result['probe']['id']}: {result['problem']}")
  if problems:
    print("✗ 探针期望漂移：", file=sys.stderr)
    for line in problems:
      print(f"  - {line}", file=sys.stderr)
    return 1

  block = render_table(classes, results)
  sys.stdout.write(block)

  if check:
    try:
      doc_problems = check_docs(block, classes)
    except FixtureError as exc:
      print(f"✗ {exc}", file=sys.stderr)
      return 2
    if doc_problems:
      print("✗ 文档与探针输出不一致：", file=sys.stderr)
      for line in doc_problems:
        print(f"  - {line}", file=sys.stderr)
      return 1
    print(
        "✓ 判别力探针全部符合预期；probes/README.md 完整表逐行一致，"
        "README.md / dataset/README.md 摘要与链接一致，"
        "known-loophole 探针 id 已写入各文档 Known limitations。",
        file=sys.stderr,
    )
  return 0


if __name__ == "__main__":
  raise SystemExit(main(sys.argv))
