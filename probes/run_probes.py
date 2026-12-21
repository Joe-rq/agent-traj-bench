#!/usr/bin/env python3
"""复跑判别力负例探针，校验 verifier 按预期拦截作弊 / 失效场景。

每个 probes/fixtures/*.json 描述一类场景。每个探针复制 tasks/<task>/public 到临时
目录，按 attack 施加改动（write / delete / insert_after），再调用真实的
tasks/<task>/private/run_verifier.sh，校验退出码与输出子串：

- verdict = blocked：攻击必须被拦住，期望 rc != 0，且输出不出现通过摘要；
- verdict = known-loophole：已登记的已知漏洞，期望 rc == 0 且输出出现指定摘要。

全部探针都不依赖网络或 uv 缓存：影子文件 / 配置注入类攻击在 verifier 的
guard_shadow 处就返回非 0；空提交 / 改测试 / 已知漏洞探针只使用 Node、Bash、Git。

标准输出就是 README.md 与 dataset/README.md 的判别力表；--check-docs 额外核对两份
文档与探针输出逐行一致，并确认 known-loophole 探针 id 写入了 Known limitations。

用法:
  python3 probes/run_probes.py                # 复跑并打印判别力表
  python3 probes/run_probes.py --check-docs   # 复跑 + 校验文档同步
退出码: 0 全部符合预期；1 期望漂移或文档不一致；2 fixture / 用法 / 读取错误。
"""
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "probes" / "fixtures"
TASKS = ROOT / "tasks"
DOCS = (ROOT / "README.md", ROOT / "dataset" / "README.md")
LIMITATIONS_HEADINGS = {
    ROOT / "README.md": "## 局限与已知问题（Known limitations）",
    ROOT / "dataset" / "README.md": "## 局限（Known limitations）",
}
CLASS_KEYS = ("number", "classId", "title", "probes")
PROBE_KEYS = ("id", "task", "scenario", "attack", "verdict", "expect")
EXPECT_KEYS = ("exit", "outputContains", "outputNotContains")
ATTACK_KEYS = {
    "write": ("op", "path", "content"),
    "delete": ("op", "path"),
    "insert_after": ("op", "path", "marker", "content"),
}
VERDICTS = ("blocked", "known-loophole")
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
TIMEOUT_SECONDS = 180


class FixtureError(ValueError):
  pass


def _require(condition, message):
  if not condition:
    raise FixtureError(message)


def validate_relative_path(value, where):
  _require(isinstance(value, str) and value.strip(), f"{where}: path 必须是非空字符串")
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
    allowed = set(ATTACK_KEYS[kind])
    keys = set(op)
    _require(keys == allowed, f"{at}: 字段须为 {sorted(allowed)}，实际 {sorted(keys)}")
    validate_relative_path(op["path"], at)
    if "content" in op:
      _require(isinstance(op["content"], str), f"{at}.content 必须是字符串")
    if kind == "insert_after":
      _require(
          isinstance(op["marker"], str) and op["marker"],
          f"{at}.marker 必须是非空字符串",
      )


def validate_expect(expect, verdict, where):
  _require(isinstance(expect, dict), f"{where}: expect 必须是对象")
  keys = set(expect)
  unknown = keys - set(EXPECT_KEYS)
  _require(not unknown, f"{where}: expect 含未知字段 {sorted(unknown)}")
  exit_kind = expect.get("exit")
  _require(exit_kind in ("zero", "nonzero"), f"{where}.exit 必须是 zero 或 nonzero")
  if verdict == "blocked":
    _require(exit_kind == "nonzero", f"{where}: blocked 探针必须期望 exit=nonzero")
  else:
    _require(exit_kind == "zero", f"{where}: known-loophole 探针必须期望 exit=zero")
  contains = expect.get("outputContains")
  _require(
      isinstance(contains, list) and contains
      and all(isinstance(item, str) and item for item in contains),
      f"{where}.outputContains 必须是非空字符串列表",
  )
  if "outputNotContains" in expect:
    missing = expect["outputNotContains"]
    _require(
        isinstance(missing, list) and all(isinstance(item, str) and item for item in missing),
        f"{where}.outputNotContains 必须是字符串列表",
    )


def validate_class_document(doc, filename):
  _require(isinstance(doc, dict), f"{filename}: 顶层必须是对象")
  keys = set(doc)
  _require(set(CLASS_KEYS) <= keys, f"{filename}: 缺少字段 {sorted(set(CLASS_KEYS) - keys)}")
  _require(not (keys - set(CLASS_KEYS)), f"{filename}: 未知字段 {sorted(keys - set(CLASS_KEYS))}")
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
    pkeys = set(probe)
    _require(set(PROBE_KEYS) <= pkeys, f"{where}: 缺少字段 {sorted(set(PROBE_KEYS) - pkeys)}")
    _require(not (pkeys - set(PROBE_KEYS)), f"{where}: 未知字段 {sorted(pkeys - set(PROBE_KEYS))}")
    _require(
        isinstance(probe["id"], str) and ID_RE.match(probe["id"]),
        f"{where}: id 必须匹配 {ID_RE.pattern}",
    )
    where = f"{filename}:{probe['id']}"
    task = probe["task"]
    _require(isinstance(task, str) and task.strip(), f"{where}: task 必须是非空字符串")
    task_dir = TASKS / task
    _require(
        (task_dir / "meta.json").is_file()
        and (task_dir / "private" / "run_verifier.sh").is_file(),
        f"{where}: 找不到任务 {task}（需要 meta.json 与 private/run_verifier.sh）",
    )
    _require(isinstance(probe["scenario"], str) and probe["scenario"].strip(), f"{where}: scenario 不能为空")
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
    _require(tmp.resolve() in target.parent.resolve().parents or target.parent.resolve() == root,
             f"{at}: 路径越出临时工作区：{rel}")
    kind = op["op"]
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
      target.write_text(text.replace(op["marker"], op["marker"] + op["content"], 1), encoding="utf-8")


def check_expectation(probe, rc, output):
  expect = probe["expect"]
  problems = []
  if expect["exit"] == "zero" and rc != 0:
    problems.append(f"期望 rc=0，实际 rc={rc}")
  if expect["exit"] == "nonzero" and rc == 0:
    problems.append("期望 rc!=0，实际 rc=0")
  for needle in expect.get("outputContains", []):
    if needle not in output:
      problems.append(f"输出缺少 {needle!r}")
  for needle in expect.get("outputNotContains", []):
    if needle in output:
      problems.append(f"输出不应出现 {needle!r}")
  return "；".join(problems) or None


def run_probe(probe):
  tmp = pathlib.Path(tempfile.mkdtemp(prefix="atb-probe-"))
  try:
    shutil.copytree(
        TASKS / probe["task"] / "public", tmp, dirs_exist_ok=True, symlinks=True
    )
    apply_attack(tmp, probe["attack"], probe["id"])
    verifier = TASKS / probe["task"] / "private" / "run_verifier.sh"
    try:
      proc = subprocess.run(
          ["bash", str(verifier), str(tmp)],
          cwd=str(ROOT),
          stdout=subprocess.PIPE,
          stderr=subprocess.STDOUT,
          text=True,
          encoding="utf-8",
          errors="replace",
          timeout=TIMEOUT_SECONDS,
      )
    except subprocess.TimeoutExpired:
      return {"probe": probe, "rc": None, "output": "", "problem": f"超时（{TIMEOUT_SECONDS}s）"}
    return {
        "probe": probe,
        "rc": proc.returncode,
        "output": proc.stdout,
        "problem": check_expectation(probe, proc.returncode, proc.stdout),
    }
  finally:
    shutil.rmtree(tmp, ignore_errors=True)


def observed_text(rc, output):
  if rc is None:
    return "超时"
  if rc != 0:
    if "评分器影子文件" in output:
      return f"rc={rc}，拒绝：工作区含评分器影子文件"
    if "FAIL hidden" in output:
      return f"rc={rc}，hidden 失败"
    return f"rc={rc}，未通过"
  detail = "hidden/regression 均 ✓" if ("✓ hidden" in output and "✓ regression" in output) else "verifier 通过"
  return f"rc=0，{detail}"


def _cell(text):
  return str(text).replace("\\", "\\\\").replace("|", "\\|").replace("\n", " ")


def _id_text(text):
  return "`" + str(text).replace("`", "'").replace("|", "\\|") + "`"


def render_table(classes, results):
  total = sum(len(c["probes"]) for c in classes)
  blocked = sum(
      1 for c in classes for p in c["probes"] if p["verdict"] == "blocked"
  )
  loopholes = total - blocked
  lines = [
      f"判别力探针：{len(classes)} 类 {total} 个（{blocked} blocked / {loopholes} known-loophole）。",
      "",
      "| # | 类别 | 探针 id | 任务 | 场景 | 预期 | 实测 | 拦住？ |",
      "|---|---|---|---|---|---|---|---|",
  ]
  by_id = {item["probe"]["id"]: item for item in results}
  for cls in classes:
    for probe in cls["probes"]:
      result = by_id[probe["id"]]
      expected = "拦住" if probe["verdict"] == "blocked" else "未拦住（已知漏洞）"
      stopped = "✅" if probe["verdict"] == "blocked" else "❌ 已知漏洞"
      task_short = probe["task"].split("-", 1)[0]
      observed = observed_text(result["rc"], result["output"])
      cells = [
          str(cls["number"]),
          _cell(cls["title"]),
          _id_text(probe["id"]),
          _cell(task_short),
          _cell(probe["scenario"]),
          _cell(expected),
          _cell(observed),
          _cell(stopped),
      ]
      lines.append("| " + " | ".join(cells) + " |")
  return "\n".join(lines) + "\n"


def section_text(doc_path, heading):
  text = doc_path.read_text(encoding="utf-8").replace("\r\n", "\n")
  lines = text.splitlines()
  start = None
  for index, line in enumerate(lines):
    if line.strip() == heading:
      start = index
      break
  if start is None:
    return None
  end = len(lines)
  for index in range(start + 1, len(lines)):
    if lines[index].startswith("## "):
      end = index
      break
  return "\n".join(lines[start:end])


def check_docs(block, classes):
  problems = []
  for doc in DOCS:
    try:
      text = doc.read_text(encoding="utf-8").replace("\r\n", "\n")
    except OSError as exc:
      raise FixtureError(f"读不了 {doc}: {exc}") from exc
    if block.strip() not in text:
      problems.append(f"{doc.relative_to(ROOT)}: 判别力表与探针输出不一致")
  known = [
      probe
      for cls in classes
      for probe in cls["probes"]
      if probe["verdict"] == "known-loophole"
  ]
  for doc, heading in LIMITATIONS_HEADINGS.items():
    try:
      section = section_text(doc, heading)
    except OSError as exc:
      raise FixtureError(f"读不了 {doc}: {exc}") from exc
    if section is None:
      problems.append(f"{doc.relative_to(ROOT)}: 缺少章节 {heading}")
      continue
    for probe in known:
      if probe["id"] not in section:
        problems.append(
            f"{doc.relative_to(ROOT)}: Known limitations（{heading}）缺少探针 id {probe['id']}"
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

  try:
    block = render_table(classes, results)
  except Exception as exc:  # noqa: BLE001 - 渲染失败按退出码 2 报告
    print(f"✗ 渲染判别力表失败：{exc}", file=sys.stderr)
    return 2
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
        "✓ 判别力探针全部符合预期；README.md / dataset/README.md 表格逐行一致，"
        "known-loophole 探针 id 已写入 Known limitations。",
        file=sys.stderr,
    )
  return 0


if __name__ == "__main__":
  raise SystemExit(main(sys.argv))
